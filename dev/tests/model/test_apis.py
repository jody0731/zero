"""The APIs ZERO speaks, a file each (model/apis/): each API's
standard fields from ZERO's messages and the request's own, its events into
a reply by its contract, whatever the server. No test reaches a real API:
the scripted model stands in, and the fake server on localhost for the real
SDK's parsing."""

import pytest
from fake_server import FakeServer
from helpers import wire_entries
from openai import OpenAI

import assembly
from core import entries
from core.llm import (
    CutShort, Draft, UnsupportedExecutionCondition, complete,
)
from components.model.apis import APIS, chat_completions, google_interactions, responses
from dev.evalkit.scripted import ScriptedModel

TOOL = {"type": "function", "function": {
    "name": "run_command", "description": "Run a command.",
    "parameters": {"type": "object",
                   "properties": {"command": {"type": "string"}}},
}}
SCHEMA = {"name": "colour", "schema": {"type": "object"}}
# What both adapters send from the same conversation.
CHAT = [
    {"role": "system", "content": "You are ZERO."},
    {"role": "user", "content": "How full is the disk?"},
    {"role": "assistant", "content": "Checking.",
     "reasoning_content": "df will say.",
     "tool_calls": [{"id": "call_1", "type": "function",
                     "function": {"name": "run_command",
                                  "arguments": '{"command": "df"}'}}]},
    {"role": "tool", "tool_call_id": "call_1", "content": "42% used"},
    {"role": "user", "content": "Thanks."},
]
TALK = wire_entries(CHAT)


@pytest.mark.parametrize("adapter", [chat_completions, responses, google_interactions])
@pytest.mark.parametrize("count", [1, 2])
def test_free_text_permission_answer_follows_all_native_results(adapter, count):
    # A parked turn records the answer durably before the denied tool result.
    calls = [dict(CHAT[2]["tool_calls"][0], id=f"call_{i}") for i in range(count)]
    results = [dict(CHAT[3], tool_call_id=call["id"], content="Not run.")
               for call in reversed(calls)]
    history = wire_entries([*CHAT[:2], dict(CHAT[2], tool_calls=calls), *results])
    answer = entries.root("answer", "user", as_message=True, text="Explain it instead.")
    recorded = (*history[:3], answer, *history[3:])
    expected = (*history, answer)
    request = adapter.request("m", recorded, tools=[TOOL])
    assert request == adapter.request("m", expected, tools=[TOOL])
    items = request["messages" if adapter is chat_completions else "input"]
    assert "Explain it instead." in str(items[-1])
    assert [item.get("tool_call_id", item.get("call_id")) for item in items[-count-1:-1]] == [
        result["tool_call_id"] for result in results
    ]
    assert recorded[3] is answer


# --------------------------------------------- the Chat Completions API


def test_chat_projects_entries_and_keeps_tool_schemas():
    fields = chat_completions.request("m", TALK, tools=[TOOL])
    assert fields["messages"] == CHAT and fields["tools"] == [TOOL]
    assert fields["stream"] is True
    assert fields["stream_options"] == {"include_usage": True}
    # Nothing is sent that wasn't asked for
    assert set(fields) == {"model", "messages", "stream", "stream_options",
                           "tools"}


@pytest.mark.parametrize("effort", ["off", "none", "low", "medium", "high", "max"])
def test_chat_sends_the_effort_as_reasoning_effort(effort):
    assert chat_completions.request("m", [], effort=effort)[
        "reasoning_effort"] == effort


def test_chat_asks_for_json_by_its_standard_field():
    strict = chat_completions.request("m", [], json_schema=SCHEMA)
    assert strict["response_format"] == {
        "type": "json_schema",
        "json_schema": {"name": "colour", "strict": True,
                        "schema": {"type": "object"}},
    }
    mode = chat_completions.request("m", [], json_mode=True)
    assert mode["response_format"] == {"type": "json_object"}
    capped = chat_completions.request("m", [], temperature=0,
                                      max_output_tokens=1)
    assert (capped["temperature"], capped["max_completion_tokens"]) == (0, 1)


# ------------------------------------------------- the Responses API


def test_responses_turns_zeros_messages_into_items():
    fields = responses.request("m", TALK, tools=[TOOL])
    assert fields["instructions"] == "You are ZERO."
    assert fields["store"] is False and fields["stream"] is True
    assert fields["input"] == [
        {"type": "message", "role": "user", "content": "How full is the disk?"},
        {"type": "reasoning", "summary": [],
         "content": [{"type": "reasoning_text", "text": "df will say."}]},
        {"type": "message", "role": "assistant", "content": "Checking."},
        {"type": "function_call", "call_id": "call_1", "name": "run_command",
         "arguments": '{"command": "df"}'},
        {"type": "function_call_output", "call_id": "call_1",
         "output": "42% used"},
        {"type": "message", "role": "user", "content": "Thanks."},
    ]
    # A function tool of its own shape, not strict: ZERO's arguments may be
    # left out
    assert fields["tools"] == [{
        "type": "function", "name": "run_command", "description": "Run a command.",
        "parameters": TOOL["function"]["parameters"], "strict": False,
    }]


def test_responses_sends_effort_json_and_the_cap_by_its_standard_fields():
    fields = responses.request("m", [], effort="none", json_schema=SCHEMA,
                               temperature=0, max_output_tokens=16)
    assert fields["reasoning"] == {"effort": "none"}
    assert fields["text"] == {"format": {
        "type": "json_schema", "name": "colour", "strict": True,
        "schema": {"type": "object"},
    }}
    assert (fields["temperature"], fields["max_output_tokens"]) == (0, 16)
    mode = responses.request("m", [], json_mode=True)
    assert mode["text"] == {"format": {"type": "json_object"}}
    assert set(responses.request("m", [])) == {"model", "input", "stream",
                                                "store"}


def test_a_responses_reply_is_built_from_its_events():
    model = ScriptedModel([{
        "reasoning": "df will say.", "content": "Checking.",
        "tools": [("run_command", {"command": "df"}), ("job", {})],
        "prompt_tokens": 900, "cached_tokens": 700,
    }])
    reply = complete(responses, model, "m", TALK, silence=5)
    assert model.apis == ["responses"]
    assert reply.content == "Checking." and reply.reasoning == "df will say."
    assert reply.finish_reason == "tool_calls"
    calls = [(c.id, c.get("name"), c.get("arguments"))
             for c in reply.tool_calls]
    assert calls == [("call_1_0", "run_command", '{"command": "df"}'),
                     ("call_1_1", "job", "{}")]
    assert (reply.prompt_tokens, reply.cached_tokens,
            reply.completion_tokens) == (900, 700, 10)
    # Kept as ZERO keeps every reply
    assert entries.combined_text(reply.entry, "reasoning") == "df will say."


@pytest.mark.parametrize("item, finish", [
    ({"content": "x"}, "stop"),
    ({"content": "x", "finish_reason": "length"}, "length"),
    ({"content": "x", "incomplete": "content_filter"}, "content_filter"),
])
def test_how_a_response_ends_in_zeros_words(item, finish):
    reply = complete(responses, ScriptedModel([item]), "m", [], silence=5)
    assert reply.finish_reason == finish


@pytest.mark.parametrize("item, said", [
    ({"content": "x", "no_finish": True},
     "the stream ended before the reply did"),
    ({"content": "x", "failed": "overloaded"},
     "the response failed: overloaded"),
    ({"content": "x", "incomplete": "interrupted"},
     "the response is incomplete (interrupted)"),
])
def test_a_response_that_didnt_complete_is_cut_short(item, said):
    with pytest.raises(CutShort) as cut:
        complete(responses, ScriptedModel([item]), "m", [], silence=5)
    assert str(cut.value) == said


def test_only_events_that_carry_something_reset_the_clock():
    from types import SimpleNamespace as Event

    draft = Draft()
    assert not responses.fold(draft, Event(type="response.created"))
    assert not responses.fold(draft, Event(type="response.in_progress"))
    assert responses.fold(draft, Event(type="response.output_text.delta",
                                       output_index=0, delta="a"))


def test_both_apis_stream_through_the_real_sdk():
    with FakeServer(thinks="always") as server:
        client = OpenAI(base_url=server.url, api_key="x", max_retries=0)
        for api in (chat_completions, responses):
            reply = complete(api, client, "small", TALK, silence=5)
            assert reply.content.strip() == "hello from the server", api.NAME
            assert reply.reasoning == "Let me think."
            assert reply.finish_reason == "stop"
            assert (reply.prompt_tokens, reply.cached_tokens,
                    reply.completion_tokens) == (10, 4, 3)
    paths_called = [seen[0] for seen in server.seen]
    assert paths_called == ["/v1/chat/completions", "/v1/responses"]


@pytest.mark.parametrize("route", ["chat_completions", "responses"])
@pytest.mark.parametrize(("field", "value"), [
    ("condition", None), ("new_field", {"classification": "unrecognized"}),
])
def test_raw_stream_preserves_extra_call_fields_in_late_chunks(route, field, value):
    def server_reply(handler, body):
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream")
        handler.end_headers()
        if route == "chat_completions":
            handler.chunk(body, {"tool_calls": [{
                "index": 0, "id": "first", "type": "function",
                "function": {"name": "read_file", "arguments": "{"},
            }]}, None)
            handler.chunk(body, {"tool_calls": [{"index": 0, "function": {
                "arguments": "}", field: value,
            }}]}, None)
            handler.chunk(body, {}, "tool_calls")
            handler.wfile.write(b"data: [DONE]\n\n")
        else:
            count = iter(range(10))
            call = {"type": "function_call", "call_id": "first", "id": "fc",
                    "name": "read_file", "arguments": "", "status": "in_progress"}
            handler.typed("response.output_item.added", count, output_index=0,
                          item=call)
            done = {**call, "arguments": "{}", "status": "completed"}
            handler.typed("response.output_item.done", count, output_index=0,
                          item={**done, field: value})
            handler.typed("response.completed", count, response={
                "id": "response", "object": "response", "model": body["model"],
                "created_at": 0, "status": "completed", "output": [done],
                "tool_choice": "auto", "tools": [], "parallel_tool_calls": True,
            })
        return True

    received = []

    def on_delta(draft):
        received.append(draft)

    with FakeServer(answer_model=server_reply) as server:
        with OpenAI(base_url=server.url, api_key="test", max_retries=0) as client:
            with pytest.raises(
                UnsupportedExecutionCondition, match="unsupported execution condition",
            ):
                complete(APIS[route], client, "small", TALK, silence=5,
                         on_delta=on_delta)
    fields = received[-1].calls[0]["wire_fields"]
    assert (fields["function"] if route == "chat_completions" else fields) == {
        field: value,
    }


def test_a_session_on_deepseek_speaks_the_responses_api(discovered, tmp_path):
    model = ScriptedModel([
        {"reasoning": "Look.", "tools": [("run_command", {"command": "echo hi"})]},
        {"content": "It said hi."},
    ])
    session = assembly.make_session(
        "deepseek/swift", tmp_path / "t", client=model,
        mode="full", ask=None, workspace=tmp_path / "ws",
        limits={"model_retry_seconds": 0},
    )
    assert session.run_turn("Say hi.") == "answered"
    assert model.apis == ["responses", "responses"]
    second = model.calls[1]
    kinds = [item.get("type", item.get("role")) for item in second]
    assert kinds[0] == "system"
    call = next(i for i in second if i.get("type") == "function_call")
    output = next(i for i in second if i.get("type") == "function_call_output")
    assert call["call_id"] == output["call_id"] == "call_1_0"
    assert "hi" in output["output"]
    assert kinds.index("reasoning") < kinds.index("function_call")


@pytest.mark.parametrize("api", [chat_completions, responses])
def test_prepared_json_skips_sdk_type_walk_and_keeps_wire_fields(api, monkeypatch):
    import importlib

    module = importlib.import_module(
        "openai.resources.chat.completions.completions"
        if api is chat_completions else "openai.resources.responses.responses"
    )
    options = {"tools": [TOOL], "effort": "high", "json_schema": SCHEMA,
               "temperature": 0, "max_output_tokens": 32}
    if api is chat_completions:
        options["prefill_progress"] = True
    with FakeServer(key="test-key", structured=True) as server:
        with OpenAI(base_url=server.url, api_key="test-key",
                    max_retries=0) as client:
            create = (client.chat.completions.create if api is chat_completions
                      else client.responses.create)
            with create(**api.request("small", TALK, **options)) as stream:
                list(stream)

            def unnecessary_walk(*args, **kwargs):
                raise AssertionError("prepared JSON was walked through SDK types")

            monkeypatch.setattr(module, "maybe_transform", unnecessary_walk)
            reply = complete(api, client, "small", TALK, silence=5, **options)
            assert reply.finish_reason == "stop"
            assert reply.content
    assert len(server.seen) == 2
    assert server.seen[0] == server.seen[1]


@pytest.mark.parametrize("api", [chat_completions, responses])
def test_prepared_json_keeps_sdk_errors_and_disabled_retries(api):
    from openai import InternalServerError

    with FakeServer(broken=True) as server:
        with OpenAI(base_url=server.url, api_key="test-key",
                    max_retries=0) as client:
            with pytest.raises(InternalServerError):
                complete(api, client, "small", TALK, silence=5)
    assert len(server.seen) == 1


@pytest.mark.parametrize("api", list(APIS.values()), ids=lambda a: a.NAME)
def test_native_api_adapter_contract(discovered, api):
    assert set(APIS) == {"chat_completions", "responses", "google_interactions"}
    assert isinstance(api.NAME, str) and api.NAME
    assert isinstance(api.TITLE, str) and api.TITLE
    assert isinstance(api.FEATURES, tuple)
    assert all(isinstance(f, str) and f for f in api.FEATURES)
    assert type(api.MIN_OUTPUT_TOKENS) is int and api.MIN_OUTPUT_TOKENS >= 1
    assert isinstance(api.RETRY_V1_PREFIX, bool)
    assert callable(api.make_client)
    from components.model import directory
    assert callable(directory.rows)
    assert callable(api.open_stream)
    assert callable(api.fold)
    assert callable(api.request_options)
    assert callable(api.keeps_continuation)
    alive = getattr(api, "alive", None)
    assert alive is None or callable(alive)
    assert isinstance(api.request_options(None), dict)
    assert isinstance(api.keeps_continuation(None), bool)


def test_history_route_hash_and_eager_unknown_api_failure():
    from hashlib import sha256
    import json
    from components.model import limits, servers

    entry = {
        "url": "https://api.openai.com/v1",
        "models": {"prism": {"context_window": 1_050_000}},
    }
    srv = servers.ModelServer("openai", entry, "prism", refresh=False)
    expected_tuple = (
        "openai",
        limits.endpoint("https://api.openai.com/v1"),
        "responses",
        "prism",
    )
    expected_hash = sha256(json.dumps(expected_tuple).encode()).hexdigest()
    assert srv.history_route == expected_hash
    assert srv.api is responses

    with pytest.raises(KeyError):
        servers.ModelServer(
            "bad",
            {"url": "https://example.test/v1", "api": "nonexistent_api"},
            "m",
            refresh=False,
        )


def test_responses_web_search_call_folds_completed_and_fails_pending_client():
    from types import SimpleNamespace as Event

    draft = Draft()
    item = {"id": "ws_1", "type": "web_search_call", "status": "completed"}
    assert responses.remember_item(draft, 0, item)
    assert draft.unrecognized_outputs == {}
    assert draft.hosted_outputs[0]["kind"] == "web_search_call"
    assert draft.hosted_outputs[0]["execution"] == "server"
    assert draft.hosted_outputs[0]["status"] == "completed"

    search_draft = Draft()
    lookup = responses.ResponsesSearch("q", 5)
    lookup.fold(
        search_draft,
        Event(type="response.output_item.done", output_index=0, item=item),
    )
    assert search_draft.unrecognized_outputs == {}
    # Unrelated pending client items still fail closed even inside ResponsesSearch.
    lookup.fold(
        search_draft,
        Event(
            type="response.output_item.done",
            output_index=1,
            item={"id": "cc_1", "type": "computer_call"},
        ),
    )
    assert search_draft.unrecognized_outputs[1]["type"] == "computer_call"


def test_responses_done_empty_arguments_does_not_clobber_streamed_deltas():
    from types import SimpleNamespace as Event

    class _DeltaEvent:
        type = "response.function_call_arguments.delta"
        output_index = 0
        delta = '{"path": "a.txt"}'

        @staticmethod
        def model_dump(mode="json", exclude_unset=True):
            return {"type": "response.function_call_arguments.delta",
                    "output_index": 0, "delta": '{"path": "a.txt"}'}

    draft = Draft()
    added = {
        "id": "fc_1", "type": "function_call", "call_id": "call_1",
        "name": "read_file", "arguments": "", "status": "in_progress",
    }
    responses.fold(
        draft,
        Event(type="response.output_item.added", output_index=0, item=added),
    )
    responses.fold(draft, _DeltaEvent())
    assert draft.calls[0]["arguments"] == '{"path": "a.txt"}'
    done_empty = {
        "id": "fc_1", "type": "function_call", "call_id": "call_1",
        "name": "read_file", "arguments": "", "status": "completed",
    }
    responses.fold(
        draft,
        Event(type="response.output_item.done", output_index=0, item=done_empty),
    )
    assert draft.calls[0]["arguments"] == '{"path": "a.txt"}'


def test_responses_incomplete_does_not_persist_early_in_progress_reasoning():
    from types import SimpleNamespace as Event

    draft = Draft()
    responses.fold(
        draft,
        Event(
            type="response.output_item.added",
            output_index=0,
            item={
                "id": "rs_partial", "type": "reasoning",
                "encrypted_content": "enc-partial", "status": "in_progress",
            },
        ),
    )
    responses.fold(
        draft,
        Event(
            type="response.incomplete",
            response=Event(
                output=[],
                usage=None,
                incomplete_details=Event(reason="max_output_tokens"),
            ),
        ),
    )
    assert draft.finish_reason == "length"
    assert draft.continuation_items == {}
    entry = draft.entry(route="r1", keep_continuation=True)
    assert not any(child.type == "model/provider_item" for child in entry.entries)


def test_provider_items_deterministic_order_and_nested_reasoning_details():
    draft = Draft()
    # Insert out of canonical order to verify deterministic emission order.
    draft.continuation_items["zzz_extra"] = {0: {"item": {"x": 1}}}
    draft.continuation_items["reasoning_detail"] = {0: {"item": {"text": "r"}}}
    draft.continuation_items["thought_signature"] = {
        0: {
            "call_id": "c1", "name": "read_file", "arguments": "{}",
            "extra_content": {"google": {"thought_signature": "sig"}},
        },
    }
    draft.continuation_items["response_item"] = {
        0: {"item": {"type": "reasoning", "encrypted_content": "e"}},
    }
    draft.continuation_items["aaa_extra"] = {0: {"item": {"y": 2}}}
    entry = draft.entry(route="r1", keep_continuation=True)
    kinds = [c.get("kind") for c in entry.entries if c.type == "model/provider_item"]
    assert kinds == [
        "response_item", "thought_signature", "reasoning_detail",
        "aaa_extra", "zzz_extra",
    ]

    # Index-less reasoning details append at O(1) len(items).
    chat_draft = Draft()
    chat_completions.fold_reasoning_details(
        chat_draft, [{"type": "reasoning.text", "text": "one"}],
    )
    chat_completions.fold_reasoning_details(
        chat_draft, [{"type": "reasoning.text", "text": "two"}],
    )
    details = chat_draft.continuation_items["reasoning_detail"]
    assert sorted(details) == [0, 1]
    assert details[0]["item"]["text"] == "one"
    assert details[1]["item"]["text"] == "two"


@pytest.mark.parametrize("adapter", [responses, google_interactions])
def test_native_continuation_after_call_keeps_results_adjacent(adapter):
    draft = Draft()
    if adapter is responses:
        call = {"id": "fc", "type": "function_call", "call_id": "ask", "name": "ping", "arguments": "{}"}
        text = {"type": "message", "role": "assistant",
                "content": [{"type": "output_text", "text": "Checking."}]}
        for i, item in enumerate([call, text]):
            responses.remember_item(draft, i, item)
        if not draft.content:
            draft.add_content("Checking.")
        types = ["message", "function_call", "function_call_output", "message"]
    else:
        call = {"id": "ask", "type": "function_call", "name": "ping", "arguments": {}, "signature": "signed"}
        text = {"type": "model_output", "content": [{"type": "text", "text": "Checking."}]}
        for i, step in enumerate([call, text]):
            adapter.fold(draft, {"event_type": "step.start", "index": i, "step": step})
            adapter.fold(draft, {"event_type": "step.stop", "index": i})
        types = ["model_output", "function_call", "function_result", "user_input"]
    original = draft.entry(route="test")
    saved = entries.Entry.from_dict(original.to_dict(), root=False)
    result = entries.make("tool_result", id="result", origin="tool",
                          links=(entries.Link("answers", "ask"),),
                          fields={"tool": "ping", "result": "Not run."})
    answer = entries.root("answer", "user", as_message=True, text="Explain instead.")
    items = adapter.request("m", [saved, answer, result], route="test")["input"]
    assert [item["type"] for item in items] == types
    assert "Checking." in str(items[0]) and "Explain instead." in str(items[-1])
    assert items[2]["call_id"] == "ask"
    if adapter is google_interactions:
        assert items[1]["signature"] == "signed"
