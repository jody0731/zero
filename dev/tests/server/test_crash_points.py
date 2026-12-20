"""The server killed at each write comes back right (design rule 9).

Each scenario is what a client does (messages, a reply to an ask, a fork),
run on a scripted model that answers from what it is shown, so a turn cut
off anywhere can go on. The disk stops at the scenario's n-th write (a log
record, a database transaction, a file written whole): that write and every
one after it never happen, as when the process dies there. A new runtime
then starts on the same home and the client goes on from where it got no
answer, its messages sent again by their ids. Then, for each n:
- the database's rows match its logs (dev/rows_check.py);
- every message the client sent was answered, once, and nothing is left
  running, waiting or queued;
- every log replays as a valid conversation.
"""

import itertools
import threading
import time

import pytest

from core import entries, replay
from helpers import assert_history_valid, attach_ask_when

import assembly
import paths as home_paths
import sessions.log as session_log
from core.asking import PARK
from dev import rows_check
from dev.evalkit.scripted import ScriptedModel
from server import session_actions, store as server_store
from server.main import build_runtime
from server.runtime import Message, Runtime
from sessions.log import Log
from test_park import FakeConsent


class Killed(BaseException):
    """The process died here: nothing after it reaches the disk."""


class Disk:
    """ZERO's writes, counted; from the `kill_at`-th on, none happens."""

    def __init__(self, kill_at=None):
        self.count = 0
        self.kill_at = kill_at
        self.dead = False
        self.lock = threading.Lock()

    def write(self):
        with self.lock:
            if self.dead:
                raise Killed()
            self.count += 1
            if self.kill_at is not None and self.count >= self.kill_at:
                self.dead = True
                raise Killed()


@pytest.fixture
def disk(monkeypatch):
    """Every write ZERO makes goes through the disk first."""
    found = Disk()
    append, copy = session_log.Log.append, session_log.write_copy
    write, whole = server_store.Store.write, home_paths.write_whole

    def counted(write):
        def through(*args, **kwargs):
            found.write()
            return write(*args, **kwargs)
        return through

    # A simulated process death ends its runner at the same boundary as the client.
    runner = Runtime.runner

    def run_until_killed(runtime, sid, state):
        try:
            return runner(runtime, sid, state)
        except Killed:
            if not found.dead:
                raise

    monkeypatch.setattr(Runtime, "runner", run_until_killed)
    monkeypatch.setattr(session_log.Log, "append", counted(append))
    monkeypatch.setattr(session_actions, "write_copy", counted(copy))
    monkeypatch.setattr(server_store.Store, "write", counted(write))
    monkeypatch.setattr(home_paths, "write_whole", counted(whole))
    return found


# ------------------------------------------------------------ the model


# Call ids unique across the models a restart makes, as a real model's are
CALL_NUMBERS = itertools.count(1000)


class Responder(ScriptedModel):
    """A scripted model whose reply is `decide(messages shown)`."""

    def __init__(self, decide):
        super().__init__([])
        self.script = Script(decide, self)

    def take(self, *args, **kwargs):
        reply = super().take(*args, **kwargs)
        reply.n = next(CALL_NUMBERS)
        return reply


class Script(list):
    def __init__(self, decide, model):
        super().__init__()
        self.decide, self.model = decide, model

    def __bool__(self):
        return True

    def pop(self, index=-1):
        return self.decide(self.model.calls[-1])


def since_user(shown):
    """The messages after the last one the user or a notice sent (not the
    harness's notes), and that one."""
    last = max(i for i, m in enumerate(shown)
               if m["role"] == "user" and not str(m.get("content")).startswith(
                   ("[", '<notice from="environment">', '<notice from="fork">')))
    return shown[last + 1:], shown[last]


def tools_called(messages):
    """The tools called whose outcome is known: a call cut off by the crash
    is one a model makes again."""
    unknown = {m.get("tool_call_id") for m in messages if m["role"] == "tool"
               and str(m.get("content")).startswith(replay.UNKNOWN)}
    return [call["function"]["name"] for m in messages
            for call in m.get("tool_calls") or [] if call["id"] not in unknown]


def write_then_answer(shown):
    after, _ = since_user(shown)
    if tools_called(after):
        return {"content": "done"}
    return {"tools": [("write_file", {"path": "made.txt", "content": "x"})]}


def subagent_model(shown):
    """The parent starts a subagent and answers its report; the subagent
    reports to the session its task names."""
    after, user = since_user(shown)
    text = str(user.get("content"))
    if "Count the files." in text and '<notice from="agent">' in text:
        return {"content": "3 files."}
    if not text.startswith("count them") or "start_subagent" in tools_called(
            after):
        # Its subagent's message, or word of its turn
        return {"content": "Noted."}
    return {"tools": [("start_subagent", {
        "task": "Count the files.", "context": "fresh",
        "title": "count", })]}


# ------------------------------------------------------------ the client


class Client:
    """What a client does, in order; a step that got no answer is done
    again after the restart, a message by its own id."""

    def __init__(self, steps):
        self.steps = steps
        self.at = 0
        # Each session the client knows, by the name its step gave it
        self.sessions = {}
        self.sent = []

    def go(self, runtime, disk):
        """Run the steps from where it stopped; False if the disk died."""
        self.disk = disk
        try:
            while self.at < len(self.steps):
                self.steps[self.at](self, runtime)
                self.at += 1
                if disk.dead:
                    return False
            answer_asks(self, runtime)
            return not disk.dead
        except Killed:
            return False

    def send(self, runtime, msg_id, text, name, to=None, **fields):
        ack = runtime.admit(Message(
            msg_id, text, self.sessions.get(to), source="cli", **fields))
        self.sessions.setdefault(name, ack["session"])
        if msg_id not in self.sent:
            self.sent.append(msg_id)


def rest(client, runtime):
    """Until the runtime rests, or its process dies."""
    if not runtime.started:
        runtime.start()
    else:
        runtime.dispatch()
    deadline = time.monotonic() + 20
    while True:
        idle = runtime.wait(timeout=0.02)
        if client.disk.dead:
            raise Killed()
        if idle:
            return
        if time.monotonic() > deadline:
            break
    assert runtime.wait(timeout=0), (
        "the runtime didn't go idle: runners "
        f"{sorted(runtime.runners)}, blocked {sorted(runtime.blocked)}, "
        f"rows {runtime.store.unfinished_rows()}")


def send(msg_id, text, name="s", to=None):
    return lambda client, runtime: client.send(runtime, msg_id, text, name, to)


def settle(client, runtime):
    rest(client, runtime)


def answer_asks(client, runtime):
    """Rest, then the box's yes to each ask a session rests on, until none
    is left. A call approved and cut off before its record has an unknown
    outcome, so its model may ask again: a new ask, answered as any."""
    rest(client, runtime)
    while True:
        asks = runtime.store.open_asks()
        if not asks:
            return
        for ask in asks:
            names = {sid: name for name, sid in client.sessions.items()}
            client.send(runtime, f"yes-{ask['id']}", "yes", names[ask["session"]],
                        to=names[ask["session"]], reply_to=ask["id"],
                        choice="yes")
        rest(client, runtime)


def fork(name="s", into="f"):
    def step(client, runtime):
        rest(client, runtime)
        if into in client.sessions:
            return
        made = runtime.fork(client.sessions[name])
        client.sessions[into] = made["session"]["id"]
    return step


# Each scenario: its steps, its model, what asks
def made(db, sessions, workspace):
    """A write that ran made its file."""
    assert (workspace / "made.txt").read_text() == "x"


def asked(db, sessions, workspace):
    made(db, sessions, workspace)
    assert db.query("SELECT status FROM asks") and all(
        row["status"] == "approved" for row in db.query("SELECT status FROM asks"))


def subagents_whole(db, sessions, workspace):
    """Each subagent's row beside its session, none stray. A start_subagent
    call cut off after its subagent started has an unknown outcome, and its
    model may start another: both are whole."""
    rows = db.query("SELECT session, parent FROM subagents")
    assert rows and {row["parent"] for row in rows} == {sessions["s"]}
    assert {row["id"] for row in db.sessions()} == {
        sessions["s"], *(row["session"] for row in rows)}


def forked(db, sessions, workspace):
    """The fork beside its parent. A fork cut off between its log and its
    row is listed again from its log (design rule 9), and the client, never
    told of it, forks again: one more fork of the same parent."""
    made(db, sessions, workspace)
    rows = {row["id"]: row for row in db.sessions()}
    assert {sessions["s"], sessions["f"]} <= set(rows)
    others = set(rows) - {sessions["s"]}
    assert len(others) <= 2
    assert all(rows[sid]["parent"] == sessions["s"] for sid in others)


# Each scenario: its steps, its model, what asks, and what it leaves
SCENARIOS = {
    "a turn": ([send("m1", "make it"), settle, send("m2", "and again", to="s")],
               write_then_answer, None, made),
    "an ask": ([send("m1", "make it"), answer_asks], write_then_answer,
               lambda call: call.name == "write_file", asked),
    "a subagent": ([send("m1", "count them")], subagent_model, None,
                   subagents_whole),
    "a fork": ([send("m1", "make it"), fork(), send("m2", "go on", to="f")],
               write_then_answer, None, forked),
}


def runtime_on(paths, workspace, decide, ask_when):
    def session(sid, info, log=None, ask=PARK):
        built = assembly.server_session(
            paths, sid, info, log=log, ask=ask, client=Responder(decide),
            instructions=None, workspace=workspace, workspace_writes=True,
            limits={"model_retry_seconds": 0},
        )
        return attach_ask_when(built, ask_when, confinement=info.get("confinement"))
    return build_runtime(paths, session, model="scripted",
                         make_consent=lambda model: FakeConsent(), mcp_servers=None)


def close_runtime(runtime):
    """Retire the simulated process before another one can use its disk."""
    with runtime.activity:
        runtime.accepting = False
    assert runtime.wait(timeout=20), "the old runtime still holds a runner or its last word"
    try:
        runtime.stop()
    finally:
        runtime.store.close()


def run(top, scenario, disk, monkeypatch):
    """The scenario on a fresh home under `top`, killed where the disk
    says; then started again and finished. Its home's Paths, the client,
    and whether it died."""
    monkeypatch.setenv("ZERO_HOME", str(top / "home"))
    paths = home_paths.Paths()
    workspace = top / "workspace"
    workspace.mkdir(parents=True)
    paths.home.mkdir(parents=True, exist_ok=True)
    home_paths.models_file().write_text(
        '[ollama]\napi = "chat_completions"\ncontext_window = 262144\n',
    )
    steps, decide, ask_when, _ = SCENARIOS[scenario]
    client = Client(steps)
    try:
        first = runtime_on(paths, workspace, decide, ask_when)
    except Killed:
        # The format stamp itself is the first durable write on a virgin home.
        assert disk.dead and not home_paths.format_file(paths.home).exists()
        assert not paths.state.exists()
        done = False
    else:
        try:
            done = client.go(first, disk)
        finally:
            close_runtime(first)
    if done:
        # Done before its n-th write: nothing died
        disk.kill_at = None
        return paths, client, False
    disk.dead, disk.kill_at = False, None
    again = runtime_on(paths, workspace, decide, ask_when)
    try:
        assert client.go(again, disk)
    finally:
        close_runtime(again)
    return paths, client, True


def check(paths, client, scenario):
    """The rows match the logs; every message answered once; nothing left
    running, waiting or queued; every log a valid conversation; and what
    the scenario leaves."""
    found = rows_check.differences(
        paths, lambda copy: runtime_on(copy, copy.home, write_then_answer, None))
    assert found == []
    db = server_store.Store(paths.db)
    try:
        left = db.query("SELECT * FROM inbox WHERE status != 'done'")
        assert left == [], (left, [Log(log).records()[-4:] for log in
                                   paths.sessions.glob("*.jsonl")])
        assert db.query("SELECT * FROM asks WHERE status = 'open'") == []
        for row in db.sessions():
            assert row["state"] == "idle", row
        SCENARIOS[scenario][3](db, client.sessions, paths.home.parent / "workspace")
    finally:
        db.close()
    named = set()
    for log in sorted(paths.sessions.glob("*.jsonl")):
        if ".format-" in log.name:
            continue
        records = Log(log).records()
        assert_history_valid(replay.replay(records))
        ends = [r.entry.get("inbox") for r in records
                if entries.has(r.entry, "turn_end")]
        assert len(ends) == len(set(ends)), f"a message answered twice: {ends}"
        named |= {r.entry.get("inbox") for r in records}
    assert set(client.sent) <= named


def writes(scenario, tmp_path, monkeypatch, disk):
    """How many writes the scenario makes when nothing dies."""
    paths, client, _ = run(tmp_path / "count", scenario, disk, monkeypatch)
    check(paths, client, scenario)
    return disk.count


def test_a_subagent_recovers_when_the_parent_dies_after_committing_its_task(
    tmp_path, monkeypatch, disk,
):
    add_session = server_store.Store.add_session
    committed = None

    def kill_after_child(store, sid, row, *args):
        nonlocal committed
        result = add_session(store, sid, row, *args)
        if row.get("started_by") == "zero" and committed is None:
            committed = sid
            disk.dead = True
            raise Killed()
        return result

    monkeypatch.setattr(server_store.Store, "add_session", kill_after_child)
    paths, client, died = run(tmp_path, "a subagent", disk, monkeypatch)
    assert died and committed is not None
    check(paths, client, "a subagent")
    records = Log(paths.sessions / f"{committed}.jsonl").records()
    [end] = [r.entry for r in records if entries.has(r.entry, "turn_end")]
    assert end.get("inbox") == f"subagent-task:{committed}" and end.get("answer") == "3 files."


@pytest.mark.parametrize("scenario", list(SCENARIOS))
def test_killed_at_each_write_it_comes_back_right(
        scenario, tmp_path, monkeypatch, disk):
    total = writes(scenario, tmp_path, monkeypatch, disk)
    assert total > 5
    killed = 0
    for n in range(1, total + 1):
        disk.count, disk.kill_at, disk.dead = 0, n, False
        try:
            paths, client, died = run(tmp_path / f"at-{n}", scenario, disk,
                                      monkeypatch)
            killed += died
            check(paths, client, scenario)
        except AssertionError as error:
            raise AssertionError(f"killed at write {n} of {total}: {error}")
    # Each run died where it was told to, but for a few: a run's writes
    # vary a little with its timing
    assert killed >= 0.8 * total, (killed, total)
