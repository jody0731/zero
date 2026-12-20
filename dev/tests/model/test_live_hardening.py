"""Live adapter hardening: Responses wire fields, Chat parallel calls, and errors."""

import json

import httpx2
import openai
import pytest
from openai._models import construct_type
from openai.types.chat import ChatCompletionChunk
from openai.types.responses import ResponseFunctionToolCall

from core import entries
from core.llm import (
    Draft,
    ModelHTTPError,
    UnsupportedExecutionCondition,
    complete,
    request_error_details,
)
from components.model import retry
from components.model.apis import chat_completions, responses
from fake_server import FakeServer


def _chunk(payload):
    base = {
        "id": "chatcmpl-1",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": "m",
        **payload,
    }
    return construct_type(value=base, type_=ChatCompletionChunk)


def test_responses_accepts_obfuscation_p_and_benign_sdk_defaults():
    draft = Draft()
    item = construct_type(
        value={
            "type": "function_call",
            "id": "fc_1",
            "call_id": "call_1",
            "name": "read_file",
            "arguments": '{"path":"a.txt"}',
            "status": "completed",
            "obfuscation": "x9z",
            "p": "cf-pad",
            "caller": {"type": "direct"},
            "namespace": None,
            "async": False,
        },
        type_=ResponseFunctionToolCall,
    )
    assert responses.remember_item(draft, 0, item)
    assert "wire_fields" not in draft.calls[0]
    draft.finish_reason = "tool_calls"
    entry = draft.entry(route="r1")
    entries.ensure_executable(entry)


@pytest.mark.parametrize("field,value,expected_key", [
    ("caller", {"type": "program", "id": "p1"}, "caller"),
    ("namespace", "custom_ns", "namespace"),
    ("async", True, "async"),
    ("unexpected_gate", "strict", "unexpected_gate"),
])
def test_responses_non_default_call_fields_fail_closed_with_key_name(
    field, value, expected_key,
):
    draft = Draft()
    item = construct_type(
        value={
            "type": "function_call",
            "id": "fc_1",
            "call_id": "call_1",
            "name": "read_file",
            "arguments": "{}",
            "status": "completed",
            field: value,
        },
        type_=ResponseFunctionToolCall,
    )
    responses.remember_item(draft, 0, item)
    draft.finish_reason = "tool_calls"
    with pytest.raises(entries.UnsupportedCondition) as exc:
        entries.ensure_executable(draft.entry(route="r1"))
    text = str(exc.value)
    assert f"wire_fields ({expected_key})" in text
    assert "strict" not in text and "custom_ns" not in text


def test_responses_event_obfuscation_and_p_ignored_over_loopback():
    def server_reply(handler, body):
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream")
        handler.end_headers()
        count = iter(range(10))
        call = {
            "type": "function_call", "call_id": "call_1", "id": "fc_1",
            "name": "read_file", "arguments": "", "status": "in_progress",
            "obfuscation": "pad0", "p": "cf0",
        }
        handler.typed("response.output_item.added", count, output_index=0, item=call)
        handler.typed(
            "response.function_call_arguments.delta", count,
            output_index=0, item_id="fc_1", delta='{"path":"a.txt"}',
            obfuscation="pad1", p="cf1",
        )
        done = {**call, "arguments": '{"path":"a.txt"}', "status": "completed"}
        handler.typed("response.output_item.done", count, output_index=0, item=done)
        handler.typed("response.completed", count, response={
            "id": "resp_1", "object": "response", "model": body["model"],
            "created_at": 0, "status": "completed", "output": [done],
            "tool_choice": "auto", "tools": [], "parallel_tool_calls": True,
        })
        return True

    with FakeServer(answer_model=server_reply) as server:
        with responses.make_client(server.url, "test", 5) as client:
            reply = complete(
                responses, client, "small",
                (entries.root("text", "user", text="hi"),),
                route="r1", silence=5,
            )
    assert len(reply.tool_calls) == 1
    assert reply.tool_calls[0].get("name") == "read_file"
    # Turn 2 replay must omit SSE padding keys (`obfuscation`, `p`).
    turn2_conv = (
        entries.root("text", "user", text="hi"),
        reply.entry,
        entries.make(
            "tool_result", id="tr_1", origin="tool",
            created_at="2026-11-23T00:00:00+00:00",
            links=(entries.Link("answers", "call_1"),),
            fields={"tool": "read_file", "result": "ok"},
        ),
    )
    req2 = responses.request("small", turn2_conv, route="r1")
    replayed_fc = [i for i in req2["input"] if i.get("type") == "function_call"]
    assert len(replayed_fc) == 1
    assert "obfuscation" not in replayed_fc[0] and "p" not in replayed_fc[0]


def test_unsupported_execution_condition_has_zero_retries():
    err = UnsupportedExecutionCondition(
        "unsupported execution condition on tools/call: wire_fields (caller)",
    )
    assert retry.retry_delay(err, 0, 1.0) is None
    assert retry.retry_delay(err, 1, 1.0) is None


def test_ensure_executable_reports_extra_and_links_without_values():
    reply = entries.make(
        "assistant_reply",
        origin="model",
        entries=(
            entries.make(
                "tool_call",
                id="call_1",
                fields={"name": "read_file", "arguments": "{}", "secret_flag": "top-secret"},
                links=(entries.Link("depends_on", "other"),),
                extra={"ext_flag": "hidden-val"},
            ),
        ),
    )
    with pytest.raises(entries.UnsupportedCondition) as exc:
        entries.ensure_executable(reply)
    msg = str(exc.value)
    assert "extra (ext_flag)" in msg
    assert "links" in msg
    assert "secret_flag" in msg
    assert "top-secret" not in msg and "hidden-val" not in msg


def test_chat_completions_parallel_tool_calls_index_none_and_colliding_index():
    # Case 1: Gemini-style index=None with distinct ids + continuation without id/index.
    draft = Draft()
    chunks = [
        _chunk({"choices": [{"index": 0, "delta": {"tool_calls": [{
            "id": "call_1", "type": "function",
            "function": {"name": "read_file", "arguments": '{"pa'},
        }]}}]}),
        _chunk({"choices": [{"index": 0, "delta": {"tool_calls": [{
            "function": {"arguments": 'th":"a.txt"}'},
        }]}}]}),
        _chunk({"choices": [{"index": 0, "delta": {"tool_calls": [{
            "id": "call_2", "type": "function",
            "function": {"name": "read_file", "arguments": '{"path":"b.txt"}'},
        }]}}]}),
        _chunk({"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}),
    ]
    for c in chunks:
        chat_completions.fold(draft, c)
    assert sorted(draft.calls) == [0, 1]
    assert draft.calls[0] == {
        "id": "call_1", "name": "read_file", "arguments": '{"path":"a.txt"}',
    }
    assert draft.calls[1] == {
        "id": "call_2", "name": "read_file", "arguments": '{"path":"b.txt"}',
    }
    # finish_reason="stop" with calls normalizes to "tool_calls".
    assert draft.finish_reason == "tool_calls"

    # Case 2: Colliding index=0 with distinct ids must allocate separate int slots.
    draft2 = Draft()
    for c in [
        _chunk({"choices": [{"index": 0, "delta": {"tool_calls": [{
            "index": 0, "id": "call_a", "type": "function",
            "function": {"name": "read_file", "arguments": '{"path":"1.txt"}'},
        }]}}]}),
        _chunk({"choices": [{"index": 0, "delta": {"tool_calls": [{
            "index": 0, "id": "call_b", "type": "function",
            "function": {"name": "read_file", "arguments": '{"pa'},
        }]}}]}),
        _chunk({"choices": [{"index": 0, "delta": {"tool_calls": [{
            "index": 0, "function": {"arguments": 'th":"2.txt"}'},
        }]}}]}),
        _chunk({"choices": [{"index": 0, "delta": {}, "finish_reason": "length"}]}),
    ]:
        chat_completions.fold(draft2, c)
    assert sorted(draft2.calls) == [0, 1]
    assert draft2.calls[0]["id"] == "call_a"
    assert draft2.calls[1] == {
        "id": "call_b", "name": "read_file", "arguments": '{"path":"2.txt"}',
    }
    # Non-"stop" finish_reason like "length" is preserved even with calls.
    assert draft2.finish_reason == "length"

    # Case 3: index=None, id=None opens slot 0; late index=None, id="call_late" binds.
    draft3 = Draft()
    for c in [
        _chunk({"choices": [{"index": 0, "delta": {"tool_calls": [{
            "type": "function", "function": {"name": "read_file", "arguments": '{"path":'},
        }]}}]}),
        _chunk({"choices": [{"index": 0, "delta": {"tool_calls": [{
            "id": "call_late", "function": {"arguments": '"c.txt"}'},
        }]}}]}),
        _chunk({"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}),
    ]:
        chat_completions.fold(draft3, c)
    assert sorted(draft3.calls) == [0]
    assert draft3.calls[0] == {
        "id": "call_late", "name": "read_file", "arguments": '{"path":"c.txt"}',
    }
    assert draft3.finish_reason == "tool_calls"


def test_chat_completions_top_level_thought_signature_preserved_and_replayed():
    draft = Draft()
    chat_completions.fold(draft, _chunk({"choices": [{"index": 0, "delta": {
        "tool_calls": [{
            "index": None,
            "id": "call_sig",
            "type": "function",
            "thought_signature": "top-sig-123",
            "function": {"name": "read_file", "arguments": '{"path":"x.txt"}'},
        }],
    }, "finish_reason": "stop"}]}))
    assert "wire_fields" not in draft.calls[0]
    assert draft.finish_reason == "tool_calls"
    entry = draft.entry(route="route-a", keep_continuation=True)
    entries.ensure_executable(entry)
    calls = tuple(entries.tool_calls(entry))
    msg = chat_completions.assistant_message(entry, calls, "route-a", "")
    assert msg["tool_calls"][0]["thought_signature"] == "top-sig-123"
    # Different route drops private thought_signature.
    other = chat_completions.assistant_message(entry, calls, "route-b", "")
    assert "thought_signature" not in other["tool_calls"][0]


def test_chat_completions_list_delta_content_and_fail_closed_unknown_block():
    draft = Draft()
    chat_completions.fold(draft, _chunk({"choices": [{"index": 0, "delta": {
        "content": [
            {"type": "thinking", "thinking": [{"type": "text", "text": "Step 1. "}]},
            {"type": "reasoning", "text": "Step 2."},
            {"type": "text", "text": "Final answer."},
        ],
    }, "finish_reason": "stop"}]}))
    assert draft.reasoning == "Step 1. Step 2."
    assert draft.content == "Final answer."
    assert draft.unrecognized_outputs == {}
    entries.ensure_executable(draft.entry(route="r"))

    bad = Draft()
    chat_completions.fold(bad, _chunk({"choices": [{"index": 0, "delta": {
        "content": [
            {"type": "text", "text": "ok"},
            {"type": "audio_ref", "url": "https://example.test/a.wav"},
        ],
    }, "finish_reason": "stop"}]}))
    assert bad.unrecognized_outputs == {
        0: {"type": "audio_ref", "url": "https://example.test/a.wav"},
    }
    with pytest.raises(entries.EntryError, match="unsupported executable entry type"):
        entries.ensure_executable(bad.entry(route="r"))

    # Non-str, non-list delta.content also fails closed rather than dropping silently.
    bad_scalar = Draft()
    chat_completions.fold(bad_scalar, _chunk({"choices": [{"index": 0, "delta": {
        "content": {"type": "opaque_blob", "bytes": "abc"},
    }, "finish_reason": "stop"}]}))
    assert bad_scalar.unrecognized_outputs == {
        0: {"content": {"type": "opaque_blob", "bytes": "abc"}},
    }
    with pytest.raises(entries.EntryError, match="unsupported executable entry type"):
        entries.ensure_executable(bad_scalar.entry(route="r"))


def test_list_shaped_error_bodies_unwrapped_for_sdk_and_model_http_error():
    payload = [{
        "error": {
            "code": 400,
            "message": "Invalid argument for key sk-secret-99",
            "status": "INVALID_ARGUMENT",
        },
    }]
    req = httpx2.Request("POST", "http://example.invalid/v1/chat/completions")
    resp = httpx2.Response(400, json=payload, request=req)
    sdk_err = openai.BadRequestError("bad request", response=resp, body=payload)
    details = request_error_details(sdk_err)
    assert details == {
        "http_status": 400,
        "provider_code": "INVALID_ARGUMENT",
        "provider_message": "Invalid argument for key sk-secret-99",
    }

    http_err = ModelHTTPError(400, body=payload)
    assert "INVALID_ARGUMENT" in str(http_err)
    assert request_error_details(http_err) == details

    # Raw non-JSON body never leaks into str(ModelHTTPError) or details.
    raw_err = ModelHTTPError(502, body="<html>secret-html-body</html>")
    assert str(raw_err) == "HTTP 502"
    assert "secret-html-body" not in json.dumps(request_error_details(raw_err))


def test_request_error_details_keeps_status_when_response_json_is_too_deep():
    request = httpx2.Request("POST", "https://example.invalid/v1/responses")
    body = b"[" * 4000 + b'"private body"' + b"]" * 4000
    response = httpx2.Response(400, content=body, request=request)
    error = openai.BadRequestError("private exception", response=response,
                                   body=body.decode())
    assert request_error_details(error) == {"http_status": 400}
