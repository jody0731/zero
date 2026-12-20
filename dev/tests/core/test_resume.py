"""Rebuilding and resuming the harness without a model or a server."""

import json
from datetime import datetime, timedelta, timezone

import pytest
from helpers import wire_history
from helpers import ASK_ALL, assert_history_valid, saved_turn, unsent

from core import entries, loop, replay as replay_log, timeline
from core.hooks import Hook
from core.llm import CutShort
from components.model.apis import chat_completions
from components.prompt.prompts import PROMPTS
from components.prompt.instructions import Instructions
from sessions.log import Log
from helpers import bash


class CutOff(BaseException):
    """A process disappearing, with no more writes possible."""


class FailingLog(Log):
    def __init__(self, path, after):
        super().__init__(path)
        self.after = after

    def append(self, type, **fields):
        if len(self.records()) >= self.after:
            raise CutOff
        return super().append(type, **fields)


def unique_ids(model):
    """Separate scripted clients need separate call ids, just like the API."""
    create = model.create

    def reply(*args, **kwargs):
        stream = create(*args, **kwargs)
        chunks = stream.chunks

        def renamed():
            for chunk in chunks():
                for choice in chunk.choices:
                    for call in choice.delta.tool_calls or []:
                        if call.id:
                            call.id = f"resumed_{call.id}"
                yield chunk

        stream.chunks = renamed
        return stream

    model.create = reply


@pytest.mark.parametrize("changed", [False, True])
def test_rebuild_uses_logged_prompt_and_exact_history_after_zero_md_changes(
    scripted, tmp_path, changed
):
    zero_md = tmp_path / "ZERO.md"
    original = "Name: Ada. Original notes."
    revised = "Name: Grace. Changed notes."
    zero_md.write_text(f"# The user\n\n{original}\n", encoding="utf-8")
    first, _ = scripted([{"content": "first answer"}],
                        instructions=Instructions(user=zero_md))
    first.run_turn("first question")
    expected = first.entries
    history = unsent(wire_history(first))
    old_scratch = first.tool_context["sandbox"].private_tmp()
    notes = revised if changed else original + "\n<!-- private comment -->"
    zero_md.write_text(f"# The user\n\n{notes}\n", encoding="utf-8")
    second, model = scripted(
        [{"content": "second answer"}], instructions=Instructions(user=zero_md),
        log=first.log
    )
    assert second.entries == expected
    assert second.settings == json.loads(json.dumps(first.settings))
    assert "Grace" not in entries.project(second.entries[0])
    assert second.run_turn("follow up") == "answered"
    scratch = second.tool_context["sandbox"].private_tmp()
    history.append({"role": "user", "content": "follow up"})
    if changed:
        history[0]["content"] = history[0]["content"].replace(
            original, revised
        ).replace(old_scratch, scratch)
        assert revised in entries.project(second.entries[0])
    else:
        # A comment leaves the opening intact. Only the scratch folder changed.
        told = PROMPTS.notice("environment_delta", lines="- $TMPDIR: " + scratch)
        history.append({"role": "user", "content": told})
        assert original in entries.project(second.entries[0])
    assert unsent(model.calls[0]) == history
    assert len(timeline.turns(second.log.records())) == 2
    assert sum(r.entry.get("why") == "code" for r in second.log.records()) == int(changed)


@pytest.mark.parametrize("header", [None, {"format": 1}, {"format": 2}])
def test_rebuild_rejects_old_logs(scripted, tmp_path, header):
    log = Log(tmp_path / "old.jsonl")
    if header is None:
        log.append("user", text="old")
    else:
        log.append("note", **header)
    with pytest.raises(loop.OldLog):
        scripted([], log=log)


def test_resume_closes_unknown_calls_keeps_steps_and_is_one_turn(scripted, tmp_path):
    log = FailingLog(tmp_path / "session.jsonl", after=3)
    first, _ = scripted([bash("echo first", "echo second")], log=log)
    with pytest.raises(CutOff):
        first.run_turn("keep going")
    assert [r.entry.type for r in log.records()] == [
        "sessions/header",
        "chat/user_message",
        "chat/assistant_reply",
    ]
    second, model = scripted([{"content": "done"}], log=Log(log.path))
    turn = second.resume()
    records = second.log.records()
    closed = [r for r in records if entries.has(r.entry, "tool_result")]
    assert len(closed) == 2
    assert all(
        r.entry.get("closed") == "unknown"
        and r.entry.get("result") == replay_log.UNKNOWN
        for r in closed
    )
    assert all(not r.entry.get("ran") for r in closed)
    assert records[-1].entry.get("kind") == "restarted"
    assert "The session has just restarted" in records[-1].entry.get("text")
    assert second.run(turn) == "answered"
    # Then the restart's new scratch folder
    assert model.calls[0][:-1] == chat_completions.messages(replay_log.replay(records))
    scratch = second.tool_context["sandbox"].private_tmp()
    assert model.calls[0][-1]["content"] == PROMPTS.notice("environment_delta", lines=f"- $TMPDIR: {scratch}")
    assert [s["step"] for s in saved_turn(second)["steps"]] == [1, 2]
    assert len(timeline.turns(second.log.records())) == 1
    assert_history_valid(second.entries)


@pytest.mark.parametrize("seconds, ago", [
    (45, "45 seconds"), (125, "2 minutes"), (14 * 3600 + 5, "14 hours"),
    (3 * 86400, "3 days"),
])
def test_restart_note_counts_from_the_last_record_before_repair(seconds, ago):
    now = datetime(2026, 10, 27, tzinfo=timezone.utc)
    created_at = (now - timedelta(seconds=seconds)).isoformat()
    records = [timeline.LogRecord(1, entries.make("step", created_at=created_at))]
    assert timeline.restart_note(records, now) == (
        f"<notice from=\"environment\">\nThis turn was cut off {ago} ago when the session stopped. The session has "
        "just restarted. Nothing has come from the user since.\n</notice>"
    )


def test_resume_resets_repeat_guard(scripted, tmp_path):
    log = FailingLog(tmp_path / "session.jsonl", after=5)
    first, _ = scripted(
        [bash("echo first"), bash("echo unfinished")], log=log, keep_sandbox=True,
    )
    with pytest.raises(CutOff):
        first.run(first.open_turn("the goal", source="cli"))
    # Reuse the harness, as well as testing a fresh harness elsewhere
    first.log = Log(log.path)
    model = first.model.client
    model.script = [bash("echo first"), {"content": "done"}]
    assert first.run(first.resume()) == "answered"
    calls = saved_turn(first)["steps"][-2]["tool_calls"]
    assert calls[0]["result"].startswith("Exit code: 0")
    assert not calls[0]["denied"]


def test_answer_logged_before_crash_finishes_without_model_call(scripted, tmp_path):
    log = FailingLog(tmp_path / "session.jsonl", after=3)
    first, _ = scripted([{"content": "the final answer"}], log=log)
    with pytest.raises(CutOff):
        first.run_turn("q")
    second, model = scripted([{"content": "next answer"}], log=Log(log.path))
    assert second.run(second.resume()) == "answered"
    assert model.calls == []
    assert saved_turn(second)["answer"] == "the final answer"
    assert len(timeline.turns(second.log.records())) == 1
    # The one note: the rebuilt session's new scratch folder (a restart's)
    notes = [
        r.entry.get("kind")
        for r in second.log.records()
        if entries.has(r.entry, "note")
    ]
    assert notes == ["environment"]
    second.run_turn("q2")
    assert not any("This turn was cut off" in (m.get("content") or "")
                   for m in model.calls[0])


def test_a_handoff_after_a_saved_answer_uses_its_fallback(scripted, tmp_path):
    class Handoff(Hook):
        def turn_end(self, turn):
            turn.session.compact("round", fresh=True)

    log = FailingLog(tmp_path / "session.jsonl", after=4)
    first, _ = scripted(
        [{"raise": CutShort("Fixture ended early.")}], fallback=[{"content": "Saved answer."}],
        log=log, model_retries=0,
    )
    with pytest.raises(CutOff):
        first.run_turn("q")
    second, primary = scripted(
        [], fallback=[{"content": "Progress for the next round."}],
        log=Log(log.path), hooks=[Handoff()],
    )
    turn = second.resume()
    assert turn.answer == "Saved answer." and second.model is second.main_model
    assert second.run(turn) == "answered"
    assert primary.calls == [] and len(second.scripted_fallback.calls) == 1
    handoff = replay_log.latest_context_boundary(second.log.records())
    assert replay_log.boundary_summary(handoff.entry) == "Progress for the next round."


def test_ctrl_c_during_resumed_turn_keeps_history_valid(scripted, tmp_path):
    log = FailingLog(tmp_path / "session.jsonl", after=3)
    first, _ = scripted([bash("true")], log=log)
    with pytest.raises(CutOff):
        first.run_turn("q")

    def interrupt(call, why):
        raise KeyboardInterrupt

    second, model = scripted([bash("echo later", "echo last")], log=Log(log.path),
        mode="workspace", ask_when=ASK_ALL, ask=interrupt)
    unique_ids(model)
    assert second.run(second.resume()) == "interrupted"
    assert saved_turn(second)["outcome"] == "interrupted"
    assert len(saved_turn(second)["steps"]) == 2
    assert saved_turn(second)["steps"][1]["tool_calls"] == []
    assert entries.project(second.entries[-1]) == loop.prompts.PROMPTS.notice("interrupted")
    assert_history_valid(second.entries)


def test_resume_requires_an_open_turn(scripted):
    session, _ = scripted([{"content": "done"}])
    session.run_turn("q")
    with pytest.raises(ValueError, match="no open turn"):
        session.resume()


def test_resume_checks_inbox_before_closing_calls_or_writing_notes(scripted, tmp_path):
    log = FailingLog(tmp_path / "session.jsonl", after=3)
    first, _ = scripted([bash("true")], log=log)
    turn = first.open_turn("q", inbox="correct", source="cli")
    with pytest.raises(CutOff):
        first.run(turn)
    second, model = scripted([], log=Log(log.path))
    before = log.path.read_bytes()
    with pytest.raises(ValueError, match="not the log's open turn"):
        second.resume(inbox="wrong")
    assert log.path.read_bytes() == before
    assert model.calls == []
