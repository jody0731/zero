"""Route changes are durable, session-scoped and separate from human selections."""

import json

from core import entries, timeline, tools
from dev.evalkit.scripted import ScriptedModel
from test_runtime import log_of, run_until_idle, send
from test_session_control_7182b import _build_full_runtime


def test_effort_only_switch_preserves_prefix_and_exposes_route(scripted):
    session, client = scripted([
        {"tools": [("model", {}), ("model", {"effort": "high"})]},
        {"content": "done"},
    ])
    assert tools.has_trait("model", "side_by_side", {})
    assert not tools.has_trait("model", "side_by_side", {"effort": "high"})
    session.run_turn("Set effort to high.")
    records = session.log.records()
    before, after = [json.loads(r.entry.get("result")) for r in records
                     if entries.has(r.entry, "tool_result")]
    assert before["context_window"] == 32768
    assert "high" in before["supported_efforts"]
    assert {"search", "stt", "tts", "image", "video"} == after["utilities"].keys()
    assert after["effort"] == session.model.effort == "high"
    assert not after["effort_pinned"] and not after["model_pinned"]
    [switch] = [r.entry for r in records if timeline.is_switch(r)]
    assert switch.get("actor")["kind"] == "agent"
    assert switch.get("to") == {"thinking_effort": "high"}
    assert client.calls[0][0] == client.calls[1][0]
    assert not any(r.entry.get("why") == "model" for r in records)
    assert session.prefix_mark() == records[0].entry.get("prefix_mark")


def test_model_tool_switch_updates_server_and_logged_route_without_repin(paths, tmp_path):
    client = ScriptedModel([{"tools": [("model", {"model": "scripted-spare"})]},
                            {"content": "done"}])
    runtime = _build_full_runtime(paths, tmp_path, {"default": client})
    try:
        sid = send(runtime, "Change the model", workspace=str(tmp_path))["session"]
        run_until_idle(runtime)
        records = log_of(paths, sid)
        [result] = [r.entry.get("result") for r in records if entries.has(r.entry, "tool_result")]
        assert json.loads(result)["model"] == "scripted-spare"
        assert timeline.running_with(records)["model"] == "scripted-spare"
        assert runtime.runs_with(sid)["model"] == "scripted-spare"
        assert any(r.entry.get("why") == "model" for r in records)
        assert not runtime.effective_pins(sid)["model_pin"]
    finally:
        runtime.stop(2)


def test_caller_pins_reject_agent_route_changes(paths, tmp_path):
    client = ScriptedModel([{"tools": [("model", {"effort": "high"}),
                                      ("model", {"model": "scripted-spare"})]},
                            {"content": "done"}])
    runtime = _build_full_runtime(paths, tmp_path, {"default": client})
    try:
        sid = send(runtime, "Read", workspace=str(tmp_path), model="scripted",
                   thinking_effort="low")["session"]
        run_until_idle(runtime)
        records = log_of(paths, sid)
        replies = [r.entry.get("result") for r in records if entries.has(r.entry, "tool_result")]
        assert len(replies) == 2 and all("pinned" in reply for reply in replies)
        assert runtime.runs_with(sid)["model"] == "scripted"
        assert runtime.runs_with(sid)["thinking_effort"] == "low"
    finally:
        runtime.stop(2)
