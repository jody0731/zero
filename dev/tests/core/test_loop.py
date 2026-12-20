"""The loop. Only the model is scripted; bash really runs (the bash tool on its
own: shell/test_bash.py).

Two rules borrowed from DSH: mock only the LLM, and verify the world (what really
happened), not the self-report (what the agent says happened).
"""

from core import entries
from helpers import wire_history
import json

import httpx2
import pytest
from helpers import ASK_ALL, assert_history_valid, saved_turn, tool_results, unsent
from openai import APIConnectionError, BadRequestError

from core import loop, replay
from core.control import Control, Stopped
from sessions.log import Log

REQUEST = httpx2.Request("POST", "http://localhost:11434/v1/chat/completions")


# ------------------------------------------------------------- the loop


def test_answers_after_a_real_tool_call(scripted):
    session, model = scripted(
        [
            {"tools": [("run_command", {"command": "echo hello"})]},
            {"content": "It said hello."},
        ]
    )
    assert session.run_turn("Say hello") == "answered"
    assert model.done
    result = tool_results(session)[0]
    # The command really ran, and the result has Codex's header
    assert "Exit code: 0" in result
    assert "Wall time:" in result
    assert "hello" in result
    assert saved_turn(session)["answer"] == "It said hello."


def test_follow_up_turn_sees_the_earlier_turn(scripted):
    session, model = scripted([{"content": "Hi."}, {"content": "You said hello."}])
    session.run_turn("hello")
    session.run_turn("what did I say?")
    shown = [m["content"] for m in unsent(model.calls[1])]
    assert "hello" in shown
    assert shown[2] == "Hi."


def test_environment_is_in_the_system_prompt(scripted):
    session, _ = scripted([])
    system = session.entries[0].get("text")
    assert "Environment" in system
    assert "date:" in system
    assert all(f"- {field}: " in system for field in ("os", "shell", "mode", "network", "workspace"))


# ------------------------------------------------------------------ caps


def test_repeat_guard_denies_repeats_and_lets_the_turn_go_on(scripted):
    # The turn isn't ended as stuck: the model may change course
    date = {"tools": [("run_command", {"command": "date"})]}
    session, model = scripted([date, date, date, {"content": "It's today."}])
    assert session.run_turn("q") == "answered"
    assert model.done
    results = tool_results(session)
    assert "Exit code: 0" in results[0]
    assert results[1].startswith("Not run: the same call ran at step 1, 0 s ago")
    # A call held back didn't run: the step named is still the one that did
    assert results[2].startswith("Not run: the same call ran at step 1,")


def test_retest_after_edit_in_the_same_turn_uses_the_changed_workspace(scripted):
    check = ("run_command", {"command": "grep -x ready state"})
    session, _ = scripted([
        {"tools": [("write_file", {"path": "state", "content": "pending\n"}), check]},
        {"tools": [("edit_file", {"path": "state", "old_string": "pending", "new_string": "ready"}), check]},
        {"tools": [check]},
        {"content": "Checked."},
    ], mode="workspace")
    assert session.run_turn("Fix the failing check.") == "answered"
    _, before, _, after, duplicate = tool_results(session)
    assert "Exit code: 1" in before
    assert "Exit code: 0" in after and "ready" in after
    assert "same call ran at step 2" in duplicate


def test_failed_command_can_change_a_previously_read_file(scripted):
    read = ("read_file", {"path": "state"})
    session, _ = scripted([
        {"tools": [("write_file", {"path": "state", "content": "before\n"}), read]},
        {"tools": [("run_command", {"command": "echo after > state; exit 1"}), read]},
        {"content": "Checked."},
    ], mode="workspace")
    assert session.run_turn("Read the partial output.") == "answered"
    _, original, command, changed = tool_results(session)
    assert "before" in original
    assert "Exit code: 1" in command
    assert "after" in changed and "same call ran" not in changed


def test_observations_preserve_repeat_detection_across_a_read_batch(scripted):
    read = ("read_file", {"path": "state"})
    session, _ = scripted([
        {"tools": [("write_file", {"path": "state", "content": "ready\n"}), read]},
        {"tools": [("read_file", {"path": "other"}), read]},
        {"content": "Checked."},
    ], mode="workspace")
    assert session.run_turn("Read the files.") == "answered"
    _, original, _, repeated = tool_results(session)
    assert "ready" in original
    assert "same call ran at step 1" in repeated


def test_a_call_denied_before_it_ran_isnt_a_repeat_when_made_again(scripted):
    # Denied by another hook (here, a cancelled ask's box), it never ran: made
    # again, it is weighed afresh, not refused as "the same call ran"
    from core.hooks import Deny, Hook

    class FirstDenied(Hook):
        def __init__(self):
            self.seen = 0

        def before_tool(self, call):
            self.seen += 1
            return Deny("Not run: the user declined.") if self.seen == 1 else None

    date = {"tools": [("run_command", {"command": "date"})]}
    session, model = scripted([date, date, {"content": "It's today."}],
                              hooks=[FirstDenied()])
    assert session.run_turn("q") == "answered"
    results = tool_results(session)
    assert results[0].startswith("Not run: the user declined.")
    assert "Exit code: 0" in results[1]


def test_a_repeat_runs_again_once_the_world_may_have_changed(scripted, monkeypatch):
    import settings

    # A download checked twice, the second time after a wait
    monkeypatch.setitem(settings.DEFAULTS, "repeat_after_seconds", 0)
    date = {"tools": [("run_command", {"command": "date"})]}
    session, model = scripted([date, date, {"content": "It's today."}])
    assert session.run_turn("q") == "answered"
    assert all("Exit code: 0" in r for r in tool_results(session))


# --------------------------------------------------------- format errors


def test_three_bad_calls_in_a_row_end_the_turn(scripted):
    session, _ = scripted(
        [
            {"tools": [("run_command", "{not json")]},
            {"tools": [("nope", {})]},
            {"tools": [("run_command", {"cmd": "ls"})]},
        ]
    )
    assert session.run_turn("q") == "broken_replies"
    results = tool_results(session)
    assert "not valid JSON" in results[0]
    assert "unknown tool 'nope'" in results[1]
    assert "missing arguments ['command']" in results[2]
    assert 'Expected: {"command": "<string>", ' in results[2]
    assert '"outside_sandbox": "<boolean, optional>"' in results[2]


def test_a_good_call_resets_the_format_error_count(scripted):
    session, _ = scripted(
        [
            {"tools": [("run_command", "{oops 1")]},
            {"tools": [("run_command", "{oops 2")]},
            {"tools": [("run_command", {"command": "true"})]},
            {"tools": [("run_command", "{oops 3")]},
            {"tools": [("run_command", "{oops 4")]},
            {"content": "done"},
        ]
    )
    assert session.run_turn("q") == "answered"


def test_cut_off_reply_is_not_taken_as_the_answer(scripted):
    session, model = scripted(
        [{"content": "The answer is", "finish_reason": "length"}, {"content": "42."}]
    )
    assert session.run_turn("q") == "answered"
    assert saved_turn(session)["answer"] == "42."
    # The model was told why
    assert loop.prompts.PROMPTS.notice("cut_off") in [m["content"] for m in model.calls[1]]


# ------------------------------------------------------------- retries


def test_temporary_model_errors_are_retried(scripted):
    down = APIConnectionError(request=REQUEST)
    session, model = scripted([{"raise": down}, {"raise": down}, {"content": "ok"}])
    assert session.run_turn("q") == "answered"
    assert saved_turn(session)["steps"][0]["retries"] == 2


def test_each_retry_is_logged_and_kept_from_the_model(scripted):
    down = APIConnectionError(request=REQUEST)
    session, model = scripted([{"raise": down}, {"content": "ok"}])
    assert session.run_turn("q") == "answered"
    retries = [r for r in session.log.records() if entries.has(r.entry, "retry")]
    assert [(r.entry.get("step"), r.entry.get("retry")) for r in retries] == [(1, 1)]
    assert retries[0].entry.get("error") == str(down)
    assert all(m.get("role") != "retry" for m in wire_history(session))
    assert str(down) not in [m.get("content") for m in model.calls[1]]
    assert_history_valid(wire_history(session))


def test_retries_give_up_after_the_limit(scripted):
    down = APIConnectionError(request=REQUEST)
    session, model = scripted([{"raise": down}] * 4, model_retries=3)
    assert session.run_turn("q") == "model_error"
    assert len(model.calls) == 4


def test_a_bad_request_is_not_retried(scripted):
    response = httpx2.Response(400, request=REQUEST)
    bad = BadRequestError("invalid parameter", response=response, body=None)
    session, model = scripted([{"raise": bad}, {"content": "never reached"}])
    assert session.run_turn("q") == "model_error"
    assert len(model.calls) == 1


# ------------------------------------------------ approvals and interrupts


def test_declined_command_does_not_run(scripted, tmp_path):
    marker = tmp_path / "workspace" / "should-not-exist"
    session, _ = scripted(
        [{"tools": [("run_command", {"command": f"touch {marker}"})]}, {"content": "ok"}],
        mode="workspace",
        ask_when=ASK_ALL,
        ask=lambda call, why: False,
    )
    assert session.run_turn("q") == "answered"
    assert tool_results(session)[0].startswith("Declined")
    # Verify the world, not the self-report
    assert not marker.exists()


def test_interrupt_keeps_history_valid_and_chat_continues(scripted):
    def ctrl_c(call, why):
        raise KeyboardInterrupt

    session, model = scripted(
        [
            {"tools": [("run_command", {"command": "true"}), ("run_command", {"command": "echo 2"})]},
            {"content": "You interrupted me."},
        ],
        mode="workspace",
        ask_when=ASK_ALL,
        ask=ctrl_c,
    )
    assert session.run_turn("q") == "interrupted"
    assert_history_valid(wire_history(session))
    assert wire_history(session)[-1]["content"] == loop.prompts.PROMPTS.notice("interrupted")
    tool_messages = [m["content"] for m in wire_history(session) if m["role"] == "tool"]
    assert tool_messages == [loop.NOT_STARTED, loop.NOT_STARTED]
    # The next turn works: the API would have rejected a broken history
    assert session.run_turn("what happened?") == "answered"


def test_a_crash_doesnt_tell_the_model_the_user_interrupted(scripted, monkeypatch):
    two = {"tools": [("run_command", {"command": "date"}), ("run_command", {"command": "id"})]}
    session, _ = scripted([two])
    real = loop.Session.execute

    def execute(self, call):
        if call.args.get("command") == "date":
            raise RuntimeError("a bug")
        return real(self, call)

    monkeypatch.setattr(loop.Session, "execute", execute)
    with pytest.raises(RuntimeError):
        session.run_turn("q")
    results = [r for r in session.log.records() if entries.has(r.entry, "tool_result")]
    assert results and all("interrupted" not in r.entry.get("result") for r in results)
    assert any(r.entry.get("result") == loop.CRASHED_FIRST for r in results)


@pytest.mark.parametrize(("interrupt", "detail"), [
    (None, None), (KeyboardInterrupt, "Ctrl+C"), (Stopped, "requested stop"),
], ids=["crash", "ctrl-c", "stop"])
def test_dangling_call_write_failure_preserves_the_turn_end(scripted, monkeypatch, interrupt, detail):
    output_error = RuntimeError("could not write the tool result")
    cleanup_error = RuntimeError("could not write the dangling call result")
    attempts = []

    def stop_before_tool(call, why):
        raise interrupt()

    arguments = {} if interrupt is None else {"command": "true"}
    session, _ = scripted(
        [{"tools": [("run_command", arguments)]}], mode="workspace", ask_when=ASK_ALL,
        ask=stop_before_tool if interrupt is not None else None,
    )
    append = session.log.append

    def fail_tool_write(kind, /, **fields):
        if kind != "tool":
            return append(kind, **fields)
        closed = fields.get("closed")
        attempts.append(closed)
        if closed is None:
            raise output_error
        raise cleanup_error from None

    monkeypatch.setattr(session.log, "append", fail_tool_write)
    control = Control()
    control.stop_detail = "requested stop"
    turn = session.open_turn("Run the command.", control=control)

    if interrupt is None:
        with pytest.raises(RuntimeError) as raised:
            session.run(turn)
        assert raised.value is output_error
        assert attempts == [None, "not_started"]
    else:
        assert session.run(turn) == "interrupted"
        assert attempts == ["not_started"]

    records = Log(session.log.path).records()
    end, = [record.entry for record in records if entries.has(record.entry, "turn_end")]
    assert end.get("outcome") == ("crashed" if interrupt is None else "interrupted")
    assert end.get("detail") == detail
    assert "RuntimeError: could not write the dangling call result" in end.get("error")
    if interrupt is None:
        assert "RuntimeError: could not write the tool result" in end.get("error")
    result, = [entry for entry in replay.replay(records) if entries.has(entry, "tool_result")]
    assert result.get("closed") == "not_started"
    assert result.get("result") == (loop.CRASHED_FIRST if interrupt is None else loop.NOT_STARTED)
