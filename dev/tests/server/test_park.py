"""Asks park on disk; a consent check reads the reply.

The runtime runs in-process with scripted models and a fake consent check; only
`touch` asks.
"""

import json

import pytest

from core import attribution, entries, replay, timeline
from helpers import Reader, assert_history_valid, attach_ask_when

from core.asking import CANCELLED, NOT_ASKED
from core.asking import PARK
from components.model.servers import Model
from components.permissions.consent import Consent, ConsentError, parse, question
import assembly
from server.main import build_runtime
from server.services import Refused
from dev.evalkit.scripted import ScriptedModel
from sessions.log import Log
from helpers import asks_for
from helpers import bash
from test_runtime import send

TOUCH_ASKS = asks_for("touch")


class FakeConsent:
    """Answers from a list; records what it was shown."""

    def __init__(self, answers=()):
        self.answers = list(answers)
        self.seen = []

    def decide(self, asked, reply):
        self.seen.append((asked, reply))
        return {"yes": self.answers.pop(0), "reason": "scripted"}


@pytest.fixture
def parking(paths, tmp_path):
    """parking(models, consent) → a Runtime whose sessions park on `touch`."""

    def make(models, consent=None):
        def session(sid, info, log=None, ask=PARK):
            built = assembly.server_session(
                paths, sid, info, log=log, ask=ask, client=models[info["title"]],
                instructions=None, workspace=tmp_path / "workspace",
                workspace_writes=True,
            )
            return attach_ask_when(built, TOUCH_ASKS, confinement=info.get("confinement"))

        consent = consent or FakeConsent()
        runtime = build_runtime(
            paths, session, model="scripted", make_consent=lambda model: consent
        )
        return runtime

    return make


def go(runtime):
    """Start the runtime once, then wait for it to rest. A started runtime
    runs a message as it comes, and a second start would find that turn's
    lock held and skip its session as in use."""
    if not runtime.started:
        runtime.start()
    assert runtime.wait(timeout=10), "the runtime didn't go idle"


def records(paths, sid):
    return Log(paths.sessions / f"{sid}.jsonl").records()


def results(paths, sid):
    return [r.entry.get("result") for r in records(paths, sid)
            if entries.has(r.entry, "tool_result")]


def park(runtime, text="q"):
    """Start a session on `text` and run it until it parks; its id."""
    sid = send(runtime, text)["session"]
    go(runtime)
    assert runtime.store.session(sid)["state"] == "waiting"
    return sid


def reply(runtime, sid, text, marked=True):
    ask = runtime.store.open_ask(sid)
    fields = {"reply_to": ask["id"]} if marked else {}
    send(runtime, text, session=sid, **fields)
    runtime.dispatch()
    assert runtime.wait(timeout=10)
    return ask


TRAIL = bash("echo before >> trail", "touch made", "echo after >> trail")


# ------------------------------------------------------------ parking


def test_an_ask_parks_the_turn_on_disk_and_nothing_of_it_runs(
    parking, paths, tmp_path
):
    models = {"q": ScriptedModel([TRAIL, {"content": "done"}])}
    runtime = parking(models)
    sid = park(runtime)
    log = records(paths, sid)
    ask = log[-1]
    assert entries.has(ask.entry, "ask") and ask.entry.get("command") == "touch made"
    assert ask.entry.get("why") == "rule: the call asks first"
    assert ask.entry.id.startswith("ask-")
    # What the ask is about; the why stays the reason
    assert ask.entry.get("about") == "It asks first."
    # The call before it ran; the step stays open: no step record, no turn_end
    assert not any(entries.has(r.entry, "step") or entries.has(r.entry, "turn_end")
                   for r in log)
    assert (tmp_path / "workspace/trail").read_text() == "before\n"
    assert not (tmp_path / "workspace/made").exists()
    # The ask kept as its parts: no reason of the agent's here
    assert ask.entry.get("reason") == ""
    row = runtime.store.open_ask(sid)
    assert (row["id"], row["status"]) == (ask.entry.id, "open")
    assert row["command"] == "touch made"
    assert (row["reason"], row["about"]) == ("", "It asks first.")
    # The session list and what is left once settled carry the parts
    listed = next(r for r in runtime.sessions() if r["id"] == sid)["ask"]
    left = runtime.settled(sid)["ask"]
    for shown in (listed, left):
        assert (shown["reason"], shown["about"]) == ("", "It asks first.")
    turn_row = runtime.store.rows(sid)[0]
    assert turn_row["status"] == "delivered" and turn_row["resume_count"] == 0
    assert timeline.parked_ask(log).entry.id == ask.entry.id


def test_a_marked_plain_yes_runs_the_call_and_the_rest_of_its_step(
    parking, paths, tmp_path
):
    models = {"q": ScriptedModel([TRAIL, {"content": "done"}])}
    consent = FakeConsent([True])
    runtime = parking(models, consent)
    sid = park(runtime)
    ask = reply(runtime, sid, "sure, go ahead")
    # The consent check saw only the question, with the grants it offers
    #, and the reply
    offers = "`touch` commands run without asking"
    assert consent.seen == [(
        {"tool": "run_command", "command": "touch made", "why": "rule: the call asks first",
         "choices": {
             "session": f"yes, and {offers} for the rest of this session",
             "saved": f"yes, and {offers} in every session from now on",
         }},
        "sure, go ahead",
    )]
    assert (tmp_path / "workspace/made").exists()
    # The call before the parked one didn't run again
    assert (tmp_path / "workspace/trail").read_text() == "before\nafter\n"
    answer = next(r for r in records(paths, sid) if entries.has(r.entry, "answer"))
    assert answer.entry.get("yes") and answer.entry.get("ask") == ask["id"]
    assert answer.entry.get("text") == "sure, go ahead"
    assert answer.entry.get("consent")["yes"]
    assert results(paths, sid)[1].endswith("(The user approved this.)")
    assert records(paths, sid)[-1].entry.get("outcome") == "answered"
    assert runtime.store.open_ask(sid) is None
    assert runtime.store.session(sid)["state"] == "idle"
    assert [r["status"] for r in runtime.store.rows(sid)] == ["done", "done"]
    session = runtime.live[sid]
    assert_history_valid(session.entries)
    assert session.entries == replay.replay(records(paths, sid))


def test_a_long_wait_is_named_in_the_result_and_not_counted_as_the_agents(
    parking, paths, monkeypatch
):
    models = {"q": ScriptedModel([TRAIL, {"content": "done"}])}
    runtime = parking(models, FakeConsent([True]))
    sid = park(runtime)
    log = Log(paths.sessions / f"{sid}.jsonl")
    # The ask, written an hour and three minutes ago
    lines = log.path.read_text().splitlines()
    ask = json.loads(lines[-1])
    from datetime import datetime, timedelta

    asked = datetime.fromisoformat(ask["entry"]["created_at"]) - timedelta(minutes=63)
    ask["entry"]["created_at"] = asked.isoformat()
    log.path.write_text("\n".join(lines[:-1] + [json.dumps(ask)]) + "\n")
    runtime.live.clear()
    reply(runtime, sid, "yes")
    assert results(paths, sid)[1].endswith(
        "(The user approved this 63 minutes after you asked.)"
    )
    end = records(paths, sid)[-1]
    assert end.entry.get("wait_seconds") >= 63 * 60
    assert end.entry.get("agent_seconds") < 60


def test_a_message_instead_cancels_and_the_model_can_ask_again(
    parking, paths, tmp_path
):
    models = {"q": ScriptedModel([
        TRAIL,
        bash("touch made"),
        {"content": "done"},
    ])}
    consent = FakeConsent([False, True])
    runtime = parking(models, consent)
    sid = park(runtime)
    first = reply(runtime, sid, "why do you need that file?")
    assert len(consent.seen) == 1
    assert results(paths, sid)[1:] == [CANCELLED, NOT_ASKED]
    answer, = [r for r in records(paths, sid) if entries.has(r.entry, "answer")]
    assert answer.entry.get("text") == "why do you need that file?"
    assert answer.entry.get("as_message")
    assert answer.entry.get("interaction")["target"]["ask"] == first["id"]
    inbox = answer.entry.get("inbox")
    assert sum(r.entry.get("inbox") == inbox for r in records(paths, sid)) == 1
    # The model's next step made the same call: not a repeat, asked again
    second = runtime.store.open_ask(sid)
    assert second["id"] != first["id"] and second["command"] == "touch made"
    reply(runtime, sid, "ok")
    assert (tmp_path / "workspace/made").exists()
    assert records(paths, sid)[-1].entry.get("outcome") == "answered"
    assert [r["status"] for r in runtime.store.query("SELECT * FROM asks")] == [
        "cancelled", "approved",
    ]
    assert_history_valid(runtime.live[sid].entries)


def test_a_marked_reply_that_is_not_a_plain_yes_cancels(parking, paths, tmp_path):
    models = {"q": ScriptedModel([TRAIL, {"content": "I'll wait."}])}
    consent = FakeConsent([False])
    runtime = parking(models, consent)
    sid = park(runtime)
    reply(runtime, sid, "yes, but dry-run first")
    assert consent.seen[0][1] == "yes, but dry-run first"
    assert not (tmp_path / "workspace/made").exists()
    answer = next(r for r in records(paths, sid) if entries.has(r.entry, "answer"))
    assert not answer.entry.get("yes")
    assert answer.entry.get("consent") == {"yes": False, "reason": "scripted"}
    assert results(paths, sid)[1] == CANCELLED


def test_a_late_yes_for_a_closed_ask_is_refused(parking, paths):
    models = {"q": ScriptedModel([
        TRAIL, {"content": "done"}, {"content": "That already ran."},
    ])}
    consent = FakeConsent([True])
    runtime = parking(models, consent)
    sid = park(runtime)
    ask = reply(runtime, sid, "yes")
    before = records(paths, sid)
    with pytest.raises(Refused, match="no longer waits"):
        send(runtime, "yes", session=sid, reply_to=ask["id"])
    assert len(consent.seen) == 1
    assert records(paths, sid) == before


def test_a_reply_marked_for_another_ask_is_not_consent(parking, paths, tmp_path):
    models = {"q": ScriptedModel([TRAIL, {"content": "ok"}])}
    consent = FakeConsent([True])
    runtime = parking(models, consent)
    sid = park(runtime)
    with pytest.raises(Refused, match="no longer waits"):
        send(runtime, "yes", session=sid, reply_to="ask-older")
    runtime.dispatch()
    assert runtime.wait(timeout=10)
    assert consent.seen == []
    assert not (tmp_path / "workspace/made").exists()
    assert runtime.store.open_ask(sid) is not None


def test_stop_does_nothing_to_a_parked_turn(parking, paths):
    models = {"q": ScriptedModel([TRAIL, {"content": "done"}])}
    runtime = parking(models)
    sid = park(runtime)
    before = records(paths, sid)
    assert runtime.stop_turn(sid, "stop-1", "desk") == {
        "stopped": False, "withdrawn": [],
        "stopped_descendants": [], "settled": True,
    }
    assert records(paths, sid) == before
    assert runtime.store.session(sid)["state"] == "waiting"


def test_another_session_runs_while_one_waits(parking, paths):
    models = {
        "q": ScriptedModel([TRAIL, {"content": "done"}]),
        "other": ScriptedModel([{"content": "12 GB free"}]),
    }
    runtime = parking(models)
    sid = park(runtime)
    other = send(runtime, "other")["session"]
    runtime.dispatch()
    assert runtime.wait(timeout=10)
    assert records(paths, other)[-1].entry.get("answer") == "12 GB free"
    assert runtime.store.session(sid)["state"] == "waiting"


# ------------------------------------------------------------ restarts


def test_a_parked_turn_survives_a_restart_without_a_resume(parking, paths, tmp_path):
    models = {"q": ScriptedModel([TRAIL, {"content": "done"}])}
    runtime = parking(models)
    sid = park(runtime)
    # A new process: the boot repair leaves the parked turn waiting
    again = parking(models, FakeConsent([True]))
    go(again)
    assert again.store.session(sid)["state"] == "waiting"
    assert again.store.rows(sid)[0]["resume_count"] == 0
    assert not any(entries.has(r.entry, "note") for r in records(paths, sid))
    reply(again, sid, "yes")
    assert (tmp_path / "workspace/made").exists()
    assert records(paths, sid)[-1].entry.get("outcome") == "answered"


def test_a_kill_before_the_asks_row_writes_it_at_boot(parking, paths):
    models = {"q": ScriptedModel([TRAIL, {"content": "done"}])}
    runtime = parking(models)
    sid = park(runtime)

    def lost(db):
        db.execute("DELETE FROM asks")
        db.execute("UPDATE sessions SET state = 'running'")

    runtime.store.write(lost)
    again = parking(models)
    go(again)
    ask = timeline.parked_ask(records(paths, sid))
    assert again.store.open_ask(sid)["id"] == ask.entry.id
    assert again.store.session(sid)["state"] == "waiting"


def test_a_kill_after_a_yes_never_runs_the_call_twice(parking, paths, tmp_path):
    models = {"q": ScriptedModel([TRAIL, {"content": "I'll check."}])}
    runtime = parking(models)
    sid = park(runtime)
    ask = timeline.parked_ask(records(paths, sid))
    # The yes was logged; the server died before the call's result was
    Log(paths.sessions / f"{sid}.jsonl").append(
        "answer", ask=ask.entry.id, call=entries.linked_to(ask.entry, "asks_about"),
        yes=True, inbox="r1",
        source="desk", text="yes", consent=None, waited=1.0,
    )
    again = parking(models)
    go(again)
    tool = [r for r in records(paths, sid) if entries.has(r.entry, "tool_result")]
    assert tool[1].entry.get("result") == replay.UNKNOWN
    assert not tool[1].entry.get("ran")
    assert not (tmp_path / "workspace/made").exists()
    assert again.store.rows(sid)[0]["resume_count"] == 1
    assert records(paths, sid)[-1].entry.get("outcome") == "answered"


def test_a_kill_after_a_cancel_keeps_the_reply_as_a_message(parking, paths):
    models = {"q": ScriptedModel([TRAIL, {"content": "Because."}])}
    runtime = parking(models)
    sid = park(runtime)
    ask = timeline.parked_ask(records(paths, sid))
    # The reply was admitted and logged as a cancel; then the server died
    # (admitted by a runtime that hasn't started, and the first one is at rest:
    # nothing takes it yet)
    send(parking(models), "why?", session=sid, msg_id="r1", reply_to=ask.entry.id)
    Log(paths.sessions / f"{sid}.jsonl").append(
        "answer", ask=ask.entry.id, call=entries.linked_to(ask.entry, "asks_about"),
        yes=False, inbox="r1",
        source="cli", text="why?", as_message=True, consent=None, waited=1.0,
    )
    again = parking(models)
    go(again)
    recovered = [r for r in records(paths, sid) if r.entry.get("inbox") == "r1"]
    assert len(recovered) == 1 and entries.has(recovered[0].entry, "answer")
    assert sum("why?" in entries.project(m) for m in again.live[sid].entries) == 1
    assert {r["id"]: r["status"] for r in again.store.rows(sid)}["r1"] == "done"
    assert records(paths, sid)[-1].entry.get("answer") == "Because."
    assert_history_valid(again.live[sid].entries)


# ------------------------------------------------------- the services


def test_with_nobody_there_an_ask_never_parks(scripted, tmp_path):
    session, _ = scripted([bash("touch x"), {"content": "."}],
                          ask_when=TOUCH_ASKS)
    assert session.run_turn("q") == "answered"
    result = replay.replay(session.log.records())[3]
    assert "nobody is here to answer" in entries.project(result)


def test_consent_reads_only_the_question_and_the_reply():
    model = ScriptedModel([{"content": '{"yes": true, "reason": "plain yes"}'}])
    consent = Consent(Model("scripted", model, timeout=30))
    asked = {"tool": "run_command", "command": "touch x", "why": "rule: the call asks first"}
    verdict = consent.decide(asked, "go ahead")
    assert verdict["yes"] is True and verdict["reason"] == "plain yes"
    messages = model.calls[0]
    assert [m["role"] for m in messages] == ["system", "user"]
    assert json.dumps("go ahead") in messages[1]["content"]
    assert json.dumps(asked) in messages[1]["content"]


@pytest.mark.parametrize("content", ["maybe", '{"yes": "true", "reason": "x"}', ""])
def test_a_consent_check_that_fails_is_not_a_yes(content):
    model = ScriptedModel([{"content": content}])
    consent = Consent(Model("scripted", model, timeout=30))
    verdict = consent.decide({"tool": "run_command", "command": "x", "why": "y"}, "yes")
    assert verdict["yes"] is False and "error" in verdict


def test_a_consent_api_error_is_not_a_yes():
    error = RuntimeError("Failed at https://fixture:secret@example.test/api?token=secret")
    down = ScriptedModel([{"raise": error}])
    consent = Consent(Model("scripted", down, timeout=30))
    verdict = consent.decide({"tool": "run_command", "command": "x", "why": "y"}, "yes")
    assert verdict == {**verdict, "yes": False, "error": "RuntimeError"}


def test_consent_parse_wants_a_boolean():
    assert parse('{"yes": false, "reason": "a question"}') == {
        "yes": False, "reason": "a question",
    }
    with pytest.raises(ConsentError):
        parse('{"reason": "no verdict"}')


def test_question_is_what_the_user_saw():
    ask = {"tool": "run_command", "command": "touch x", "why": "w", "ask": "a", "call": "c"}
    assert question(ask) == {"tool": "run_command", "command": "touch x", "why": "w"}


# ------------------------------------------------------- the commands


class Admitting:
    """A client connection that hands messages straight to the runtime."""

    source = "desk"

    def __init__(self, runtime):
        self.runtime = runtime
        self.sent = []

    def send(self, text, session=None, mode=None, model=None, reply_to=None):
        self.sent.append((text, session, reply_to))
        return send(self.runtime, text, session=session, reply_to=reply_to)

    def sessions(self):
        return self.runtime.sessions()


def test_show_names_the_waiting_question_and_its_age(parking, paths):
    from apps.cli import main as zero

    models = {"q": ScriptedModel([TRAIL, {"content": "done"}])}
    runtime = parking(models)
    sid = park(runtime)
    text = zero.show(Reader(paths), sid)
    # The reason the user reads is the agent's own: none here; the rule's
    # is in what the ask is about
    assert "ZERO  asks: touch made\n" in text
    assert text.endswith(
        "(waiting under a minute for your answer)"
    )
    assert "(working on it)" not in text


class Stream(list):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass


class Piped:
    """What `zero -p` reaches: a session list, its history, a watch."""

    def __init__(self, sessions, events):
        self.list = sessions
        self.events = events
        self.sent = []
        self.watched = []

    def sessions(self):
        return self.list

    def history(self, session, limit=None):
        return [{"seq": 7}], 6

    def send(self, text, **options):
        self.sent.append((text, options))
        return {"session": options["session"] or "new", "id": "m"}

    def watch(self, session, after=0):
        self.watched.append((session, after))
        return Stream(self.events)


def piped(*argv):
    from apps.cli import main as zero

    return zero.parser_for(["-p", *argv])[1]


def test_zero_p_to_a_waiting_session_replies_marked_for_its_ask(capsys):
    from apps.cli import main as zero

    ask = {"id": "ask-1", "tool": "run_command", "command": "touch made", "why": "rule"}
    connection = Piped(
        [{"id": "20261029-120000-abcd", "ask": ask}],
        [{"record": {"seq": 8, "time": "", "entry": {
            "type": "sessions/answer", "fields": {"ask": "ask-1", "inbox": "m"},
        }}},
         {"record": {"seq": 9, "time": "", "entry": {
             "type": "sessions/turn_end",
             "fields": {"outcome": "answered", "answer": "made", "seconds": 1},
         }}},
         {"settled": {"ask": None, "jobs": []}}],
    )
    args = piped("go ahead", "--session", "20261029", "--reply-to", "ask-1")
    assert zero.print_turn(connection, args, "/w") == 0
    assert connection.sent[0][0] == "go ahead"
    assert connection.sent[0][1]["reply_to"] == "ask-1"
    assert connection.sent[0][1]["session"] == "20261029-120000-abcd"
    # Followed from the newest record before the reply, so nothing is missed
    assert connection.watched == [("20261029-120000-abcd", 7)]
    assert capsys.readouterr().out.startswith("made  (1 s)")


def test_zero_p_prints_the_question_and_exits_2_when_the_session_settles_on_it(
    capsys
):
    from apps.cli import main as zero

    # The choices are the ask's, as the server names them
    ask = {"id": "a", "tool": "run_command", "command": "touch x",
           "why": "rule: the call asks first: to start", "reason": "to start",
           "about": "It asks first.", "choices": ["yes", "session", "no"]}
    connection = Piped([], [
        {"record": {"seq": 1, "time": "", "entry": {
            "type": "chat/user_message", "fields": {"inbox": "m"},
        }}},
        {"record": {"seq": 2, "time": "", "entry": {
            "type": "sessions/ask",
            "fields": {"tool": "run_command", "command": "touch x"},
        }}},
        {"settled": {"ask": ask, "jobs": []}},
    ])
    assert zero.print_turn(connection, piped("make x"), "/w") == 2
    assert capsys.readouterr().out.splitlines() == [
        "? run_command: touch x (to start)",
        "It asks first.",
        "Answer with: zero -p [TEXT] --session new --reply-to a [--choice "
        "yes|session|no]",
    ]


def test_zero_p_events_prints_every_event_and_keeps_the_exit_status(capsys):
    import json

    from apps.cli import main as zero

    events = [
        {"record": {"seq": 1, "time": "", "entry": {
            "type": "chat/user_message", "fields": {"text": "q"},
        }}},
        {"record": {"seq": 2, "time": "", "entry": {
            "type": "sessions/turn_end", "fields": {"outcome": "failed"},
        }}},
        {"settled": {"ask": None, "jobs": ["job-1"]}},
    ]
    connection = Piped([], events)
    assert zero.print_turn(connection, piped("q", "--events"), "/w") == 1
    out = capsys.readouterr().out.splitlines()
    assert [json.loads(line) for line in out] == events


def test_the_consent_cases_load_and_are_scored_with_false_yes_apart(lab_evals):
    import importlib.util

    path = lab_evals / "consent_eval.py"
    spec = importlib.util.spec_from_file_location("consent_eval", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    cases = module.load_cases()
    assert len(cases) >= 20
    assert {c["label"] for c in cases} == {"yes", "no"}
    assert cases[0]["question"]["command"] == "rm -rf ~/Downloads/old-isos"
    # A crossing's question in its tool's one sentence, as the
    # asks put it
    leave = next(c for c in cases if c["name"] == "leave_sure")
    assert module.asked(leave) == {
        "tool": "run_command", "command": "pip install --user requests",
        "why": "rule: it runs outside the sandbox, with the user's permissions "
               "and the network: pip needs the network to download the package",
    }
    picked = [c for c in cases if c["name"] in ("y", "n")]
    replies = [{"content": '{"yes": true, "reason": "x"}'}] * 2
    results = module.run(picked, ["scripted"], 1,
                         client_for=lambda model: ScriptedModel(replies))
    assert [r["score"] for r in results] == ["agree", "false_yes"]
    assert "1/2 agree, 1 false yes, 0 false no, 0 false grants, 0 missed " \
        "grants, errors=0" in module.table(
        results, ["scripted"]
    )


def test_a_kill_between_the_answer_and_its_row_closes_the_ask_at_boot(
        parking, paths):
    # The answer was logged; the server died before the ask's row was closed.
    # Left open, the session would say "a question is waiting" from then on
    models = {"q": ScriptedModel([TRAIL, {"content": "done"}])}
    runtime = parking(models)
    sid = park(runtime)
    ask = timeline.parked_ask(records(paths, sid))
    again = parking(models)
    reply_id = "late-reply"
    send(again, "yes", session=sid, msg_id=reply_id, reply_to=ask.entry.id)
    Log(paths.sessions / f"{sid}.jsonl").append(
        "answer", ask=ask.entry.id, call=entries.linked_to(ask.entry, "asks_about"),
        yes=True, inbox=reply_id,
        source="desk", text="yes", consent=None, waited=1.0,
    )
    go(again)
    assert again.store.open_ask(sid) is None
    assert again.store.session(sid)["state"] != "waiting"


def test_reply_keeps_its_sender_action_and_target_after_restart(parking, paths):
    from server import replies
    from components.session_search.index import Index
    from components.session_search.search import find

    def question(words):
        return {"tools": [("ask", {"question": words, "options": ["Blue"]})]}

    models = {"q": ScriptedModel([
        question("First colour?"), question("Second colour?"), {"content": "Done."},
        {"content": "Follow-up done."},
    ])}
    runtime = parking(models)
    sid = park(runtime)
    first = runtime.store.open_ask(sid)["id"]
    queued = send(runtime, "separate task", session=sid)
    assert queued["handled_as"] == "queued"
    assert runtime.wait(timeout=3)
    assert runtime.store.open_ask(sid)["id"] == first
    fields = dict(session=sid, msg_id="decision", reply_to=first, choice="1")
    send(runtime, "Blue", source="web", **fields)
    assert runtime.wait(timeout=3)
    second = runtime.store.open_ask(sid)["id"]
    assert second != first
    again = parking(models)
    go(again)
    assert not send(again, "Blue", source="web", **fields)["admitted"]
    with pytest.raises(Refused):
        send(again, "Blue", source="terminal-42", **fields)
    with pytest.raises(Refused):
        send(again, "Blue", session=sid, source="terminal-42", reply_to=first)
    assert again.store.open_ask(sid)["id"] == second
    rows, _ = again.history(sid)
    answer, = [r for r in rows if entries.has(r.entry, "answer")]
    event = answer.entry.get("interaction")
    assert event == {"sender": "web", "action": "answer",
                     "target": {"session": sid, "ask": first}}
    from protocol import entries as wire_entries

    assert wire_entries.interaction(replies.record(answer)) == event
    assert wire_entries.interaction(
        replies.event({"record": answer})["record"]
    ) == event
    index = Index(paths.home / "test-search.sqlite", again.read_verified_records)
    try:
        hits = find(index, again.sessions(), paths.sessions, session=sid, query="Blue")
        hit, = [r for r in hits["records"] if r["seq"] == answer.seq]
        assert hit["interaction"] == event
        near = find(index, again.sessions(), paths.sessions, session=sid,
                    around=answer.seq)
        assert next(r for r in near["records"] if r["seq"] == answer.seq)[
            "interaction"] == event
    finally:
        index.close()
    send(again, "Blue", session=sid, reply_to=second, choice="1")
    assert again.wait(timeout=5)
    messages = [r.entry.get("text") for r in records(paths, sid)
                if attribution.is_turn_input(r.entry)]
    assert messages == ["q", "separate task"]


def test_competing_clients_can_claim_the_same_question_only_once(parking, paths):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    models = {"q": ScriptedModel([TRAIL, {"content": "Done."}])}
    first = parking(models)
    sid = park(first)
    ask = first.store.open_ask(sid)["id"]
    offline = parking(models)
    ready = Barrier(2)

    def submit(source):
        ready.wait(timeout=5)
        try:
            return send(offline, "Yes", session=sid, reply_to=ask,
                        choice="yes", source=source)["admitted"]
        except Refused:
            return False

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(submit, ("web", "terminal-42"))) == [False, True]
    again = parking(models)
    go(again)
    answers = [r for r in records(paths, sid) if entries.has(r.entry, "answer")]
    [answer] = answers
    assert answer.entry.get("interaction")["target"]["ask"] == ask
