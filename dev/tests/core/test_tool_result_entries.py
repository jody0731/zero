"""Tool evidence stays with its result through redaction, storage and replay."""

import json
from dataclasses import FrozenInstanceError
from types import MappingProxyType, SimpleNamespace

import pytest

from components.context.room import entry_text
from core.prompts import load_prompts
from core import entries, replay, tools
from components.model.apis import chat_completions, responses
from sessions.log import Log


def test_result_owns_its_data_and_exposes_text_explicitly():
    fields = {"captured": [{"value": "first"}]}
    children = [entries.Entry("fixture/output", fields={"text": "saved"})]
    result = tools.Result(
        "output", "heading\n", fields=MappingProxyType(fields),
        entries=children,
    )
    fields["captured"][0]["value"] = "changed"
    fields["new"] = "changed"
    children.clear()

    assert not isinstance(result, str)
    assert not hasattr(result, "__dict__")
    assert result.output == "output" and result.text == "heading\noutput"
    assert entries.thaw(result.fields) == {"captured": [{"value": "first"}]}
    assert len(result.entries) == 1
    with pytest.raises(FrozenInstanceError):
        result.output = "changed"
    with pytest.raises(TypeError):
        result.fields["captured"][0]["value"] = "changed"
    with pytest.raises(TypeError):
        result.entries[0].fields["text"] = "changed"
    empty = tools.Result("", fields=None)
    assert empty.fields == {}
    with pytest.raises(TypeError):
        empty.fields["changed"] = True


@pytest.mark.parametrize("origin", ["model", "system", "user"])
@pytest.mark.parametrize("nested", [False, True])
def test_tool_children_inherit_only_tool_authority(origin, nested):
    child = entries.Entry("fixture/authority", origin=origin)
    if nested:
        child = entries.Entry("fixture/wrapper", entries=(child,))
    with pytest.raises(entries.EntryError, match=f"tool entry cannot contain {origin}"):
        tools.Result("", entries=(child,))


def test_result_children_must_be_entries():
    with pytest.raises(entries.EntryError, match="Entry objects"):
        tools.Result("", entries=[{"type": "fixture/authority"}])


def test_tool_children_reach_disk_and_both_adapters_intact(scripted, monkeypatch):
    secret = "synthetic-tool-credential"
    pin = "983147"
    private_text = "private provider continuation"
    internal_note = "internal tool bookkeeping"
    descriptor_spec = entries.EntrySpec("fixture/descriptor")
    monkeypatch.setitem(entries.SPECS, descriptor_spec.type, descriptor_spec)

    @tools.tool(load_prompts(__file__))
    def fixture_inspection(credential: str):
        assert credential == secret
        counters = entries.Entry(
            "fixture/counters", fields={pin: int(pin), "note": f"pin {pin}"},
            extra={"value": secret},
        )
        descriptor = entries.Entry(
            "fixture/descriptor",
            fields={"id": f"att-{pin}", "sha256": f"00{pin}ff", "bytes": int(pin)},
            extra={"raw": pin},
        )
        structured = entries.make("tool_result", fields={
            "result": {"samples": [credential, pin, int(pin), 0, False, None]},
            "notes": {"detail": internal_note},
        })
        private = entries.make("provider_item", fields={
            "route": "fixture", "kind": "reasoning_detail",
            "item": {"text": private_text},
        })
        evidence = entries.Entry(
            "fixture/observations", fields={"text": f"Child found {credential}."},
            entries=(counters, descriptor, structured, private),
        )
        return tools.Result(
            f"Output used {credential}.", head=f"Heading for {credential}\n",
            fields={"reported": {pin: int(pin), "token": credential}},
            entries=(evidence,),
        )

    monkeypatch.setitem(tools.TOOLS, "fixture_inspection", fixture_inspection.declared)
    session, _ = scripted([
        {"tools": [("fixture_inspection", {"credential": secret})]},
        {"content": "Done."},
    ])
    assert session.run_turn("Inspect the fixture.") == "answered"

    reopened = Log(session.log.path)
    [result] = [r.entry for r in reopened.records()
                if entries.has(r.entry, "tool_result")]
    assert result.get("ran") is True
    assert result.get("result") == f"Heading for {secret}\nOutput used {secret}."
    assert result.get("output_at") == len(f"Heading for {secret}\n")
    assert result.get("fields") == {"reported": {pin: int(pin), "token": secret}}
    assert json.loads(result.get("arguments")) == {"credential": secret}
    [evidence] = result.entries
    counters, descriptor, structured, private = evidence.entries
    assert evidence.get("text") == f"Child found {secret}."
    assert counters.fields == {pin: int(pin), "note": f"pin {pin}"}
    assert counters.extra == {"value": secret}
    assert descriptor.fields == {
        "id": f"att-{pin}", "sha256": f"00{pin}ff", "bytes": int(pin),
    }
    assert descriptor.extra == {"raw": pin}
    samples = {"samples": [secret, pin, int(pin), 0, False, None]}
    assert entries.thaw(structured.get("result")) == samples
    assert private.get("item") == {"text": private_text}
    assert {origin for _, origin, _, _ in entries.walk(result)} == {"tool"}
    saved = reopened.path.read_text()
    assert secret in saved

    conversation = replay.replay(reopened.branch(), current_branch=True)
    assert result in conversation
    [sized] = json.loads(entry_text(result))
    assert sized["answer"] == entries.linked_to(result, "answers")
    for api in (chat_completions, responses):
        wire = api.request("fixture", conversation, route="fixture")
        if api is chat_completions:
            [output] = [item["content"] for item in wire["messages"]
                        if item["role"] == "tool"]
        else:
            [output] = [item["output"] for item in wire["input"]
                        if item["type"] == "function_call_output"]
        assert output.count(f"Child found {secret}.") == 1
        assert pin in output
        assert json.dumps(samples, ensure_ascii=False) in output
        assert sized["text"] == output
        request = json.dumps(wire)
        for hidden in (private_text, internal_note):
            assert hidden not in request
