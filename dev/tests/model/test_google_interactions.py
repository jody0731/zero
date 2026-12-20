"""Native Google Interactions adapter, transport, schema, and loopback tests."""

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import assembly
import paths
from core import entries
from core.control import Control, Stopped
from core.llm import (
    CutShort,
    Draft,
    ModelConnectionError,
    ModelHTTPError,
    ModelTimeoutError,
    StreamFailure,
    UnsupportedExecutionCondition,
    complete,
    request_error_details,
)
from components.context.hooks import too_long
from components.model import connect, directory, features, retry, servers
from components.model.apis import google_interactions
from components.model.service import ModelService


def _sse_frame(event_type, data):
    return f"event: {event_type}\ndata: {json.dumps(data)}\n\n"


def _done_frame():
    return "event: done\ndata: [DONE]\n\n"


class _InteractionsServer:
    """Minimal loopback HTTP server speaking Google's /v1beta endpoints."""

    def __init__(self, handler):
        self.handler = handler
        self.requests = []
        self.errors = []
        self._server = None
        self._thread = None

    def __enter__(self):
        parent = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                return

            def _dispatch(self):
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                    raw = self.rfile.read(length) if length else b""
                    body = json.loads(raw) if raw else None
                    rec = {
                        "method": self.command,
                        "path": self.path,
                        "headers": {k.lower(): v for k, v in self.headers.items()},
                        "body": body,
                    }
                    parent.requests.append(rec)
                    parent.handler(self, rec)
                except (BrokenPipeError, ConnectionResetError):
                    return
                except Exception as error:
                    parent.errors.append(error)
                    raise

            def do_GET(self):
                self._dispatch()

            def do_POST(self):
                self._dispatch()

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._server.shutdown()
        self._server.server_close()
        if exc == (None, None, None):
            assert not self.errors, f"server handler errors: {self.errors!r}"

    @property
    def url(self):
        host, port = self._server.server_address
        return f"http://{host}:{port}/v1beta"


def _send_json(handler, status, payload, *, headers=None):
    raw = json.dumps(payload).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(raw)))
    for k, v in (headers or {}).items():
        handler.send_header(k, v)
    handler.end_headers()
    handler.wfile.write(raw)


def _send_sse(handler, text):
    raw = text.encode("utf-8")
    handler.send_response(200)
    handler.send_header("Content-Type", "text/event-stream")
    handler.send_header("Content-Length", str(len(raw)))
    handler.end_headers()
    handler.wfile.write(raw)


def test_normalize_gemini_schema_rules():
    raw = {
        "type": "object",
        "properties": {
            "count": {"type": "integer", "minimum": 0, "exclusiveMinimum": True},
            "cap": {"type": "number", "maximum": 10, "exclusiveMaximum": True},
            "keep": {"type": "number", "minimum": 1, "exclusiveMinimum": False},
            "pair": {
                "type": "array",
                "items": [{"type": "string"}, {"type": "integer"}],
                "additionalItems": False,
            },
            "self_req": {"$ref": "#"},
            "self_opt": {"$ref": "#"},
            "items_nonempty": {"type": "array", "minItems": 1, "items": {"$ref": "#"}},
            "items_empty": {"type": "array", "items": {"$ref": "#"}},
        },
        "required": [
            "count", "missing_prop", "self_req", "items_nonempty", "items_empty",
        ],
        "$defs": {
            "node": {
                "type": "object",
                "properties": {
                    "direct": {"$ref": "#/$defs/node"},
                    "child": {"$ref": "#/$defs/node"},
                },
                "required": ["direct"],
            },
        },
    }
    norm = google_interactions.normalize_gemini_schema(raw)
    assert norm["required"] == ["count", "self_req", "items_nonempty", "items_empty"]
    assert norm["properties"]["count"] == {"type": "integer", "exclusiveMinimum": 0}
    assert norm["properties"]["cap"] == {"type": "number", "exclusiveMaximum": 10}
    assert norm["properties"]["keep"] == {"type": "number", "minimum": 1}
    assert norm["properties"]["pair"] == {
        "type": "array",
        "prefixItems": [{"type": "string"}, {"type": "integer"}],
        "items": False,
    }
    # Required self-ref and non-empty array self-ref are cut; optional/empty kept.
    assert norm["properties"]["self_req"] == {}
    assert norm["properties"]["self_opt"] == {"$ref": "#"}
    assert norm["properties"]["items_nonempty"]["items"] == {}
    assert norm["properties"]["items_empty"]["items"] == {"$ref": "#"}
    assert norm["$defs"]["node"]["properties"]["direct"] == {}
    assert norm["$defs"]["node"]["properties"]["child"] == {"$ref": "#/$defs/node"}


def test_request_mapping_efforts_formats_and_mid_system():
    conv = (
        entries.root("system_prompt", "system", text="System rules."),
        entries.root("text", "user", text="Hello"),
        entries.root("text", "system", text="Mid-turn update."),
    )
    schema = {
        "name": "pick",
        "schema": {
            "type": "object",
            "properties": {"choice": {"type": "string"}},
            "required": ["choice", "undeclared"],
        },
    }
    body = google_interactions.request(
        "models/aurora",
        conv,
        effort="minimal",
        reasoning_summary=True,
        json_schema=schema,
        max_output_tokens=512,
        temperature=0.2,
    )
    assert body["model"] == "aurora"
    assert body["stream"] is True and body["store"] is False
    assert body["system_instruction"] == "System rules."
    assert body["input"] == [
        {"type": "user_input", "content": [{"type": "text", "text": "Hello"}]},
        {
            "type": "user_input",
            "content": [{"type": "text", "text": "Mid-turn update."}],
        },
    ]
    assert body["generation_config"] == {
        "max_output_tokens": 512,
        "temperature": 0.2,
        "thinking_level": "minimal",
    }
    assert body["response_format"] == {
        "type": "text",
        "mime_type": "application/json",
        "schema": {
            "type": "object",
            "properties": {"choice": {"type": "string"}},
            "required": ["choice"],
        },
    }

    body_max = google_interactions.request(
        "aurora", conv[:2], effort="xhigh", reasoning_summary=True, json_mode=True,
    )
    assert body_max["generation_config"] == {
        "thinking_level": "xhigh",
        "thinking_summaries": "auto",
    }
    assert body_max["response_format"] == {
        "type": "text", "mime_type": "application/json",
    }

    body_empty = google_interactions.request("aurora", conv[:2])
    assert "generation_config" not in body_empty
    assert "response_format" not in body_empty

    sample_tool = {
        "type": "function",
        "function": {
            "name": "ping",
            "description": "Ping.",
            "parameters": {"type": "object", "properties": {}},
        },
    }
    body_no_tools = google_interactions.request(
        "aurora", conv[:2], tools=[sample_tool], tool_choice="none",
    )
    assert body_no_tools["tools"][0]["name"] == "ping"
    assert body_no_tools["generation_config"]["tool_choice"] == "none"
    body_omit_choice = google_interactions.request(
        "aurora", conv[:2], tools=[], tool_choice="none",
    )
    assert "tool_choice" not in body_omit_choice.get("generation_config", {})

    # Null tool result coerces to "" rather than JSON null.
    null_conv = (
        entries.root("text", "user", text="hi"),
        entries.make(
            "assistant_reply", id="a1", origin="model",
            created_at="2026-11-23T00:00:00+00:00",
            entries=(entries.make(
                "tool_call", id="call_null",
                fields={"name": "ping", "arguments": "{}"},
            ),),
        ),
        entries.make(
            "tool_result", id="r1", origin="tool",
            created_at="2026-11-23T00:00:00+00:00",
            links=(entries.Link("answers", "call_null"),),
            fields={"tool": "ping", "result": None},
        ),
    )
    null_body = google_interactions.request("aurora", null_conv)
    fn_results = [s for s in null_body["input"] if s.get("type") == "function_result"]
    assert fn_results == [
        {"type": "function_result", "call_id": "call_null", "name": "ping",
         "result": ""},
    ]


def test_fold_recorded_reasoning_and_usage_and_parallel_calls():
    draft = Draft()
    events = [
        {
            "event_type": "interaction.created",
            "interaction": {"model": "aurora"},
        },
        {"event_type": "interaction.status_update", "status": "in_progress"},
        {"event_type": "step.start", "index": 0, "step": {"type": "thought"}},
        {
            "event_type": "step.delta",
            "index": 0,
            "delta": {
                "type": "thought_summary",
                "content": {"type": "text", "text": "Thinking about it."},
            },
        },
        {
            "event_type": "step.delta",
            "index": 0,
            "delta": {"type": "thought_signature", "signature": "sig-thought-0"},
        },
        {"event_type": "step.stop", "index": 0},
        {
            "event_type": "step.start",
            "index": 1,
            "step": {
                "type": "function_call",
                "id": "call_a",
                "name": "read_file",
                "arguments": {},
                "signature": "sig-call-1",
            },
        },
        {
            "event_type": "step.delta",
            "index": 1,
            "delta": {"type": "arguments_delta", "arguments": '{"path":"a.txt"}'},
        },
        {"event_type": "step.stop", "index": 1},
        {
            "event_type": "step.start",
            "index": 2,
            "step": {
                "type": "function_call",
                "id": "call_b",
                "name": "ping",
                "arguments": {},
            },
        },
        {"event_type": "step.stop", "index": 2},
        {
            "event_type": "interaction.completed",
            "interaction": {
                "status": "requires_action",
                "usage": {
                    "total_input_tokens": 32,
                    "total_cached_tokens": 10,
                    "total_output_tokens": 40,
                    "total_thought_tokens": 120,
                    "raw_prompt_token": 63,
                },
            },
        },
    ]
    for ev in events:
        google_interactions.fold(draft, ev)
    assert draft.reasoning == "Thinking about it."
    assert draft.finish_reason == "tool_calls"
    assert draft.tokens == (32, 10, 160)
    assert draft.calls[1] == {
        "id": "call_a", "name": "read_file", "arguments": '{"path":"a.txt"}',
    }
    assert draft.calls[2] == {"id": "call_b", "name": "ping", "arguments": "{}"}
    steps = draft.continuation_items["interaction_step"]
    assert steps[0]["item"] == {
        "type": "thought",
        "signature": "sig-thought-0",
        "summary": [{"type": "text", "text": "Thinking about it."}],
    }
    assert steps[1]["item"] == {
        "type": "function_call",
        "id": "call_a",
        "name": "read_file",
        "arguments": {"path": "a.txt"},
        "signature": "sig-call-1",
    }
    assert steps[2]["item"] == {
        "type": "function_call", "id": "call_b", "name": "ping", "arguments": {},
    }


@pytest.mark.parametrize("string_arguments", [False, True])
def test_terminal_signatures_are_replayed_from_the_saved_steps_by_identity(string_arguments):
    draft = Draft()
    started = [
        {"type": "thought"},
        {"type": "model_output", "content": [{"type": "text", "text": "Checking."}]},
        {"type": "function_call", "id": "call-a", "name": "read_file", "arguments": {}},
        {"type": "function_call", "id": "call-b", "name": "ping", "arguments": {}},
    ]
    for index, step in enumerate(started):
        google_interactions.fold(draft, {"event_type": "step.start", "index": index, "step": step})
    google_interactions.fold(draft, {
        "event_type": "step.delta", "index": 2,
        "delta": {"type": "arguments_delta", "arguments": '{"path": "note.txt"}'},
    })
    for index in range(len(started)):
        google_interactions.fold(draft, {"event_type": "step.stop", "index": index})

    thought = {"type": "thought", "signature": "opaque-thought+/=",
               "summary": [{"type": "text", "text": "Scan the notes."}]}
    call_a = {**started[2], "arguments": {"path": "note.txt"}, "signature": "opaque-a/+="}
    call_b = {**started[3], "signature": "opaque-b+/="}
    terminal_a = {**call_a, "arguments": json.dumps(call_a["arguments"])} if string_arguments else call_a
    google_interactions.fold(draft, {
        "event_type": "interaction.completed",
        "interaction": {"status": "requires_action", "steps": [thought, call_b, terminal_a]},
    })
    saved = draft.entry(route="gemini")
    entries.ensure_executable(saved)
    assert [entries.thaw(node.get("item")) for node in
            entries.matching(saved, "private_continuation")] == [
        thought, started[1], call_a, call_b,
    ]
    assert len(draft.calls) == 2 and draft.content == "Checking."
    results = tuple(entries.make(
        "tool_result", id=f"result-{call['id']}", origin="tool",
        links=(entries.Link("answers", call["id"]),),
        fields={"tool": call["name"], "result": "OK"},
    ) for call in (call_a, call_b))
    conversation = (
        entries.root("user_message", "user", text="Check my notes."),
        saved, *results,
    )
    body = google_interactions.request("aurora", conversation, route="gemini")
    assert body["input"][1:5] == [thought, started[1], call_a, call_b]
    assert [item["call_id"] for item in body["input"][5:]] == ["call-a", "call-b"]


@pytest.mark.parametrize("call_index", [0, 1])
def test_unstreamed_signed_thought_replays_before_the_streamed_call(call_index):
    draft = Draft()
    call = {"type": "function_call", "id": "call-a", "name": "ping",
            "arguments": {}, "signature": "call-signature"}
    thought = {"type": "thought", "signature": "terminal-thought+/=",
               "summary": [{"type": "text", "text": "Check the connection."}]}
    google_interactions.fold(draft, {"event_type": "step.start", "index": call_index, "step": call})
    google_interactions.fold(draft, {"event_type": "step.stop", "index": call_index})
    google_interactions.fold(draft, {
        "event_type": "interaction.completed",
        "interaction": {"status": "requires_action", "outputs": [thought, call]},
    })
    saved = draft.entry(route="gemini")
    entries.ensure_executable(saved)
    result = entries.make(
        "tool_result", id="result-a", origin="tool",
        links=(entries.Link("answers", "call-a"),), fields={"tool": "ping", "result": "OK"},
    )
    body = google_interactions.request("aurora", (saved, result), route="gemini")
    assert body["input"][:2] == [thought, call]
    assert body["input"][2]["call_id"] == "call-a"
    assert list(draft.calls) == [call_index]
    assert draft.reasoning == "Check the connection."


def test_reconstructed_calls_keep_matching_signatures_when_other_steps_change():
    draft = Draft()
    draft.content = "Edited text."
    draft.calls = {
        1: {"id": "call-a", "name": "read_file", "arguments": '{"paths": ["note.txt"]}'},
        2: {"id": "call-b", "name": "read_file", "arguments": '{"paths": ["other.txt"]}'},
        3: {"id": "call-c", "name": "ping", "arguments": "{}"},
    }
    signed = {"type": "function_call", "id": "call-a", "name": "read_file",
              "arguments": {"paths": ["note.txt"]}, "signature": "first"}
    stale = {**signed, "id": "call-b", "signature": "second"}
    draft.continuation_items["interaction_step"] = {
        0: {"item": {"type": "model_output",
                     "content": [{"type": "text", "text": "Original text."}]}},
        1: {"item": {**signed, "arguments": json.dumps(signed["arguments"])}},
        2: {"item": stale},
    }
    saved = draft.entry(route="gemini")
    results = tuple(entries.make(
        "tool_result", id=f"result-{call['id']}", origin="tool",
        links=(entries.Link("answers", call["id"]),),
        fields={"tool": call["name"], "result": "OK"},
    ) for call in draft.calls.values())
    body = google_interactions.request("aurora", (saved, *results), route="gemini")
    assert body["input"][:4] == [
        {"type": "model_output", "content": [{"type": "text", "text": "Edited text."}]},
        signed,
        {"type": "function_call", "id": "call-b", "name": "read_file",
         "arguments": {"paths": ["other.txt"]}},
        {"type": "function_call", "id": "call-c", "name": "ping", "arguments": {}},
    ]


def test_fold_errors_and_unrecognized_outputs_fail_closed():
    draft = Draft()
    with pytest.raises(StreamFailure, match="quota"):
        google_interactions.fold(
            draft,
            {
                "event_type": "interaction.completed",
                "interaction": {
                    "status": "failed",
                    "errors": [{"code": "RESOURCE_EXHAUSTED", "message": "quota"}],
                },
            },
        )
    with pytest.raises(StreamFailure, match="stream boom"):
        google_interactions.fold(
            draft,
            {"event_type": "error", "error": {"code": 500, "status": "INTERNAL",
                                              "message": "stream boom"}},
        )
    with pytest.raises(CutShort, match="unexpected interaction status"):
        google_interactions.fold(
            draft,
            {"event_type": "interaction.completed", "interaction": {"status": "weird"}},
        )

    # Extra unknown key on function_call fails closed via UnsupportedExecutionCondition.
    bad = Draft()
    google_interactions.fold(
        bad,
        {
            "event_type": "step.start",
            "index": 0,
            "step": {
                "type": "function_call",
                "id": "call_x",
                "name": "read_file",
                "arguments": {},
                "execution_mode": "deferred",
            },
        },
    )
    google_interactions.fold(
        bad,
        {
            "event_type": "interaction.completed",
            "interaction": {"status": "requires_action"},
        },
    )
    with pytest.raises(
        entries.UnsupportedCondition, match="wire_fields \\(execution_mode\\)",
    ):
        entries.ensure_executable(bad.entry(route="r1"))

    # Completed provider-executed steps fold into model/hosted_output while
    # pending client obligations fail closed via UnsupportedCondition.
    hosted_draft = Draft()
    for ev in (
        {
            "event_type": "step.start", "index": 0,
            "step": {
                "type": "google_search_call", "id": "gs_1",
                "arguments": {"queries": ["zero"]},
            },
        },
        {"event_type": "step.stop", "index": 0},
        {
            "event_type": "step.start", "index": 1,
            "step": {
                "type": "google_search_result", "call_id": "gs_1",
                "result": [{"url": "https://example.test", "title": "Example"}],
            },
        },
        {"event_type": "step.stop", "index": 1},
        {
            "event_type": "interaction.completed",
            "interaction": {"status": "completed"},
        },
    ):
        google_interactions.fold(hosted_draft, ev)
    hosted_entry = hosted_draft.entry(route="r1")
    entries.ensure_executable(hosted_entry)
    assert [
        n.get("kind") for n in entries.matching(
            hosted_entry, "hosted_output", include_private=False,
        )
    ] == ["google_search_call", "google_search_result"]

    client_bad = Draft()
    google_interactions.fold(client_bad, {
        "event_type": "step.start", "index": 0,
        "step": {"type": "shell_call", "id": "sh_1", "call_id": "call_sh"},
    })
    google_interactions.fold(client_bad, {
        "event_type": "interaction.completed",
        "interaction": {"status": "requires_action"},
    })
    with pytest.raises(entries.UnsupportedCondition, match="shell_call"):
        entries.ensure_executable(client_bad.entry(route="r1"))


def test_loopback_stateless_tool_loop_and_native_model_listing(monkeypatch, tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "hello.txt").write_text("GREETINGS\n")
    turn_step = {"n": 0}
    interaction_bodies = []

    def handle(handler, req):
        if req["path"].endswith("/tokenize"):
            _send_json(handler, 404, {"error": {"code": 404, "message": "not found"}})
            return
        if req["method"] == "GET" and req["path"].startswith("/v1beta/models"):
            if "pageToken=page2" in req["path"]:
                _send_json(handler, 200, {
                    "models": [
                        {
                            "name": "models/aurora-slow",
                            "supportedGenerationMethods": ["generateContent"],
                            "inputTokenLimit": 1_048_576,
                            "outputTokenLimit": 65_536,
                        },
                        {
                            "name": "models/embed-only",
                            "supportedGenerationMethods": ["embedContent"],
                            "inputTokenLimit": 2048,
                        },
                    ],
                })
                return
            _send_json(handler, 200, {
                "models": [
                    {
                        "name": "models/aurora",
                        "supportedGenerationMethods": ["generateContent"],
                        "inputTokenLimit": 1_048_576,
                        "outputTokenLimit": 65_536,
                    },
                ],
                "nextPageToken": "page2",
            })
            return

        interaction_bodies.append(
            (req["method"], req["path"], req["headers"], req["body"]),
        )
        turn_step["n"] += 1
        if turn_step["n"] == 1:
            stream = "".join([
                _sse_frame("interaction.created", {
                    "event_type": "interaction.created",
                    "interaction": {"model": "aurora"},
                }),
                _sse_frame("step.start", {
                    "event_type": "step.start", "index": 0,
                    "step": {"type": "thought"},
                }),
                _sse_frame("step.delta", {
                    "event_type": "step.delta", "index": 0,
                    "delta": {
                        "type": "thought_summary",
                        "content": {"type": "text", "text": "Reading file."},
                    },
                }),
                _sse_frame("step.delta", {
                    "event_type": "step.delta", "index": 0,
                    "delta": {"type": "thought_signature", "signature": "sig-t1"},
                }),
                _sse_frame("step.stop", {"event_type": "step.stop", "index": 0}),
                _sse_frame("step.start", {
                    "event_type": "step.start", "index": 1,
                    "step": {
                        "type": "function_call", "id": "call_1",
                        "name": "read_file", "arguments": {},
                        "signature": "sig-fc1",
                    },
                }),
                _sse_frame("step.delta", {
                    "event_type": "step.delta", "index": 1,
                    "delta": {
                        "type": "arguments_delta",
                        "arguments": '{"path":"hello.txt"}',
                    },
                }),
                _sse_frame("step.stop", {"event_type": "step.stop", "index": 1}),
                _sse_frame("interaction.completed", {
                    "event_type": "interaction.completed",
                    "interaction": {
                        "status": "requires_action",
                        "usage": {
                            "total_input_tokens": 50, "total_cached_tokens": 0,
                            "total_output_tokens": 12, "total_thought_tokens": 20,
                        },
                    },
                }),
                _done_frame(),
            ])
            _send_sse(handler, stream)
            return

        stream = "".join([
            _sse_frame("step.start", {
                "event_type": "step.start", "index": 0,
                "step": {"type": "model_output"},
            }),
            _sse_frame("step.delta", {
                "event_type": "step.delta", "index": 0,
                "delta": {"type": "text", "text": "It says GREETINGS."},
            }),
            _sse_frame("step.stop", {"event_type": "step.stop", "index": 0}),
            _sse_frame("interaction.completed", {
                "event_type": "interaction.completed",
                "interaction": {
                    "status": "completed",
                    "usage": {
                        "total_input_tokens": 90, "total_cached_tokens": 10,
                        "total_output_tokens": 8, "total_thought_tokens": 0,
                    },
                },
            }),
            _done_frame(),
        ])
        _send_sse(handler, stream)

    with _InteractionsServer(handle) as srv:
        shipped = servers.catalog()
        monkeypatch.setitem(servers.CACHE, "shipped", {
            **shipped,
            "google": {**shipped["google"], "url": srv.url},
        })
        monkeypatch.setenv("GEMINI_API_KEY", "synthetic-gem-key")

        # 1. Native paginated listing through directory & ModelService.
        listed = directory.listing(
            srv.url, "synthetic-gem-key", api=google_interactions,
        )
        assert [row["id"] for row in listed] == ["aurora", "aurora-slow"]
        assert listed[0]["context_window"] == 1_048_576
        assert listed[0]["max_output_tokens"] == 65_536
        model_reqs = [r for r in srv.requests if r["path"].startswith("/v1beta/models")]
        assert len(model_reqs) == 2
        assert all(r["headers"].get("x-goog-api-key") == "synthetic-gem-key"
                   for r in model_reqs)

        # 2. model/server/list exposes api & api_title.
        service = ModelService()
        rows = {r["name"]: r for r in service.servers_message({})["servers"]}
        assert rows["google"]["api"] == "google_interactions"
        assert rows["google"]["api_title"] == "the Google Interactions API"

        # 3. Full session tool round trip with stateless signature replay.
        session = assembly.make_session(
            "google/aurora", tmp_path / "sessions",
            workspace=ws, mode="full", thinking_effort="xhigh",
            limits={"model_retries": 0, "model_retry_seconds": 0},
        )
        assert session.run_turn("Read hello.txt") == "answered"

    # Assert all captured wire requests on the main test thread.
    assert len(interaction_bodies) == 2
    for method, path, headers, body in interaction_bodies:
        assert method == "POST" and path == "/v1beta/interactions"
        assert headers.get("x-goog-api-key") == "synthetic-gem-key"
        assert body["model"] == "aurora"
        assert body["store"] is False and body["stream"] is True
        assert body["generation_config"]["thinking_level"] == "xhigh"
        assert body["generation_config"]["thinking_summaries"] == "auto"
    inp = interaction_bodies[1][3]["input"]
    assert any(s.get("type") == "thought" and s.get("signature") == "sig-t1"
               for s in inp)
    assert any(
        s.get("type") == "function_call" and s.get("id") == "call_1"
        and s.get("signature") == "sig-fc1"
        and s.get("arguments") == {"path": "hello.txt"}
        for s in inp
    )
    assert any(
        s.get("type") == "function_result" and s.get("call_id") == "call_1"
        and s.get("name") == "read_file" and "GREETINGS" in str(s.get("result"))
        for s in inp
    )


def test_google_interactions_http_errors_retry_compaction_and_probe_no_v1():
    def handle(handler, req):
        if req["path"] == "/v1beta/models":
            _send_json(handler, 404, {"error": {"code": 404, "status": "NOT_FOUND",
                                                "message": "no models endpoint"}})
            return
        mode = req["body"]["input"][0]["content"][0]["text"]
        if mode == "overlong":
            _send_json(handler, 400, [{
                "error": {
                    "code": 400,
                    "status": "INVALID_ARGUMENT",
                    "message": (
                        "The input token count (1200000) exceeds the maximum "
                        "number of tokens allowed (1048576)."
                    ),
                },
            }])
            return
        if mode == "rate":
            _send_json(
                handler, 429,
                {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED",
                           "message": "Slow down synthetic-secret-key"}},
                headers={"Retry-After": "7"},
            )
            return
        _send_json(handler, 400, {"error": {"code": 400, "status": "INVALID_ARGUMENT",
                                            "message": "bad param"}})

    with _InteractionsServer(handle) as srv:
        # Probe does NOT retry with /v1 prefix on Google Interactions.
        with pytest.raises(connect.ConnectError, match="has no /models"):
            connect.probe(srv.url, "k", api=google_interactions)
        assert [r["path"] for r in srv.requests] == ["/v1beta/models"]

        with google_interactions.make_client(
            srv.url, "synthetic-secret-key", 5,
        ) as client:
            assert client.api_key == "synthetic-secret-key"
            with pytest.raises(ModelHTTPError) as overlong_err:
                complete(
                    google_interactions, client, "aurora",
                    (entries.root("text", "user", text="overlong"),), silence=5,
                )
            assert overlong_err.value.status_code == 400
            assert overlong_err.value.provider_code == "INVALID_ARGUMENT"
            assert too_long(overlong_err.value)
            assert retry.retry_delay(overlong_err.value, 0, 1.0) is None

            with pytest.raises(ModelHTTPError) as rate_err:
                complete(
                    google_interactions, client, "aurora",
                    (entries.root("text", "user", text="rate"),), silence=5,
                )
            assert rate_err.value.status_code == 429
            assert retry.retry_delay(rate_err.value, 0, 1.0) == 7.0
            details = request_error_details(rate_err.value)
            assert details["http_status"] == 429
            assert details["provider_code"] == "RESOURCE_EXHAUSTED"
            assert "synthetic-secret-key" in details["provider_message"]

        # features.measure treats ModelHTTPError 400 as unsupported feature (False).
        with google_interactions.make_client(srv.url, "k", 5) as client:
            row = features.measure(
                "google/aurora", google_interactions, client, "aurora", 5,
            )
            assert row["features"]["strict_json"] is False


def test_google_interactions_stream_cancellation_closes_response():
    started = threading.Event()
    release = threading.Event()

    def handle(handler, req):
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream")
        handler.end_headers()
        handler.wfile.write(
            _sse_frame("step.start", {"event_type": "step.start", "index": 0,
                                      "step": {"type": "model_output"}}).encode()
        )
        handler.wfile.write(
            _sse_frame("step.delta", {"event_type": "step.delta", "index": 0,
                                      "delta": {"type": "text", "text": "hi"}}).encode()
        )
        handler.wfile.flush()
        started.set()
        release.wait(5)

    with _InteractionsServer(handle) as srv:
        ctrl = Control()
        triggered = []

        def stop_soon():
            if started.wait(3):
                time.sleep(0.05)
                triggered.append(True)
                ctrl.stop.set()

        stopper = threading.Thread(target=stop_soon, daemon=True)
        stopper.start()
        try:
            with google_interactions.make_client(srv.url, "none", 5) as client:
                assert client.api_key is None
                with pytest.raises(Stopped):
                    complete(
                        google_interactions, client, "aurora",
                        (entries.root("text", "user", text="hi"),),
                        silence=5, check=ctrl.check,
                    )
        finally:
            release.set()
            stopper.join(timeout=2)
        assert triggered == [True]


def test_model_connection_and_timeout_errors_details_and_retry():
    conn = ModelConnectionError("refused")
    tout = ModelTimeoutError("timed out")
    assert request_error_details(conn) == {"observation": "Connection error."}
    assert request_error_details(tout) == {
        "observation": "ZERO reached its request timeout.",
    }
    assert retry.retry_delay(conn, 0, 1.0) is not None
    assert retry.retry_delay(tout, 0, 1.0) is not None
    # Keyless client omits x-goog-api-key and exposes api_key=None.
    with google_interactions.make_client("http://127.0.0.1:1/v1beta", "none", 1) as c:
        assert c.api_key is None
        assert c.headers() == {}


def test_function_result_uses_called_through_name_for_unwrapped_tools():
    call_entry = entries.make(
        "assistant_reply",
        id="r1",
        origin="model",
        created_at="2026-12-06T03:00:00-05:00",
        entries=(
            entries.make(
                "tool_call",
                origin="model",
                fields={
                    "call_id": "call-1",
                    "name": "call_tool",
                    "arguments": '{"name": "mcp__ledger__reconcile", "arguments": {}}',
                },
            ),
        ),
    )
    result_entry = entries.make(
        "tool_result",
        id="res-1",
        origin="tool",
        created_at="2026-12-06T03:00:01-05:00",
        links=(entries.Link("answers", "call-1"),),
        fields={
            "call": "call-1",
            "tool": "mcp__ledger__reconcile",
            "called_through": "call_tool",
            "result": "RECONCILED-OK",
        },
    )
    _, steps = google_interactions.input_steps((
        entries.root("user_message", "user", text="Run it."),
        call_entry,
        result_entry,
    ))
    fn_calls = [s for s in steps if s.get("type") == "function_call"]
    fn_results = [s for s in steps if s.get("type") == "function_result"]
    assert len(fn_calls) == 1 and fn_calls[0]["name"] == "call_tool"
    assert len(fn_results) == 1 and fn_results[0]["name"] == "call_tool"
