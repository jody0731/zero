"""The runtime as a library, with no socket and no process.

Messages are admitted into the inbox (SQLite), each session's turns run in
their own thread, and the outer records land in the session's log (JSONL).
"""

import json
import os
import sqlite3
import threading
import time
from dataclasses import replace

import pytest

from core import entries, loop, replay, timeline
from helpers import unsent

from components.permissions.approval import AskApproval, UserApproval
import assembly
from server import runtime as rt
from server.main import build_runtime
from sessions.log import Log
from sessions.entries import build_record, encode_record
from server.store import Store
from dev.evalkit.scripted import ScriptedModel

ANSWER = [{"content": "12 GB free"}]


def send(runtime, text, session=None, msg_id=None, **fields):
    msg_id = msg_id or f"id-{time.monotonic_ns()}"
    fields.setdefault("source", "cli")
    return runtime.admit(rt.Message(msg_id, text, session, **fields))


def log_of(paths, sid):
    return Log(paths.sessions / f"{sid}.jsonl").records()


def kinds(records):
    """The entry types recorded in the log."""
    return [r.entry.type for r in records]


def run_until_idle(runtime):
    runtime.start()
    assert runtime.wait(timeout=10), "the runtime didn't go idle"


# The inbox and the log


def test_a_message_is_answered_and_the_answer_lands_in_the_log(make_runtime, paths):
    runtime = make_runtime({"How much free RAM?": ScriptedModel(ANSWER)})
    ack = send(runtime, "How much free RAM?", msg_id="m1")
    assert ack["admitted"]
    run_until_idle(runtime)
    records = log_of(paths, ack["session"])
    assert kinds(records) == [
        "sessions/header", "chat/user_message", "chat/assistant_reply",
        "sessions/step", "sessions/turn_end",
    ]
    assert records[1].entry.get("inbox") == "m1"
    assert records[1].entry.get("text") == "How much free RAM?"
    assert records[-1].entry.get("outcome") == "answered"
    assert records[-1].entry.get("answer") == "12 GB free"
    # seq is the line number
    assert [r.seq for r in records] == [1, 2, 3, 4, 5]
    info = runtime.store.session(ack["session"])
    assert info["state"] == "idle"
    assert info["title"] == "How much free RAM?"
    assert [r["status"] for r in runtime.store.rows(ack["session"])] == ["done"]


def test_a_message_is_saved_before_its_ack(make_runtime, paths):
    runtime = make_runtime({})
    ack = send(runtime, "Saved first?", msg_id="m1")
    # Another connection sees it at once: committed, not just in memory
    db = sqlite3.connect(paths.db)
    rows = db.execute("SELECT id, session, status FROM inbox").fetchall()
    assert rows == [("m1", ack["session"], "queued")]


def test_a_message_sent_twice_is_kept_once(make_runtime, paths):
    # One answer in the script: a second turn would run the script out and crash
    runtime = make_runtime({"Once": ScriptedModel(ANSWER)})
    first = send(runtime, "Once", msg_id="same")
    again = send(runtime, "Once", msg_id="same")
    assert first["admitted"] and not again["admitted"]
    assert again["session"] == first["session"]
    run_until_idle(runtime)
    assert kinds(log_of(paths, first["session"])) == [
        "sessions/header", "chat/user_message", "chat/assistant_reply",
        "sessions/step", "sessions/turn_end",
    ]


def test_a_message_to_an_unknown_session_is_refused(make_runtime):
    runtime = make_runtime({})
    with pytest.raises(rt.Refused, match="no session"):
        send(runtime, "Hello?", session="nope")


def test_rename_of_an_unknown_session_does_not_allocate_state(make_runtime):
    runtime = make_runtime({})
    with pytest.raises(rt.Refused, match="no session 'no-such-session'"):
        runtime.rename("no-such-session", "New Title")
    assert "no-such-session" not in runtime.states


def test_an_unknown_mode_is_refused(make_runtime):
    runtime = make_runtime({})
    with pytest.raises(rt.Refused, match="unknown mode"):
        send(runtime, "Hello?", mode="yolo")


def test_the_server_offers_every_mode(paths):
    # None hidden
    assert build_runtime(paths).modes == (
        "readOnly", "workspace", "full",
    )


@pytest.mark.parametrize("mode, stored", [
    (None, "workspace"), ("readOnly", "readOnly"),
])
def test_a_new_session_keeps_todays_name_of_its_mode(make_runtime, mode, stored):
    runtime = make_runtime({})
    reply = send(runtime, "Hello?", mode=mode)
    assert runtime.store.session(reply["session"])["mode"] == stored


def test_an_empty_message_is_refused(make_runtime):
    runtime = make_runtime({})
    with pytest.raises(rt.Refused, match="empty"):
        send(runtime, "   ")


def test_a_log_line_cut_in_half_is_dropped_and_the_next_one_starts_clean(tmp_path):
    log = Log(tmp_path / "s.jsonl")
    log.append("user", text="one")
    with open(log.path, "a") as f:
        # A crash in the middle of a write
        f.write('{"seq": 2, "type": "us')
    reopened = Log(log.path)
    assert kinds(reopened.records()) == ["chat/user_message"]
    record = reopened.append("user", text="two")
    assert record.seq == 2
    assert [r.entry.get("text") for r in Log(log.path).records()] == ["one", "two"]


def test_a_broken_line_in_the_middle_is_not_skipped(tmp_path):
    path = tmp_path / "s.jsonl"
    first = Log(path).append("user", text="one")
    with path.open("ab") as stream:
        stream.write(b"not json\n")
        stream.write(encode_record(replace(first, seq=3)))
    with pytest.raises(ValueError, match="s.jsonl:2"):
        Log(path).records()


@pytest.mark.parametrize("text", ["café", "hello 🙂"])
def test_a_log_cut_inside_utf8_is_dropped_and_append_keeps_the_sequence(
    tmp_path, text
):
    log = Log(tmp_path / "s.jsonl")
    first = log.append("user", text="one")
    with open(log.path, "ab") as f:
        f.write(b'{"seq": 2, "type": "user", "text": "')
        f.write(text.encode("utf-8")[:-1])
    reopened = Log(log.path)
    assert tuple(reopened.records()) == (first,)
    assert reopened.append("user", text="two").seq == 2
    assert [r.entry.get("text") for r in Log(log.path).records()] == ["one", "two"]


@pytest.mark.parametrize("line", [b'{"text": "\xff"}', b"not json"])
def test_a_whole_broken_log_line_is_not_skipped(tmp_path, line):
    path = tmp_path / "s.jsonl"
    Log(path).append("user", text="one")
    with path.open("ab") as stream:
        stream.write(line + b"\n")
    with pytest.raises(ValueError) as error:
        Log(path).records()
    assert str(error.value) == f"broken record at {path}:2"


def test_a_complete_json_tail_without_a_newline_is_dropped(tmp_path):
    log = Log(tmp_path / "s.jsonl")
    first = log.append("user", text="one")
    with open(log.path, "ab") as f:
        f.write(b'{"seq": 2, "type": "user", "text": "torn"}')
    reopened = Log(log.path)
    assert tuple(reopened.records()) == (first,)
    assert reopened.append("user", text="two").seq == 2
    assert [r.entry.get("text") for r in Log(log.path).records()] == ["one", "two"]


# Sessions and turns


def test_a_session_keeps_its_conversation_between_turns(make_runtime, paths):
    model = ScriptedModel([{"content": "12 GB"}, {"content": "2 GB"}])
    runtime = make_runtime({"Free RAM?": model})
    sid = send(runtime, "Free RAM?")["session"]
    run_until_idle(runtime)
    send(runtime, "And swap?", session=sid)
    assert runtime.wait(timeout=10)
    asked = [unsent(m["content"]) for m in model.calls[1] if m["role"] == "user"]
    assert asked == ["Free RAM?", "And swap?"]
    records = log_of(paths, sid)
    assert kinds(records) == [
        "sessions/header", "chat/user_message", "chat/assistant_reply",
        "sessions/step", "sessions/turn_end",
        "chat/user_message", "chat/assistant_reply",
        "sessions/step", "sessions/turn_end",
    ]


class Counting(ScriptedModel):
    """Counts how many of its calls run at once."""

    active = 0
    most = 0
    lock = threading.Lock()

    def create(self, *args, **kwargs):
        with Counting.lock:
            Counting.active += 1
            Counting.most = max(Counting.most, Counting.active)
        time.sleep(0.1)
        with Counting.lock:
            Counting.active -= 1
        return super().create(*args, **kwargs)


def test_one_session_runs_one_turn_at_a_time_in_order(make_runtime, paths):
    Counting.active = Counting.most = 0
    model = Counting([{"content": "first"}, {"content": "second"}])
    runtime = make_runtime({"One": model})
    runtime.start()
    sid = send(runtime, "One")["session"]
    deadline = time.monotonic() + 5
    while not Counting.active:
        assert time.monotonic() < deadline
        time.sleep(0.01)
    # A busy session takes the second message as a steer in the same turn.
    send(runtime, "Two", session=sid)
    assert runtime.wait(timeout=10)
    assert Counting.most == 1
    answers = [r.entry.get("answer") for r in log_of(paths, sid)
               if entries.has(r.entry, "turn_end")]
    assert answers == ["second"]


class Meeting(ScriptedModel):
    """Waits at a barrier: passes only if the other session's call runs too."""

    def __init__(self, script, barrier):
        super().__init__(script)
        self.barrier = barrier

    def create(self, *args, **kwargs):
        self.barrier.wait()
        return super().create(*args, **kwargs)


def test_two_sessions_run_side_by_side(make_runtime, paths):
    barrier = threading.Barrier(2, timeout=5)
    runtime = make_runtime({
        "A": Meeting([{"content": "a"}], barrier),
        "B": Meeting([{"content": "b"}], barrier),
    })
    a = send(runtime, "A")["session"]
    b = send(runtime, "B")["session"]
    run_until_idle(runtime)
    # Run one after the other, the first would time out at the barrier
    for sid, answer in ((a, "a"), (b, "b")):
        end = log_of(paths, sid)[-1]
        assert end.entry.get("outcome") == "answered"
        assert end.entry.get("answer") == answer


def test_a_runner_says_its_last_word_before_the_runtime_rests(
    make_runtime, monkeypatch
):
    """A runner leaves `runners` before it says `settled` and dispatches, and a
    message admitted in that moment starts a turn there: the runtime isn't at
    rest until it has (test_park's kill-after-cancel test raced on this)."""
    runtime = make_runtime({"q": ScriptedModel([{"content": "one"}])})
    reached, let_go = threading.Event(), threading.Event()
    settled = runtime.settled

    def paused(sid):
        reached.set()
        assert let_go.wait(timeout=10), "the test never let the runner go"
        return settled(sid)

    monkeypatch.setattr(runtime, "settled", paused)
    sid = send(runtime, "q")["session"]
    runtime.start()
    assert reached.wait(timeout=10), "the runner never said settled"
    # Its turn is answered and it has left `runners`; still it isn't rest,
    # since its dispatch may start a turn on a message admitted now
    assert runtime.store.session(sid)["state"] == "idle"
    assert runtime.wait(timeout=0.2) is False
    assert runtime.busy_with() == {"turns": [sid]}
    assert not runtime.close_if_idle() and runtime.accepting
    let_go.set()
    assert runtime.wait(timeout=10), "the runtime didn't go idle"
    assert runtime.busy_with() == {}


def test_a_crashing_turn_fails_its_session_and_the_rest_go_on(make_runtime, paths):
    runtime = make_runtime({
        "Breaks": ScriptedModel([{"raise": RuntimeError("boom")}]),
        "Works": ScriptedModel(ANSWER),
    })
    bad = send(runtime, "Breaks")["session"]
    good = send(runtime, "Works")["session"]
    run_until_idle(runtime)
    end = log_of(paths, bad)[-1]
    assert end.entry.get("outcome") == "crashed"
    assert "RuntimeError: boom" in end.entry.get("error")
    assert runtime.store.session(bad)["state"] == "failed"
    assert log_of(paths, good)[-1].entry.get("outcome") == "answered"
    assert runtime.store.session(good)["state"] == "idle"


@pytest.mark.parametrize(("outcome", "state"), [("crashed", "failed"), ("interrupted", "idle")])
@pytest.mark.parametrize("restart", [False, True], ids=["warm", "reopened"])
def test_watch_gets_the_terminal_record_when_tool_writes_fail(
    make_runtime, paths, monkeypatch, outcome, state, restart,
):
    from components.model.apis import responses

    answer = {"content": "The follow-up worked."}
    script = [{"tools": [("wait", {"wait_seconds": 0})]}]
    if not restart:
        script.append(answer)
    model = ScriptedModel(script)
    runtime = make_runtime({"Wait briefly.": model})
    watched_runtime = runtime
    runtime.services["mcp_servers"].door = None
    sid = send(runtime, "Wait briefly.", msg_id="turn")["session"]
    token, watcher = runtime.subscribe(sid)
    attempts = []
    executions = []
    execute = loop.Session.execute
    append = Log.append

    def count_tool_execution(session, call):
        executions.append(call.name)
        return execute(session, call)

    def fail_tool_write(log, kind, **fields):
        if kind != "tool":
            return append(log, kind, **fields)
        closed = fields.get("closed")
        attempts.append((closed, fields.get("ran")))
        if closed is None:
            raise OSError("tool result write failed")
        raise OSError("dangling call write failed") from None

    monkeypatch.setattr(Log, "append", fail_tool_write)
    monkeypatch.setattr(loop.Session, "execute", count_tool_execution)
    if outcome == "interrupted":
        appended = runtime.appended

        def stop_after_reply(session, record, log):
            appended(session, record, log)
            if (session == sid and entries.has(record.entry, "assistant_reply")
                    and entries.tool_calls(record.entry)):
                assert runtime.stop_turn(sid, "stop", "cli")["stopped"]

        monkeypatch.setattr(runtime, "appended", stop_after_reply)

    try:
        run_until_idle(runtime)
        records = log_of(paths, sid)
        end, = [record for record in records if entries.has(record.entry, "turn_end")]
        assert end.entry.get("inbox") == "turn" and end.entry.get("outcome") == outcome
        assert "OSError: dangling call write failed" in end.entry.get("error")
        if outcome == "crashed":
            assert attempts == [(None, True), ("unknown", False)]
            assert "OSError: tool result write failed" in end.entry.get("error")
            closed, result_text = "unknown", replay.UNKNOWN
        else:
            assert attempts == [("not_started", False)]
            assert end.entry.get("detail") == "stop from cli"
            assert runtime.store.deliveries(sid, ["stop"]) == {"stop": "done"}
            closed, result_text = "not_started", loop.NOT_STARTED
        row = runtime.store.session(sid)
        assert row["state"] == state and row["log_seq"] == end.seq
        assert runtime.store.deliveries(sid, ["turn"]) == {"turn": "done"}
        assert not runtime.state(sid).blocked
        events = watcher.take(0)
        terminal, = [index for index, event in enumerate(events) if event.get("record") == end]
        settled, = [index for index, event in enumerate(events) if "settled" in event]
        assert terminal < settled

        path = paths.sessions / f"{sid}.jsonl"
        before = path.read_bytes()
        assert not any(entries.has(record.entry, "tool_result") for record in records)
        _, items = responses.items(replay.replay(log_of(paths, sid)))
        call, = [item for item in items if item["type"] == "function_call"]
        output, = [item for item in items if item["type"] == "function_call_output"]
        assert output == {"type": "function_call_output", "call_id": call["call_id"], "output": result_text}
        assert path.read_bytes() == before

        warm = runtime.live[sid]
        monkeypatch.setattr(Log, "append", append)
        if restart:
            runtime.stop()
            runtime.store.close()
            runtime = make_runtime({"Wait briefly.": ScriptedModel([answer])})
            runtime.services["mcp_servers"].door = None
        send(runtime, "Follow up.", session=sid, msg_id="follow-up")
        run_until_idle(runtime)

        if not restart:
            assert runtime.live[sid] is warm
        records = log_of(paths, sid)
        ends = [record.entry for record in records if entries.has(record.entry, "turn_end")]
        assert [(entry.get("inbox"), entry.get("outcome")) for entry in ends] == [
            ("turn", outcome), ("follow-up", "answered"),
        ]
        assert ends[-1].get("answer") == answer["content"]
        assert "unresolved_calls" not in ends[-1].fields
        written, = [record for record in records if entries.has(record.entry, "tool_result")]
        follow_up_reply = next(record for record in records if record.seq > end.seq
                               and entries.has(record.entry, "assistant_reply"))
        assert written.seq < follow_up_reply.seq
        result = written.entry
        assert result.get("closed") == closed and result.get("result") == result_text
        assert entries.linked_to(result, "answers") == call["call_id"]
        replayed = replay.replay(records)
        assert [entry for entry in replayed if entries.has(entry, "tool_result")] == [result]
        _, finished = responses.items(replayed)
        assert [item for item in finished if item["type"] == "function_call_output"] == [output]
        assert executions == (["wait"] if outcome == "crashed" else [])
        assert runtime.store.deliveries(sid, ["follow-up"]) == {"follow-up": "done"}
    finally:
        watched_runtime.unsubscribe(sid, token)
        runtime.stop()
        runtime.store.close()


def test_a_session_that_cant_be_built_says_why_in_its_log(paths):
    def broken(sid, info, **options):
        raise RuntimeError("no key for this model")

    runtime = build_runtime(paths, broken, model="scripted")
    sid = send(runtime, "Hello?")["session"]
    run_until_idle(runtime)
    records = log_of(paths, sid)
    assert kinds(records) == ["sessions/header", "chat/user_message", "sessions/turn_end"]
    assert "no key for this model" in records[-1].entry.get("error")
    assert runtime.store.session(sid)["state"] == "failed"


def test_a_session_built_again_keeps_its_scratch_folder(paths, tmp_path):
    # A switch of mode, model or workspace builds the session again; its
    # scratch folder stays while the server runs
    import settings

    make = assembly.server_session_maker(paths, lambda: settings.DEFAULTS)
    info = {"model": "ollama/any", "mode": "workspace", "title": "t",
            "workspace": str(tmp_path / "w")}

    def scratch(session):
        return session.tool_context["sandbox"].private_tmp()

    folder = scratch(make("s1", info))
    for switch in ({"mode": "readOnly"}, {"workspace": str(tmp_path / "v")},
                   {"mode": "full"}, {"mode": "workspace"}):
        session = make("s1", {**info, **switch})
        # full runs bare: no box, no scratch folder of its own
        if switch.get("mode") != "full":
            assert scratch(session) == folder
    assert os.path.isdir(folder)
    assert scratch(make("s2", info)) != folder


def test_server_sessions_ask_through_the_runtime_and_have_no_terminal(
    paths, tmp_path
):
    # A session in default: its asks go to the runtime
    info = {"model": "scripted", "mode": "workspace", "title": "t", "workspace": "/"}
    session = assembly.server_session(
        paths,
        "s1",
        info,
        client=ScriptedModel([]),
        instructions=None,
        workspace=tmp_path / "workspace",
    )
    hooks = session.hooks.hooks
    # Interactive turns ask the user.
    approval = next(p for p in hooks if isinstance(p, AskApproval))
    assert isinstance(approval.user, UserApproval)
    # The session has one log, shared by the harness and the runtime
    assert session.log.path == paths.sessions / "s1.jsonl"


# Restarts


def test_messages_queued_before_a_restart_run_at_start(make_runtime, paths):
    models = {"Queued": ScriptedModel(ANSWER)}
    sid = send(make_runtime(models), "Queued")["session"]
    # A new runtime on the same files, as after a restart
    run_until_idle(make_runtime(models))
    assert log_of(paths, sid)[-1].entry.get("outcome") == "answered"


def test_an_old_turn_cut_off_by_a_restart_stays_blocked(make_runtime, paths):
    first = make_runtime({})
    sid = send(first, "Long job", msg_id="m1")["session"]
    row = first.store.rows(sid)[0]
    # What a crash mid-turn leaves: the user record and the row delivered
    log = first.log(sid)
    log.append("session", model="scripted", mode="workspace")
    log.append("user", inbox="m1", text="Long job")
    header, newline, tail = log.path.read_bytes().partition(b"\n")
    original = json.dumps({**json.loads(header), "format": 10}).encode() + newline + tail
    log.path.write_bytes(original)
    first.store.begin(row["arrival"], sid)
    session_before = first.store.session(sid)
    inbox_before = first.store.rows(sid)
    model = ScriptedModel(ANSWER)
    # A running reader rejects the changed file. A restart now rejects the whole
    # home before the runtime can begin repairing the delivered turn.
    with pytest.raises(timeline.OldLog, match="zero update --home"):
        first.read_branch(sid)
    with pytest.raises(ValueError, match="zero update --home") as error:
        make_runtime({"Long job": model})
    assert str(log.path) in str(error.value)
    assert first.store.session(sid) == session_before
    assert first.store.rows(sid) == inbox_before
    assert not model.calls
    assert log.path.read_bytes() == original
    assert not list(paths.sessions.glob("*.format-*.jsonl"))


def test_a_runtime_repairs_a_turn_with_a_log_cut_inside_utf8(make_runtime, paths):
    first = make_runtime({"Long job": ScriptedModel([])})
    sid = send(first, "Long job", msg_id="m1")["session"]
    row = first.store.rows(sid)[0]
    session = first.harness(sid)
    session.open_turn("Long job", inbox="m1", source="cli")
    log = session.log
    saved = log.path.read_bytes()
    first.store.begin(row["arrival"], sid)
    ending = encode_record(build_record(3, "turn_end", fields={"outcome": "answered", "answer": "café"}))
    cut = ending.index("é".encode("utf-8")) + 1
    with log.path.open("ab") as stream:
        stream.write(ending[:cut])
    after = make_runtime({"Long job": ScriptedModel(ANSWER)})
    run_until_idle(after)
    records = log_of(paths, sid)
    assert kinds(records) == [
        "sessions/header", "chat/user_message",
        "sessions/harness_note", "sessions/harness_note", "chat/assistant_reply",
        "sessions/step", "sessions/turn_end",
    ]
    assert [r.seq for r in records] == list(range(1, 8))
    assert [r.entry.get("kind") for r in records[2:4]] == ["restarted", "environment"]
    assert records[-1].entry.get("outcome") == "answered"
    assert after.store.rows(sid)[0]["resume_count"] == 1
    assert after.store.session(sid)["state"] == "idle"
    assert [r["status"] for r in after.store.rows(sid)] == ["done"]
    recovered = log.path.read_bytes()
    assert recovered.startswith(saved) and recovered.endswith(b"\n")
    assert ending[:cut] not in recovered


def test_a_user_record_written_just_before_a_crash_counts_as_begun(make_runtime, paths):
    # The crash fell between the log write and the row's update
    first = make_runtime({"Half started": ScriptedModel([])})
    sid = send(first, "Half started", msg_id="m1")["session"]
    session = first.harness(sid)
    session.open_turn("Half started", inbox="m1", source="cli")
    original = session.log.unfinished_turn()[0]
    after = make_runtime({"Half started": ScriptedModel(ANSWER)})
    run_until_idle(after)
    records = log_of(paths, sid)
    opening, = [record for record in records if entries.has(record.entry, "user_message")]
    assert opening == original
    assert records[-1].entry.get("outcome") == "answered"
    assert after.store.rows(sid)[0]["resume_count"] == 1


def test_a_turn_that_ended_before_its_row_was_closed_is_closed_at_start(
    make_runtime, paths
):
    first = make_runtime({})
    sid = send(first, "Nearly done", msg_id="m1")["session"]
    row = first.store.rows(sid)[0]
    log = Log(paths.sessions / f"{sid}.jsonl")
    log.append("user", inbox="m1", text="Nearly done")
    first.store.begin(row["arrival"], sid)
    log.append("turn_end", inbox="m1", outcome="answered", answer="done")
    after = make_runtime({"Nearly done": ScriptedModel([])})
    run_until_idle(after)
    assert kinds(log_of(paths, sid)) == ["chat/user_message", "sessions/turn_end"]
    assert after.store.session(sid)["state"] == "idle"
    assert [r["status"] for r in after.store.rows(sid)] == ["done"]


def test_after_a_restart_the_conversation_keeps_earlier_turns(
    make_runtime, paths
):
    first = make_runtime({"Free RAM?": ScriptedModel([{"content": "12 GB"}])})
    sid = send(first, "Free RAM?")["session"]
    run_until_idle(first)
    after = ScriptedModel([{"content": "2 GB"}])
    second = make_runtime({"Free RAM?": after})
    send(second, "And swap?", session=sid)
    run_until_idle(second)
    records = log_of(paths, sid)
    assert kinds(records) == [
        "sessions/header", "chat/user_message", "chat/assistant_reply",
        "sessions/step", "sessions/turn_end",
        "chat/user_message", "sessions/harness_note", "chat/assistant_reply",
        "sessions/step", "sessions/turn_end",
    ]
    # The restarted server gave the session a new scratch folder
    assert records[6].entry.get("kind") == "environment"
    # The model sees the earlier turn from the log
    asked = [unsent(m["content"]) for m in after.calls[0]
             if m["role"] == "user" or m.get("content") == records[6].entry.get("text")]
    assert asked == ["Free RAM?", "And swap?", records[6].entry.get("text")]


def test_stopping_refuses_new_messages_and_lets_the_turn_finish(make_runtime, paths):
    running, release = threading.Event(), threading.Event()

    class Held(ScriptedModel):
        def create(self, *args, **kwargs):
            running.set()
            release.wait(5)
            return super().create(*args, **kwargs)

    runtime = make_runtime({"Slow": Held(ANSWER)})
    sid = send(runtime, "Slow")["session"]
    runtime.start()
    assert running.wait(5)
    send(runtime, "Next", session=sid)
    stopper = threading.Thread(target=lambda: runtime.stop(timeout=5))
    stopper.start()
    while runtime.accepting:
        time.sleep(0.01)
    with pytest.raises(rt.Refused, match="shutting down"):
        send(runtime, "Too late")
    release.set()
    stopper.join(5)
    records = log_of(paths, sid)
    # The running turn finished; the queued one waits for the next start
    assert kinds(records) == [
        "sessions/header", "chat/user_message", "chat/assistant_reply",
        "sessions/step", "sessions/turn_end",
    ]
    assert [r["status"] for r in runtime.store.rows(sid)] == ["done", "queued"]


def test_the_store_lists_sessions_newest_first(paths):
    store = Store(paths.db)
    for n, sid in enumerate(["older", "newer"]):
        new = {"title": sid, "source": "cli", "model": "scripted",
               "mode": "workspace", "network": "on"}
        store.admit(f"m{n}", sid, "user", "cli", {"text": sid}, new_session=new)
        time.sleep(0.01)
    assert [s["id"] for s in store.sessions()] == ["newer", "older"]
    assert json.loads(store.rows("older")[0]["payload"]) == {"text": "older"}


def test_shutdown_drains_final_publication_and_release_callbacks(make_runtime, monkeypatch):
    runtime = make_runtime({"Finish": ScriptedModel(ANSWER)})
    entered = threading.Event()
    publish = threading.Event()
    released = threading.Event()
    finish = threading.Event()
    stopped = threading.Event()

    def final_state(sid):
        entered.set()
        assert publish.wait(3)

    def release(sid):
        released.set()
        assert finish.wait(3)

    def stop():
        assert runtime.stop()
        stopped.set()

    monkeypatch.setattr(runtime, "settled", final_state)
    monkeypatch.setattr(next(iter(runtime.services.values())), "session_released", release)
    runtime.start()
    send(runtime, "Finish")
    assert entered.wait(3)
    thread = threading.Thread(target=stop)
    thread.start()
    try:
        assert not stopped.wait(0.05)
        publish.set()
        assert released.wait(3)
        assert not stopped.wait(0.05)
    finally:
        publish.set()
        finish.set()
        thread.join(3)
    assert stopped.is_set()
