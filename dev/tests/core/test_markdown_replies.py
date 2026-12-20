"""Plain replies through the model call, the log, and the app protocol."""

import pytest

from core import entries, replay as replay_log
from components.model.apis import chat_completions, responses
from protocol import entries as wire_entries
from server import replies
from sessions.log import Log
from test_resume import CutOff, FailingLog


@pytest.mark.parametrize("api", [chat_completions, responses])
def test_model_replays_markdown_without_a_response_schema(scripted, api):
    note = "**Checking** the file."
    answer = "## Done\n\nThe two files match."
    session, model = scripted([
        {"content": note, "tools": [("job", {})]}, {"content": answer},
        {"content": "They still match."},
    ])
    session.model.api = api
    assert session.run_turn("Compare the files") == "answered"
    assert session.run_turn("Check again") == "answered"
    assert len(model.calls) == 3
    assert all("response_format" not in opts and "text" not in opts
               for opts in model.options)
    assert "public reply is one JSON" not in model.calls[0][0]["content"]
    assert answer in [item.get("content") for item in model.calls[2]]
    recorded = session.log.records()
    assistants = [r for r in recorded if entries.has(r.entry, "assistant_reply")]
    assert [entries.project(r.entry) for r in assistants] == [
        note, answer, "They still match.",
    ]
    assert [wire_entries.assistant_text(replies.record(r)) for r in assistants] == [
        note, answer, "They still match.",
    ]
    assert all("reply" not in (r.entry.fields or {}) for r in recorded)
    assert session.entries == replay_log.replay(recorded)


@pytest.mark.parametrize(("content", "needs_call"), [
    ("**Finished.**", False), (" ", True),
])
def test_resume_after_assistant_keeps_a_completed_answer(
    scripted, tmp_path, content, needs_call,
):
    path = tmp_path / "turn.jsonl"
    original, _ = scripted([{"content": content}], log=FailingLog(path, after=3))
    with pytest.raises(CutOff):
        original.run_turn("test")
    script = [{"content": "Recovered."}] if needs_call else []
    session, model = scripted(script, log=Log(path))
    assert session.run(session.resume()) == "answered"
    assert len(model.calls) == int(needs_call)
    assert session.log.records()[-1].entry.get("answer") == (
        "Recovered." if needs_call else content
    )
