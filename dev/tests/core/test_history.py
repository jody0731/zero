"""The log's projections and the write order that makes them replayable."""

import json
import re

import pytest
from helpers import ASK_ALL, assert_history_valid, entry_records
from helpers import saved_turn, unsent

from core import entries, loop, attribution, replay as replay_log, timeline
from components.model.apis import chat_completions
from core.hooks import Hook


class Remarks(Hook):
    def before_tool(self, call):
        call.notes["test_note"] = "test rule"
        call.remarks.append("A remark for the model.")


class FailStep(Hook):
    def step_end(self, step):
        raise ValueError("step hook broke")

    def turn_end(self, turn):
        raise ValueError("turn hook broke")


def test_session_file_is_lazy_unique_and_creates_its_parents(scripted):
    first, _ = scripted([{"content": "one"}])
    second, _ = scripted([{"content": "two"}])
    assert re.fullmatch(r"\d{8}-\d{6}-scripted-[0-9a-f]{4}\.jsonl", first.log.path.name)
    assert not first.log.path.parent.exists()
    first.run_turn("first")
    second.run_turn("second")
    assert first.log.path != second.log.path
    assert first.log.path.exists() and second.log.path.exists()
    assert saved_turn(first)["answer"] == "one"
    assert saved_turn(second)["answer"] == "two"


def test_each_record_has_fields_and_projects_the_exact_model_message(scripted):
    session, model = scripted([
        {"tools": [("run_command", {"command": "echo hello"})], "cached_tokens": 30},
        {"content": "hello"},
    ], hooks=[Remarks()])
    session.run_turn("say hello")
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
    assert [r.seq for r in records] == list(range(1, 9))
    assert all(r.time for r in records)
    header, user, assistant, tool, step, _, _, end = records
    assert header.log_format == timeline.LOG_FORMAT
    assert (
        header.entry.get("model") == "scripted"
        and header.entry.get("mode") == "workspace"
    )
    assert entries.thaw(header.entry.get("settings")) == session.settings
    assert header.entry.get("hooks") == tuple(repr(p) for p in session.hooks.hooks)
    assert replay_log.system_entry(header) == session.entries[0]
    assert unsent(entries.project(replay_log.model_entry(user))) == "say hello"
    assert chat_completions.messages([
        replay_log.system_entry(header),
        replay_log.model_entry(user),
        replay_log.model_entry(assistant),
        replay_log.model_entry(tool),
    ])[2] == model.calls[1][2]
    assert (
        assistant.entry.get("step") == 1
        and assistant.entry.get("finish_reason") == "tool_calls"
    )
    assert assistant.entry.get("prompt_tokens") == 100
    assert assistant.entry.get("cached_tokens") == 30
    assert assistant.entry.get("completion_tokens") == 10
    assert (
        assistant.entry.get("retries") == 0
        and assistant.entry.get("model_seconds") >= 0
    )
    assert tool.entry.get("step") == 1 and tool.entry.get("call") == "call_1_0"
    assert tool.entry.get("tool") == "run_command" and json.loads(
        tool.entry.get("arguments")
    ) == {"command": "echo hello"}
    assert (
        tool.entry.get("ran")
        and not tool.entry.get("denied")
        and not tool.entry.get("bad_call")
    )
    assert tool.entry.get("notes")["test_note"] == "test rule"
    assert tool.entry.get("result").endswith("\n\nA remark for the model.")
    assert model.calls[1][3]["content"] == entries.project(replay_log.model_entry(tool))
    assert step.entry.get("step") == 1 and step.entry.get("seconds") >= 0
    assert replay_log.model_entry(step) is replay_log.model_entry(end) is None
    assert end.entry.get("outcome") == "answered" and end.entry.get("answer") == "hello"
    assert end.entry.get("seconds") >= end.entry.get("agent_seconds") >= 0
    assert end.entry.get("wait_seconds") == 0
    turn = timeline.turns(records)[0]
    assert turn["question"] == "say hello" and turn["answer"] == "hello"
    assert turn["steps"][0]["tool_calls"][0]["test_note"] == "test rule"
    assert "notes" not in turn["steps"][0]["tool_calls"][0]


@pytest.mark.parametrize("kind, reply, text", [
    ("empty", {"content": " "}, loop.prompts.PROMPTS.notice("empty")),
    ("cut_off", {"content": "half", "finish_reason": "length"}, loop.prompts.PROMPTS.notice("cut_off")),
])
def test_notes_preserve_system_origin_and_empty_replies_stay_out(
    scripted, kind, reply, text
):
    session, model = scripted([reply, {"content": "done"}])
    session.run_turn("q")
    records = session.log.records()
    note = next(r for r in records if entries.has(r.entry, "note"))
    assert note.entry.get("kind") == kind and note.entry.get("text") == text
    assert replay_log.model_entry(note).origin == "system"
    assert model.calls[1][-1] == {"role": "user", "content": text}
    if kind == "empty":
        assert records[2].entry.get("empty")
        assert replay_log.model_entry(records[2]) is None
        assert saved_turn(session)["steps"][0]["empty"]


def test_interruption_closes_calls_but_omits_not_started_from_turns(scripted):
    def interrupt(call, why):
        raise KeyboardInterrupt

    session, _ = scripted([
        {"tools": [("run_command", {"command": "true"}), ("run_command", {"command": "false"})]}
    ], mode="workspace", ask=interrupt, ask_when=ASK_ALL)
    assert session.run_turn("q") == "interrupted"
    records = session.log.records()
    closed = [r for r in records if entries.has(r.entry, "tool_result")]
    assert len(closed) == 2
    assert all(
        r.entry.get("closed") == "not_started" and not r.entry.get("ran")
        for r in closed
    )
    assert records[-2].entry.get("kind") == "interrupted"
    assert saved_turn(session)["steps"][0]["tool_calls"] == []
    assert saved_turn(session)["outcome"] == "interrupted"
    assert_history_valid(session.entries)


def test_step_and_turn_hook_errors_are_kept(scripted):
    session, _ = scripted([
        {"tools": [("run_command", "{broken")]}, {"content": "never"}
    ], hooks=[FailStep()])
    assert session.run_turn("q") == "hook_error"
    records = session.log.records()
    tool = next(r for r in records if entries.has(r.entry, "tool_result"))
    assert tool.entry.get("bad_call") and not tool.entry.get("ran")
    step = next(r for r in records if entries.has(r.entry, "step"))
    assert "step hook broke" in step.entry.get("hook_errors")[0]["error"]
    error = saved_turn(session)["steps"][0]["hook_errors"][0]["error"]
    assert "step hook broke" in error
    error = saved_turn(session)["hook_errors"][0]["error"]
    assert "turn hook broke" in error


def test_step_and_terminal_hook_errors_survive_projection():
    errors = [{"where": "step_end", "error": "broke"}]
    records = [
        {"type": "user", "text": "q"},
        {"type": "assistant", "step": 1, "message": {"content": "a"},
         "finish_reason": "stop", "prompt_tokens": 1, "cached_tokens": 0,
         "completion_tokens": 1, "retries": 0, "model_seconds": 0.1},
        {"type": "step", "step": 1, "seconds": 0.1, "hook_errors": errors},
        {"type": "turn_end", "outcome": "hook_error", "seconds": 0.1,
         "agent_seconds": 0.1, "wait_seconds": 0, "hook_errors": errors},
    ]
    turn = timeline.turns(entry_records(records))[0]
    assert turn["steps"][0]["hook_errors"] == turn["hook_errors"] == errors


def test_assistant_is_flushed_before_any_tool_runs(scripted, monkeypatch):
    session, _ = scripted([
        {"tools": [("run_command", {"command": "true"})]}, {"content": "done"}
    ])
    original = loop.tools.run

    def run(*args, **kwargs):
        assert entries.has(session.log.records()[-1].entry, "assistant_reply")
        return original(*args, **kwargs)

    monkeypatch.setattr(loop.tools, "run", run)
    session.run_turn("q")


def test_a_fresh_session_never_uses_a_file_created_before_its_first_turn(scripted):
    from sessions.log import Log

    session, _ = scripted([{"content": "done"}])
    taken = session.log.path
    taken.parent.mkdir(parents=True)
    other = Log(taken)
    other.append("user", text="another session")
    original = taken.read_bytes()
    assert session.run_turn("q") == "answered"
    assert session.log.path != taken
    assert taken.read_bytes() == original
    assert saved_turn(session)["question"] == "q"


def test_two_fresh_sessions_that_race_for_a_name_still_get_separate_files(scripted):
    first, _ = scripted([{"content": "first"}])
    second, _ = scripted([{"content": "second"}])
    # Simulate another process choosing the same name before either file exists
    second.log.path = first.log.path
    first.run_turn("one")
    second.run_turn("two")
    assert first.log.path != second.log.path
    assert saved_turn(first)["question"] == "one"
    assert saved_turn(second)["question"] == "two"


def test_new_input_types_must_declare_their_attribution_at_the_writer(tmp_path):
    from sessions.log import Log

    log = Log(tmp_path / "room.jsonl")
    with pytest.raises(ValueError, match="declare attribution"):
        log.append("new_input", source="new-client", text="hello")
    with pytest.raises(ValueError, match="assigned by the session log"):
        log.append("user", source="web", text="hello", action="approve")
    with pytest.raises(ValueError, match="addressing ask"):
        log.append("answer", source="web", text="hello")
    assert not log.records()
    row = log.append("user", source="new-client", text="hello")
    assert row.entry.get("interaction") == {
        "sender": "new-client", "action": "send", "target": {"session": "room"}}
    assert not attribution.is_user_source(row.entry.get("interaction")["sender"])
