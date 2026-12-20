"""Agent framing, evidence-only turns and durable answer validation."""

import json

import pytest

import assembly
from core import entries, replies, tools
from dev.evalkit.scripted import ScriptedModel
from server import rebuild
from server.session_actions import _extract_turn_reply

@pytest.fixture(autouse=True)
def provider(paths, discovered):
    return discovered


FRAME = "  Audit {{findings}}\n\nRetain the terms verbatim. 🔎  "
SCHEMA = {
    "type": "object",
    "properties": {"decision": {"enum": ["yes", "no"]}},
    "required": ["decision"],
    "additionalProperties": False,
}
VALID = '{"decision":"yes"}'


def make_session(tmp_path, model, log=None, **options):
    return assembly.make_session(
        "openai/prism", folder=tmp_path, log=log, client=model,
        workspace=tmp_path, frame=FRAME, **options,
    )


def test_frame_survives_restore_and_both_kinds_of_compaction(paths, tmp_path):
    model = ScriptedModel([{"content": text} for text in ("Earlier", "First", "Summary", "Second", "Third")])
    session = make_session(tmp_path, model)
    assert session.run_turn("Earlier") == "answered"
    assert session.run_turn("One") == "answered"
    assert session.log.first_record().entry.get("settings")["frame"] == FRAME
    assert not session.compact("user")
    assert any(entries.has(r.entry, "context_boundary") for r in session.log.branch())
    restored = make_session(tmp_path, model, log=session.log)
    assert restored.run_turn("Two") == "answered"
    assert not restored.compact("manual", fresh=True, handoff="Carry")
    assert restored.run_turn("Three") == "answered"
    assert model.done
    for call in (model.calls[0], *model.calls[-2:]):
        assert call[0]["role"] == "system"
        assert call[0]["content"].count(FRAME) == 1


def test_inherited_prefix_rebuilds_for_new_frame_and_tools(paths, tmp_path):
    original = make_session(tmp_path, ScriptedModel([{"content": "One"}]))
    assert original.run_turn("Earlier") == "answered"
    new = ScriptedModel([{"content": "Two"}])
    fork = assembly.make_session(
        "openai/prism", log=original.log, client=new, workspace=tmp_path,
        frame="Different assignment", tools=[],
    )
    assert fork.run_turn("Continue.") == "answered"
    assert FRAME not in new.calls[0][0]["content"]
    assert "Different assignment" in new.calls[0][0]["content"]
    assert not fork.tool_schemas()


def test_evidence_only_cannot_use_existing_or_late_tools(paths, tmp_path):
    model = ScriptedModel([{"content": "yes"}])
    session = make_session(tmp_path, model, tools=[])
    assert not session.tool_schemas()
    ran = []
    entry = tools.found_tool("late_grade", "Example", {}, lambda args, ctx: ran.append(args))
    tools.add_found([entry])
    try:
        assert not session.tool_schemas()
        assert not tools.deferred(session.tool_context)
        for name in ("read_file", "late_grade"):
            assert tools.run_checked(name, {}, session.tool_context).failed
        assert session.run_turn("Read only this evidence.") == "answered"
        assert not ran
    finally:
        tools.remove_found(["late_grade"])


def test_explicit_tool_list_survives_compaction(paths, tmp_path):
    model = ScriptedModel([{"content": "One"}])
    session = make_session(tmp_path, model, tools=["read_file"])
    assert session.run_turn("Read it.") == "answered"
    assert not session.compact("manual", fresh=True, handoff="Carry")
    assert [item["function"]["name"] for item in session.tool_schemas()] == ["read_file"]


@pytest.mark.parametrize("answer", [
    '["yes"]', "not json", "{}", '{"decision":"yes","decision":"no"}', '{"decision":1}',
    'prefix ' + VALID, VALID + ' trailing', 'null', 'NaN', '{"decision":"yes","extra":1}',
])
def test_one_repair_then_settle_with_data(paths, tmp_path, answer):
    model = ScriptedModel([{"content": answer}, {"content": VALID}, {"content": "Plain answer"}])
    session = make_session(tmp_path, model, tools=[])
    turn = session.open_turn("Decide.", carried={"reply_schema": SCHEMA})
    assert session.run(turn) == "answered"
    assert len(model.calls) == 2
    assert replies.describe(SCHEMA) in str(model.calls[0])
    assert "One correction" in str(model.calls[1])
    end = session.log.branch()[-1].entry
    assert _extract_turn_reply(end) == {"answer": VALID, "data": json.loads(VALID)}
    assert session.run_turn("Explain.") == "answered"
    assert session.log.branch()[-1].entry.get("answer") == "Plain answer"


@pytest.mark.parametrize("cut_after", ["first", "repair", "second", "valid"])
def test_repair_limit_and_data_survive_an_interruption(paths, tmp_path, monkeypatch, cut_after):
    model = ScriptedModel([{"content": "bad"}, {"content": VALID if cut_after == "valid" else "bad"}])
    session = make_session(tmp_path, model, tools=[])
    turn = session.open_turn("Decide.", carried={"reply_schema": SCHEMA})
    append = session.log.append

    class Cut(BaseException):
        pass

    def crash(kind, /, **fields):
        if kind == "turn_end":
            raise Cut
        record = append(kind, **fields)
        if kind == "assistant" and (
            (cut_after == "first" and len(model.calls) == 1)
            or (cut_after in ("second", "valid") and len(model.calls) == 2)
        ):
            raise Cut
        if cut_after == "repair" and fields.get("kind") == "reply_repair":
            raise Cut
        return record

    with monkeypatch.context() as patch:
        patch.setattr(session.log, "append", crash)
        with pytest.raises(Cut):
            session.run(turn)
    pending = session.log.unfinished_turn()
    assert replies.schema_of(pending) == SCHEMA
    restored = make_session(tmp_path, model, log=session.log, tools=[])
    expected = "answered" if cut_after == "valid" else "failed"
    assert restored.run(restored.resume()) == expected
    assert len(model.calls) == 2
    records = restored.log.branch()
    assert sum(r.entry.get("kind") == "reply_repair" for r in records) == 1
    if expected == "failed":
        assert records[-1].entry.get("error") == "reply_invalid"
        assert "answer" not in records[-1].entry.fields
    else:
        assert _extract_turn_reply(records[-1].entry)["data"] == json.loads(VALID)
        assert rebuild.turn_end_fields(pending, "answered")["reply"]["data"] == json.loads(VALID)


@pytest.mark.parametrize("schema", [[], False, {"type": "nope"}, {"$ref": "https://example.invalid/a"}])
def test_invalid_schema_refused_offline(schema):
    with pytest.raises(ValueError, match="reply_schema"):
        replies.validate_schema(schema)


def test_evidence_only_opening_and_invalid_calls_describe_the_same_empty_surface(paths, tmp_path):
    from helpers import tool_results
    from components.prompt.instructions import user_instructions

    model = ScriptedModel([
        {"tools": [("tool:list_dir", {}), ("query_tools", {"query": "select *"})]},
        {"content": "From the evidence."},
    ])
    session = make_session(tmp_path, model, tools=[], instructions=user_instructions())
    assert session.run_turn("Plan the work.") == "answered"
    opening = model.calls[0][0]["content"]
    assert "This session has zero tools." in opening
    assert "use tools" not in opening and "The memory tool" not in opening
    assert "Commands can write" not in opening and "Web tools can reach" not in opening
    assert not session.tool_schemas()
    assert len(tool_results(session)) == 2
    for result in tool_results(session):
        assert "Available tools: 0." in result
        assert "credentials" not in result and "sql" not in result
    assert not session.compact("manual", fresh=True, handoff="Carry the evidence.")
    assert "This session has zero tools." in session.opening_text


def test_unknown_call_lists_only_offered_tools(paths, tmp_path):
    from helpers import tool_results

    model = ScriptedModel([{"tools": [("missing_reader", {})]}, {"content": "Done"}])
    session = make_session(tmp_path, model, tools=["read_file"])
    assert session.run_turn("Read.") == "answered"
    error, = tool_results(session)
    assert error.endswith("Available tools: read_file.")
    assert "This session has zero tools." not in session.opening_text


def test_command_allowlist_keeps_the_actual_write_limit(paths, tmp_path):
    first = make_session(tmp_path, ScriptedModel([{"content": "done"}]),
                         tools=["run_command"], mode="full", writable_paths=[])
    assert "sandbox: on, read-only" in first.opening_text
    assert first.run_turn("Check") == "answered"
    folder = tmp_path / "write"
    folder.mkdir()
    second = make_session(tmp_path, ScriptedModel([{"content": "again"}]), log=first.log,
                          tools=["run_command"], mode="full", writable_paths=[str(folder)])
    assert second.run_turn("Again") == "answered"
    notices = [r.entry.get("text") for r in second.log.branch() if r.entry.get("kind") == "environment"]
    assert any(f"Writable paths: {folder}" in text for text in notices), notices
