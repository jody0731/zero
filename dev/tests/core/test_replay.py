"""Recover tool results from terminal records without changing the log."""

from dataclasses import replace
from pathlib import Path

import pytest

import settings
from components.context import compaction
from components.model.apis import chat_completions, google_interactions, responses
from core import entries, replay
from core.llm import InvalidHistory
from sessions.log import Log


def pending_tool(log):
    log.append("session", model="scripted", mode="workspace", system_prompt="Help the user.")
    log.append("user", text="Do some work.", inbox="first")
    return log.append("assistant", step=1, entries=(
        entries.Entry("tools/call", id="call-1", fields={"name": "wait", "arguments": '{"wait_seconds":60}'}),
    ))


@pytest.mark.parametrize("logged", [False, True], ids=["projected", "logged"])
def test_only_calls_in_the_active_context_need_reconciliation(tmp_path, logged):
    path = tmp_path / "session.jsonl"
    log = Log(path)
    assistant = pending_tool(log)
    with pytest.raises(InvalidHistory, match="missing tool results: call-1"):
        responses.items(replay.replay(log.records()))
    log.append("turn_end", inbox="first", outcome="crashed", unresolved_calls=[
        {"call": "call-1", "closed": "unknown"},
    ])
    before = path.read_bytes()
    context, pending = replay.conversation(Log(path).records())
    output, = pending
    assert output.get("closed") == "unknown" and output.get("result") == replay.UNKNOWN
    _, items = responses.items(context)
    assert [item["output"] for item in items if item["type"] == "function_call_output"] == [replay.UNKNOWN]
    assert [item["content"] for item in chat_completions.messages(context)
            if item["role"] == "tool"] == [replay.UNKNOWN]
    _, steps = google_interactions.input_steps(context)
    result, = [step for step in steps if step["type"] == "function_result"]
    assert result["call_id"] == "call-1" and result["result"] == replay.UNKNOWN
    assert path.read_bytes() == before

    user = log.append("user", text="Start again.", inbox="second")
    if logged:
        saved = log.append("tool", entry=replace(output, created_at=None))
        before = path.read_bytes()
        context, pending = replay.conversation(Log(path).records())
        assert not pending
        assert [entry.id for entry in context if entries.has(entry, "tool_result")] == [output.id]
        assert path.read_bytes() == before
        log.append(entries.make(
            "compaction_handoff", id="clear-result", origin="system",
            fields={"kept_from": assistant.seq, "cleared": {str(saved.seq): "[Cleared output.]"}},
        ))
        context, pending = replay.conversation(Log(path).records())
        assert not pending
        result, = [entry for entry in context if entries.has(entry, "tool_result")]
        assert result.id == saved.entry.id and result.get("result") == "[Cleared output.]"
    log.append(entries.make(
        "compaction_handoff", id="new-context", origin="system", fields={"kept_from": user.seq},
    ))
    assert all(record.seq > assistant.seq for record in replay.in_context(log.branch()))
    context, pending = replay.conversation(Log(path).records())
    assert not pending
    _, items = responses.items(context)
    assert all(item["type"] == "message" for item in items)
    assert any("Start again." in item["content"] for item in items if item["role"] == "user")


def test_rewinding_the_follow_up_keeps_its_reconciliation_written_once(scripted, monkeypatch):
    session, model = scripted([
        {"tools": [("wait", {"wait_seconds": 0})]},
        {"content": "First follow-up."},
        {"content": "Second follow-up."},
    ])

    append = session.log.append

    def fail_tool_write(kind, /, **fields):
        if kind == "tool":
            raise RuntimeError("could not save tool result")
        return append(kind, **fields)

    with monkeypatch.context() as patch:
        patch.setattr(session.log, "append", fail_tool_write)
        with pytest.raises(RuntimeError, match="could not save tool result"):
            session.run_turn("Wait.")
    follow_up = session.open_turn("Follow up.")
    assert session.run(follow_up) == "answered"
    records = session.log.records()
    result, = [record for record in records if entries.has(record.entry, "tool_result")]
    opening, = [record for record in records if entries.text(record.entry) == "Follow up."]
    session.rewind(opening.seq)
    assert result not in session.log.branch()
    assert session.run_turn("Follow up again.") == "answered"
    records = session.log.records()
    assert [record for record in records if entries.has(record.entry, "tool_result")] == [result]
    replayed, pending = replay.conversation(records)
    output, = [entry for entry in replayed if entries.has(entry, "tool_result")]
    assert output.id == result.entry.id and output.get("result") == replay.UNKNOWN
    assert not pending
    assert model.done


def test_rewind_replay_and_compaction_use_the_literal_saved_result(scripted, tmp_path):
    session, model = scripted([{"content": "Continued."}, {"content": "Handoff."}])
    log = session.log
    sample = "example-private-value"
    answer = f"{'sample detail ' * 25}{sample}"

    session.write("session", **session.session_record())
    log.append("user", text="Ask for the sample.", inbox="first")
    log.append("assistant", step=1, entries=(
        entries.Entry("tools/call", id="call-1", fields={
            "name": "ask", "arguments": '{"question":"What is the sample?"}',
        }),
    ))
    log.append("ask", ask="question-1", kind="question", step=1, call="call-1")
    log.append("answer", ask="question-1", kind="question", text=answer, source="cli")
    log.append("turn_end", inbox="first", outcome="crashed", unresolved_calls=[
        {"call": "call-1", "closed": None},
    ])
    follow_up = log.append("user", text="Continue.", inbox="second")
    session.restore_entries(log.branch())
    session.reconcile_results()
    saved, = [record for record in log.records() if entries.has(record.entry, "tool_result")]
    assert saved.entry.get("result") == answer

    session.rewind(follow_up.seq)
    assert saved not in log.branch()
    context, pending = replay.conversation(log.records())
    assert not pending
    assert [output for output in context if entries.has(output, "tool_result")] == [saved.entry]
    assert session.run_turn("Continue from the rewind.") == "answered"

    handoff = compaction.compact(
        session, "user", 100_000, tmp_path / "results", tokens=len,
        limits=settings.LiveSettings(),
    )
    line, = handoff.entry.get("saved")
    assert Path(compaction.path_in(line)).read_text() == answer
    assert [record for record in log.records() if entries.has(record.entry, "tool_result")] == [saved]
    for call in model.calls:
        assert [message["content"] for message in call if message["role"] == "tool"] == [answer]
    assert model.done


@pytest.mark.parametrize("unresolved", [
    [],
    [{"call": "", "closed": "unknown"}],
    [{"call": "call-1", "closed": "not_started"}],
    [{"call": "call-1", "closed": "unknown", "result": "unverified output"}],
    [{"call": "call-1", "closed": "unknown"}] * 2,
])
def test_turn_end_rejects_malformed_unresolved_calls(tmp_path, unresolved):
    path = tmp_path / "session.jsonl"
    log = Log(path)
    pending_tool(log)
    before = path.read_bytes()
    with pytest.raises(ValueError, match="malformed turn_end unresolved calls"):
        log.append("turn_end", inbox="first", outcome="crashed", unresolved_calls=unresolved)
    assert path.read_bytes() == before
