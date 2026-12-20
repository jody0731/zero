"""Stop, steer, and unattended asks, using real commands and scripted models."""

import json
import os
import signal
import threading
import time

import pytest
from helpers import (
    ASK_ALL, assert_history_valid, entry_records, run_bash, saved_turn, tool_results,
    unsent,
)

from core import entries
import components.shell.tool as bash_tool
from core import loop, attribution, replay as replay_log, timeline
from core.control import Control, Stopped
from core.hooks import Hook
from core.asking import DECLINED
from components.permissions.approval import AskApproval, UserApproval, REFUSED
from helpers import bash
from components.sandbox.sandbox import Unsandboxed


def wait_for(predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "condition did not become true"
        time.sleep(0.01)


def control_for(session, pending):
    def delivered(steer):
        assert session.log.records()[-1].entry.get("inbox") == steer["inbox"]
        pending.remove(steer)

    return Control(steers=lambda: list(pending), delivered=delivered)


def test_stop_kills_the_running_command_and_closes_history(
    scripted, tmp_path, monkeypatch
):
    control = Control()
    control.stop_detail = "stop from terminal-two"
    session, _ = scripted([bash("echo started > started; sleep 30")])
    procs = []
    popen = bash_tool.subprocess.Popen

    def capture(*args, **kwargs):
        proc = popen(*args, **kwargs)
        procs.append(proc)
        return proc

    monkeypatch.setattr(bash_tool.subprocess, "Popen", capture)

    def stop():
        wait_for(lambda: (tmp_path / "workspace/started").exists())
        control.stop.set()

    stopper = threading.Thread(target=stop)
    stopper.start()
    started = time.monotonic()
    try:
        assert session.run(session.open_turn("q", control=control)) == "interrupted"
    finally:
        control.stop.set()
        stopper.join(5)
    assert time.monotonic() - started < 2.5
    assert procs and procs[0].poll() is not None
    with pytest.raises(ProcessLookupError):
        os.killpg(procs[0].pid, 0)
    records = session.log.records()
    tool = next(r for r in records if entries.has(r.entry, "tool_result"))
    assert tool.entry.get("result").startswith("Interrupted by the user while running")
    assert records.index(tool) < len(records) - 2
    assert records[-2].entry.get("text") == loop.prompts.PROMPTS.notice("interrupted")
    assert records[-1].entry.get("detail") == "stop from terminal-two"
    assert_history_valid(session.entries)


def stop_when(event, control):
    """Stop the turn once `event` is set: a stop from another terminal."""

    def stop():
        assert event.wait(5)
        control.stop.set()

    stopper = threading.Thread(target=stop)
    stopper.start()
    return stopper


def test_stop_drops_an_in_flight_model_reply(scripted):
    # The reply streams; one chunk came, then nothing until the stop
    control = Control()
    session, model = scripted([{"content": "a late reply", "stall_after": 1}])
    begun = threading.Event()
    control.draft = lambda step, draft: begun.set()
    stopper = stop_when(begun, control)
    started = time.monotonic()
    try:
        assert session.run(session.open_turn("q", control=control)) == "interrupted"
        assert time.monotonic() - started < 1
    finally:
        stopper.join(5)
    before = session.log.records()
    assert not any(entries.has(r.entry, "assistant_reply") for r in before)
    # The stream was closed, so the server stops sending
    assert model.streams[0].closed.is_set()
    time.sleep(0.2)
    assert session.log.records() == before
    assert_history_valid(session.entries)


def test_a_call_with_no_reply_in_time_is_given_up_and_retried(scripted):
    # DeepSeek can hold a call with no reply for minutes; the client's timeout
    # counts per read, so the clock lives in the streamed call itself
    session, model = scripted([{"content": "never", "silent": 5}, {"content": "2"}])
    session.model.timeout = 0.2
    started = time.monotonic()
    turn = session.open_turn("1+1?", control=Control())
    assert session.run(turn) == "answered"
    assert time.monotonic() - started < 3
    retries = [r for r in session.log.records() if entries.has(r.entry, "retry")]
    assert [r.entry.get("error") for r in retries] == [
        "no reply from the model in 0.2 s"
    ]
    assert saved_turn(session)["answer"] == "2"
    assert model.streams[0].closed.is_set()
    assert_history_valid(session.entries)


def test_the_clock_holds_without_a_server_too(scripted):
    # The clock is the call's own, not the server's control
    session, _ = scripted([{"content": "never", "silent": 5}, {"content": "2"}])
    session.model.timeout = 0.2
    started = time.monotonic()
    assert session.run_turn("1+1?") == "answered"
    assert time.monotonic() - started < 3
    assert saved_turn(session)["answer"] == "2"


def test_a_model_gone_silent_mid_reply_stops_without_replaying_output(scripted):
    session, model = scripted([
        {"content": "half a reply", "stall_after": 1}, {"content": "whole"},
    ])
    session.model.timeout = 0.2
    assert session.run_turn("q") == "model_error"
    assert len(model.calls) == 1 and model.streams[0].closed.is_set()
    records = session.log.records()
    assert not any(entries.has(r.entry, "retry") for r in records)
    assert "the model went silent for 0.2 s" in str(records[-1].entry)
    assert not any(entries.has(r.entry, "assistant_reply") for r in records)
    assert not any("half" in str(m) for m in session.entries)


def test_keep_alives_dont_count_as_tokens(scripted):
    # DeepSeek keeps a waiting request open with keep-alives
    session, _ = scripted([{"content": "never", "keepalive": 1}, {"content": "2"}])
    session.model.timeout = 0.3
    assert session.run_turn("q") == "answered"
    retries = [r for r in session.log.records() if entries.has(r.entry, "retry")]
    assert [r.entry.get("error") for r in retries] == [
        "no reply from the model in 0.3 s"
    ]


def test_a_slow_steady_reply_longer_than_the_timeout_is_whole(scripted):
    # A long reply (a file write) streams for longer than the clock, never
    # silent for long
    session, _ = scripted([{"content": "a long answer", "drip": 0.15}])
    session.model.timeout = 0.3
    started = time.monotonic()
    assert session.run_turn("q") == "answered"
    assert time.monotonic() - started > 0.3
    assert saved_turn(session)["answer"] == "a long answer"
    assert not any(entries.has(r.entry, "retry") for r in session.log.records())


@pytest.mark.parametrize("partial", ["", "cut"])
def test_a_stream_without_a_finish_reason_retries_only_before_output(scripted, partial):
    session, model = scripted([{"content": partial, "no_finish": True}, {"content": "ok"}])
    assert session.run_turn("q") == ("model_error" if partial else "answered")
    records = session.log.records()
    retries = [r for r in records if entries.has(r.entry, "retry")]
    if partial:
        assert not retries and len(model.calls) == 1
        assert "the stream ended before the reply did" in str(records[-1].entry)
        assert not any(entries.has(r.entry, "assistant_reply") for r in records)
    else:
        assert [r.entry.get("error") for r in retries] == ["the stream ended before the reply did"]
        assert len(model.calls) == 2 and saved_turn(session)["answer"] == "ok"


def test_stop_before_the_second_call_closes_it_as_not_started(scripted, tmp_path):
    control = Control()

    class StopAfterFirst(Hook):
        def after_tool(self, call):
            control.stop.set()

    session, _ = scripted([
        bash("echo yes > first", "echo no > second")
    ], hooks=[StopAfterFirst()])
    assert session.run(session.open_turn("q", control=control)) == "interrupted"
    results = [r for r in session.log.records() if entries.has(r.entry, "tool_result")]
    assert results[0].entry.get("ran")
    assert results[1].entry.get("closed") == "not_started" and not results[1].entry.get(
        "ran"
    )
    assert (tmp_path / "workspace/first").exists()
    assert not (tmp_path / "workspace/second").exists()
    assert_history_valid(session.entries)


def test_steer_is_durable_after_the_tool_before_the_next_model_call(scripted):
    pending = []

    class SteerAfterTool(Hook):
        def after_tool(self, call):
            pending.append({"text": "also this", "inbox": "s", "source": "web"})

    session, model = scripted([
        bash("true"), {"content": "both done"}
    ], hooks=[SteerAfterTool()])
    control = control_for(session, pending)
    assert session.run(session.open_turn("q", control=control)) == "answered"
    records = session.log.records()
    steer = next(r for r in records if r.entry.get("steer"))
    tool = next(r for r in records if entries.has(r.entry, "tool_result"))
    assert steer.seq > tool.seq
    assert steer.entry.get("source") == "web" and not pending
    assert unsent(model.calls[1][-1]) == {
        "role": "user", "content": f"{replay_log.MID_TURN}\nalso this",
    }
    assert steer.entry.get("text") == "also this" and steer.entry.get("mid_turn")
    assert saved_turn(session)["steers"] == ["also this"]
    assert len(timeline.turns(records)) == 1
    assert_history_valid(session.entries)


def test_steer_during_the_answer_buys_another_model_call(scripted):
    pending = []
    session, model = scripted([{"content": "old"}, {"content": "new"}])
    original = session.model.call

    def call(*args, **kwargs):
        reply = original(*args, **kwargs)
        if len(model.calls) == 1:
            pending.append({"text": "more", "inbox": "s"})
        return reply

    session.model.call = call
    assert session.run(session.open_turn(
        "q", control=control_for(session, pending)
    )) == "answered"
    assert saved_turn(session)["answer"] == "new"
    assert unsent(model.calls[1][-1]["content"]) == f"{replay_log.MID_TURN}\nmore"
    assert not pending
    assert_history_valid(session.entries)


def test_a_jobs_notice_taken_in_mid_turn_is_not_marked_as_the_users(monkeypatch):
    monkeypatch.setitem(attribution.NOTICES, "job", "a background job")
    notice = {"text": "Job 1 ended.", "inbox": "j", "source": "job"}
    fields = attribution.steer_fields(notice)
    assert "mid_turn" not in fields
    record = {"type": "user", "time": "2026-11-07T22:00:00-05:00", **fields}
    [saved] = entry_records([record])
    assert unsent(entries.project(replay_log.model_entry(saved))) == (
        '<notice from="job">\nJob 1 ended.\n</notice>'
    )


def test_stop_keeps_waiting_steers_without_running_them(scripted):
    session, model = scripted([])
    pending = [{"text": "later", "inbox": "s", "source": "phone"}]
    control = control_for(session, pending)
    control.stop.set()
    assert session.run(session.open_turn("q", control=control)) == "interrupted"
    records = session.log.records()
    assert records[-3].entry.get("kind") == "interrupted"
    assert records[-2].entry.get("steer") and records[-2].entry.get("text") == "later"
    assert entries.has(records[-1].entry, "turn_end")
    assert not model.calls and not pending
    assert not timeline.unfinished_turn(records)
    assert saved_turn(session)["steers"] == ["later"]
    assert_history_valid(session.entries)


def test_resume_keeps_steers_inside_the_original_turn(scripted):
    first, _ = scripted([])
    first.open_turn("original", inbox="m")
    first.write("user", text="steered", steer=True, inbox="s")
    records = first.log.records()
    assert timeline.unfinished_turn(records)[0].entry.get("text") == "original"
    second, model = scripted([{"content": "done"}], log=first.log)
    turn = second.resume(inbox="m", control=Control())
    assert turn.question == "original"
    assert second.run(turn) == "answered"
    assert any(m.get("content") == "steered" for m in unsent(model.calls[0]))
    assert len(timeline.turns(second.log.records())) == 1
    assert_history_valid(second.entries)


def test_a_logged_steer_after_an_answer_still_needs_a_model_call():
    records = [
        {"type": "user", "text": "q"},
        {"type": "assistant", "message": {"content": "old"},
         "finish_reason": "stop"},
        {"type": "user", "text": "more", "steer": True},
        {"type": "note", "kind": "restarted"},
    ]
    assert timeline.final_answer(entry_records(records)) is None


def test_without_control_keeps_the_record_sequence(scripted):
    # Every call streams through a reader thread (core/llm.py, complete),
    # with or without a control
    session, _ = scripted([bash("echo hello"), {"content": "hello"}])
    assert session.run_turn("q") == "answered"
    records = session.log.records()
    assert [r.entry.type for r in records] == [
        "sessions/header",
        "chat/user_message",
        "chat/assistant_reply",
        "tools/result",
        "sessions/step",
        "chat/assistant_reply",
        "sessions/step",
        "sessions/turn_end",
    ]
    assert not any("steer" in (r.entry.fields or {}) for r in records)
    assert records[-1].entry.get("answer") == "hello"
    assert replay_log.replay(records) == session.entries


def test_stop_cuts_a_pipe_held_outside_the_group(tmp_path):
    stop = threading.Event()
    workspace = tmp_path / "workspace"

    def escaped():
        """The background sleep's pid is written when bash forks it; it is out
        of the group only once setsid has run, its own session's leader."""
        try:
            pid = int((workspace / "escaped.pid").read_text())
            return os.getsid(pid) == pid
        except (OSError, ValueError):
            return False

    def stop_when_started():
        wait_for(escaped)
        stop.set()

    stopper = threading.Thread(target=stop_when_started)
    stopper.start()
    started = time.monotonic()
    try:
        with pytest.raises(Stopped) as error:
            run_bash(
                "setsid sleep 30 & echo $! > escaped.pid; sleep 30",
                sandbox=Unsandboxed(workspace), stop=stop,
            )
        assert time.monotonic() - started < 3.5
        assert error.value.output_detail == bash_tool.CUT_OUTPUT
    finally:
        stop.set()
        stopper.join(5)
        pid_file = workspace / "escaped.pid"
        if pid_file.exists():
            try:
                os.kill(int(pid_file.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass


@pytest.mark.parametrize("answer", [None, True, False])
def test_asks_distinguish_nobody_yes_and_no(scripted, tmp_path, answer):
    asked = []

    def ask(call, why):
        asked.append((call.args["command"], why))
        return answer

    session, _ = scripted(
        [bash("echo yes > asked"), {"content": "done"}],
        ask=ask, ask_when=ASK_ALL, keep_sandbox=True,
    )
    assert session.run_turn("q") == "answered"
    assert (tmp_path / "workspace/asked").exists() is (answer is True)
    assert asked and asked[0][1]
    result = tool_results(session)[0]
    if answer is None:
        assert result.startswith(REFUSED.split("{reason}")[0])
        assert "nobody is here to answer" in result
        # default's approver: the user, here nobody
        hook = next(p for p in session.hooks.hooks
                    if isinstance(p, AskApproval))
        assert isinstance(hook.user, UserApproval)
    elif answer is False:
        assert result == DECLINED
    assert_history_valid(session.entries)
