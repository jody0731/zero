"""Execution-ownership hosted-output folding, deduplication, and tool_choice tests."""

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
from types import SimpleNamespace

import httpx2
import pytest
from openai import OpenAI
from openai.types.responses import (
    ResponseFunctionShellToolCall,
    ResponseFunctionWebSearch,
    ResponseToolSearchCall,
)
from openai.types.responses.response_output_item import McpApprovalRequest, McpCall

import assembly
import paths
from core import entries, replay as replay_log
from core.llm import Draft, Reply, UnsupportedExecutionCondition, complete
from core.records import Step, Turn
from components.model import connect, manifest as model_manifest, servers
from components.model.apis import (
    chat_completions,
    google_interactions,
    responses,
)
from dev.tests.model.fake_server import FakeServer
from sessions.log import Log


TOOL = {
    "type": "function",
    "function": {
        "name": "read_file",
        "description": "Read a file",
        "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
    },
}


def _talk():
    return (
        entries.root("system_prompt", "system", text="Be brief."),
        entries.root("user_message", "user", text="Check this."),
    )


def _sse_frames(events):
    return "".join(f"data: {json.dumps(event)}\n\n" for event in events)


def _google_sse(frames):
    return "".join(
        f"event: {name}\ndata: {json.dumps(payload)}\n\n"
        for name, payload in frames
    ) + "event: done\ndata: [DONE]\n\n"


class _LoopbackHTTP:
    """Minimal loopback HTTP server capturing request bodies and serving SSE."""

    def __init__(self, handler):
        self.handler = handler
        self.requests = []
        self._server = None
        self._thread = None

    def __enter__(self):
        parent = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                body = json.loads(raw.decode("utf-8")) if raw else None
                if self.path == "/tokenize":
                    data = b'{"error":"not found"}'
                    self.send_response(404)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(data)
                    return
                idx = len(parent.requests)
                parent.requests.append((self.path, body))
                status, content_type, payload = parent.handler(self.path, body, idx)
                data = payload.encode("utf-8") if isinstance(payload, str) else payload
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(data)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(
            target=self._server.serve_forever, daemon=True,
        )
        self._thread.start()
        return self

    @property
    def url(self):
        host, port = self._server.server_address
        return f"http://{host}:{port}"

    def __exit__(self, *exc):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2)


def _loopback_session(monkeypatch, server, served_name, log_path, ws, *, limits=None):
    monkeypatch.setattr(
        model_manifest, "resolve", lambda *a, **kw: (server, served_name),
    )
    monkeypatch.setattr(
        servers, "resolve", lambda *a, **kw: (server, served_name),
    )
    return assembly.make_session(
        f"{server.name}/{served_name}",
        log=Log(log_path),
        workspace=ws,
        mode="full",
        limits=limits,
    )


def test_tool_choice_none_threaded_in_all_three_adapters():
    conv = _talk()

    resp_body = responses.request("prism", conv, tools=[TOOL], tool_choice="none")
    assert resp_body["tools"][0]["name"] == "read_file"
    assert resp_body["tool_choice"] == "none"
    assert "tool_choice" not in responses.request(
        "prism", conv, tools=[], tool_choice="none",
    )

    chat_body = chat_completions.request(
        "m", conv, tools=[TOOL], tool_choice="none",
    )
    assert chat_body["tools"] == [TOOL]
    assert chat_body["tool_choice"] == "none"
    assert "tool_choice" not in chat_completions.request(
        "m", conv, tools=[], tool_choice="none",
    )

    google_body = google_interactions.request(
        "aurora", conv, tools=[TOOL], tool_choice="none",
    )
    assert google_body["tools"][0]["name"] == "read_file"
    assert google_body["generation_config"]["tool_choice"] == "none"
    google_no_tools = google_interactions.request(
        "aurora", conv, tools=[], tool_choice="none",
    )
    assert "tool_choice" not in google_no_tools.get("generation_config", {})


@pytest.mark.parametrize("item", [
    ResponseFunctionWebSearch(
        id="ws_1", type="web_search_call", status="completed",
        action={"type": "search", "query": "python 3.14t"},
    ),
    {
        "id": "ci_1", "type": "code_interpreter_call", "status": "completed",
        "container_id": "cntr_1", "code": "print(6 * 7)",
        "outputs": [{"type": "logs", "logs": "42\n"}],
    },
    {
        "id": "ig_1", "type": "image_generation_call", "status": "completed",
        "result": "iVBORw0KGgo=",
    },
    {
        "id": "fs_1", "type": "file_search_call", "status": "completed",
        "queries": ["changelog"], "results": [],
    },
    McpCall(
        id="mcp_1", type="mcp_call", status="completed",
        server_label="docs", name="lookup", arguments='{"q":"api"}', output="ok",
    ),
    {
        "id": "ml_1", "type": "mcp_list_tools",
        "server_label": "docs", "tools": [{"name": "lookup", "input_schema": {}}],
    },
    ResponseToolSearchCall(
        id="ts_srv", type="tool_search_call", call_id="call_ts_srv",
        execution="server", status="completed", arguments={"query": "files"},
    ),
    {
        "id": "tso_srv", "type": "tool_search_output", "call_id": "call_ts_srv",
        "execution": "server", "status": "completed", "tools": [],
    },
    {"id": "uc_1", "type": "url_context_call", "status": "completed"},
    {
        "id": "ucr_1", "type": "url_context_result", "status": "completed",
        "output": "ok",
    },
    {"id": "ce_1", "type": "code_execution_call", "status": "completed"},
    {"id": "cer_1", "type": "code_execution_result", "status": "completed"},
])
def test_responses_completed_hosted_items_fold_as_non_executable_entries(item):
    draft = Draft()
    assert responses.remember_item(draft, 0, item, done=True)
    draft.finish_reason = "stop"
    reply = Reply(draft, route="r-openai")
    entries.ensure_executable(reply.entry)
    assert reply.tool_calls == ()

    hosted = list(entries.matching(reply.entry, "hosted_output", include_private=False))
    assert len(hosted) == 1
    assert hosted[0].type == "model/hosted_output"
    assert hosted[0].get("execution") == "server"
    assert hosted[0].get("status") == "completed"
    assert not entries.has(hosted[0], "executable")
    assert not entries.has(hosted[0], "tool_call")

    cont = list(entries.matching(reply.entry, "private_continuation"))
    assert len(cont) == 1
    assert cont[0].get("kind") == "response_item"
    assert cont[0].get("route") == "r-openai"

    # Public projection keeps hosted_output metadata and omits private continuation.
    pub = entries.public(reply.entry)
    assert [child["type"] for child in pub["entries"]] == ["model/hosted_output"]


def test_responses_dedup_added_done_and_terminal_response_output():
    ws_added = {"id": "ws_dedup", "type": "web_search_call", "status": "in_progress"}
    ws_done = {
        "id": "ws_dedup", "type": "web_search_call", "status": "completed",
        "action": {"type": "search", "query": "zero agent"},
    }
    ts_done = {
        "id": "ts_dedup", "type": "tool_search_call", "call_id": "call_ts",
        "execution": "server", "status": "completed", "arguments": {"q": "read"},
    }

    draft = Draft()
    # Streamed added -> progress -> done -> terminal response repeating items
    # (including a shifted index in response.completed.output for ts_dedup).
    assert responses.fold(draft, SimpleNamespace(
        type="response.output_item.added", output_index=0, item=ws_added,
    ))
    assert responses.fold(draft, SimpleNamespace(
        type="response.web_search_call.searching", output_index=0,
    ))
    assert responses.fold(draft, SimpleNamespace(
        type="response.output_item.done", output_index=0, item=ws_done,
    ))
    assert responses.fold(draft, SimpleNamespace(
        type="response.output_item.done", output_index=2, item=ts_done,
    ))
    assert responses.fold(draft, SimpleNamespace(
        type="response.output_text.delta", delta="Found it.",
    ))
    assert responses.fold(draft, SimpleNamespace(
        type="response.completed",
        response=SimpleNamespace(
            output=[ws_done, ts_done],
            usage=SimpleNamespace(
                input_tokens=10, output_tokens=5,
                input_tokens_details=SimpleNamespace(cached_tokens=0),
            ),
        ),
    ))
    reply = Reply(draft, route="r-openai")
    entries.ensure_executable(reply.entry)

    hosted = list(entries.matching(reply.entry, "hosted_output", include_private=False))
    assert [node.get("item_id") for node in hosted] == ["ws_dedup", "ts_dedup"]
    cont = [
        node for node in entries.matching(reply.entry, "private_continuation")
        if node.get("kind") == "response_item"
    ]
    assert [node.get("item")["id"] for node in cont] == ["ws_dedup", "ts_dedup"]


def test_responses_incomplete_hosted_item_at_terminal_fails_closed_zero_retries():
    calls = {"n": 0}

    def handle(path, body, idx):
        calls["n"] += 1
        return 200, "text/event-stream", _sse_frames([
            {
                "type": "response.output_item.added",
                "output_index": 0,
                "item": {
                    "id": "ws_stuck", "type": "web_search_call",
                    "status": "in_progress",
                },
            },
            {
                "type": "response.completed",
                "response": {
                    "status": "completed",
                    "usage": {"input_tokens": 10, "output_tokens": 2},
                },
            },
        ])

    with _LoopbackHTTP(handle) as srv:
        with OpenAI(base_url=srv.url, api_key="test", max_retries=0) as client:
            with pytest.raises(UnsupportedExecutionCondition, match="web_search_call"):
                complete(responses, client, "prism", _talk(), silence=5)
    assert calls["n"] == 1


@pytest.mark.parametrize(("label", "pending_item", "match"), [
    (
        "shell_call_default_env",
        ResponseFunctionShellToolCall(
            id="sh_1", type="shell_call", call_id="call_sh_1",
            status="completed", action={"commands": ["echo nope"]},
        ).model_dump(mode="json"),
        "shell_call",
    ),
    (
        "shell_call_local_env",
        ResponseFunctionShellToolCall(
            id="sh_2", type="shell_call", call_id="call_sh_2",
            status="completed", environment={"type": "local"},
            action={"commands": ["echo nope"]},
        ).model_dump(mode="json"),
        "shell_call",
    ),
    (
        "local_shell_call",
        {
            "id": "lsh_1", "type": "local_shell_call", "call_id": "call_lsh_1",
            "status": "completed", "action": {"type": "exec", "command": ["ls"]},
        },
        "local_shell_call",
    ),
    (
        "tool_search_call_client",
        ResponseToolSearchCall(
            id="ts_cli", type="tool_search_call", call_id="call_ts_cli",
            execution="client", status="completed", arguments={"query": "bash"},
        ).model_dump(mode="json"),
        "tool_search_call.*execution=client",
    ),
    (
        "mcp_approval_request",
        McpApprovalRequest(
            id="mcpr_1", type="mcp_approval_request",
            server_label="prod", name="deploy", arguments="{}",
        ).model_dump(mode="json"),
        "mcp_approval_request",
    ),
    (
        "mcp_call_incomplete",
        {
            "id": "mcp_2", "type": "mcp_call", "status": "in_progress",
            "server_label": "prod", "name": "deploy", "arguments": "{}",
        },
        "mcp_call",
    ),
])
def test_pending_client_obligations_fail_closed_before_local_sibling_with_zero_retries(
    monkeypatch, tmp_path, label, pending_item, match,
):
    ws = tmp_path / "ws"
    ws.mkdir()
    calls = {"n": 0}

    def handle(path, body, idx):
        calls["n"] += 1
        return 200, "text/event-stream", _sse_frames([
            # A valid completed hosted output + pending client obligation + local write.
            {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": {
                    "id": "ws_ok", "type": "web_search_call", "status": "completed",
                },
            },
            {
                "type": "response.output_item.done",
                "output_index": 1,
                "item": pending_item,
            },
            {
                "type": "response.output_item.done",
                "output_index": 2,
                "item": {
                    "id": "fc_sibling", "type": "function_call",
                    "call_id": "call_write_never", "name": "write_file",
                    "arguments": json.dumps(
                        {"path": f"{label}.txt", "text": "must not run"}
                    ),
                },
            },
            {
                "type": "response.completed",
                "response": {
                    "status": "completed",
                    "usage": {"input_tokens": 20, "output_tokens": 10},
                },
            },
        ])

    with _LoopbackHTTP(handle) as srv:
        server = servers.ModelServer(
            "openai",
            {"url": srv.url, "api": "responses", "key": "none",
             "models": {"prism": {"context_window": 128_000}}},
            "prism",
            refresh=False,
        )
        session = _loopback_session(
            monkeypatch, server, "prism",
            tmp_path / f"{label}.jsonl", ws,
            limits={"model_retries": 3, "model_retry_seconds": 0.01},
        )
        outcome = session.run_turn("Do the work")
    assert outcome == "model_error"
    # Fail-closed: zero retries despite model_retries=3.
    assert calls["n"] == 1
    # Whole-reply validation prevented the local sibling write from ever running.
    assert not (ws / f"{label}.txt").exists()
    turn_end = [
        r.entry for r in session.log.records()
        if entries.has(r.entry, "turn_end")
    ][-1]
    assert "UnsupportedExecutionCondition" in (turn_end.get("detail") or "")
    assert turn_end.get("model_failure", {}).get("next_action") == "stop"


def test_mixed_server_hosted_and_local_sibling_runs_and_replays_cleanly(
    monkeypatch, tmp_path,
):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "note.txt").write_text("HELLO_HOSTED\n")
    turn_bodies = []

    def handle(path, body, idx):
        turn_bodies.append(body)
        if idx == 0:
            return 200, "text/event-stream", _sse_frames([
                {
                    "type": "response.output_item.added",
                    "output_index": 0,
                    "item": {
                        "id": "ws_1", "type": "web_search_call",
                        "status": "in_progress",
                    },
                },
                {
                    "type": "response.output_item.done",
                    "output_index": 0,
                    "item": {
                        "id": "ws_1", "type": "web_search_call",
                        "status": "completed",
                        "action": {"type": "search", "query": "note.txt"},
                    },
                },
                {
                    "type": "response.output_item.done",
                    "output_index": 1,
                    "item": {
                        "id": "ts_1", "type": "tool_search_call",
                        "call_id": "call_ts_1", "execution": "server",
                        "status": "completed", "arguments": {"query": "read"},
                    },
                },
                {
                    "type": "response.output_item.done",
                    "output_index": 2,
                    "item": {
                        "id": "fc_read", "type": "function_call",
                        "call_id": "call_read_1", "name": "read_file",
                        "arguments": json.dumps({"path": "note.txt"}),
                    },
                },
                {
                    "type": "response.completed",
                    "response": {
                        "status": "completed",
                        "output": [
                            {
                                "id": "ws_1", "type": "web_search_call",
                                "status": "completed",
                                "action": {"type": "search", "query": "note.txt"},
                            },
                            {
                                "id": "ts_1", "type": "tool_search_call",
                                "call_id": "call_ts_1", "execution": "server",
                                "status": "completed", "arguments": {"query": "read"},
                            },
                        ],
                        "usage": {"input_tokens": 30, "output_tokens": 12},
                    },
                },
            ])
        return 200, "text/event-stream", _sse_frames([
            {"type": "response.output_text.delta", "delta": "Read HELLO_HOSTED."},
            {
                "type": "response.completed",
                "response": {
                    "status": "completed",
                    "usage": {"input_tokens": 50, "output_tokens": 6},
                },
            },
        ])

    with _LoopbackHTTP(handle) as srv:
        server = servers.ModelServer(
            "openai",
            {"url": srv.url, "api": "responses", "key": "none",
             "models": {"prism": {"context_window": 128_000}}},
            "prism",
            refresh=False,
        )
        session = _loopback_session(
            monkeypatch, server, "prism", tmp_path / "mixed.jsonl", ws,
        )
        assert session.run_turn("Read note.txt") == "answered"

    assert len(turn_bodies) == 2
    replayed_input = turn_bodies[1]["input"]
    # Native hosted items replayed on same route without duplicate text passages.
    ws_items = [
        item for item in replayed_input if item.get("type") == "web_search_call"
    ]
    ts_items = [
        item for item in replayed_input if item.get("type") == "tool_search_call"
    ]
    assert len(ws_items) == 1
    assert len(ts_items) == 1
    assert not any(
        item.get("type") == "message"
        and "[Hosted " in str(item.get("content", ""))
        for item in replayed_input
    )
    # Cross-route replay strips private provider items and projects portable summaries.
    conv = replay_log.replay(session.log.branch())
    other_route_req = responses.request("prism", conv, route="different-route")
    assert not any(
        item.get("type") in ("web_search_call", "tool_search_call")
        for item in other_route_req["input"]
    )
    assert any(
        item.get("type") == "message"
        and "[Hosted web_search_call:" in str(item.get("content", ""))
        for item in other_route_req["input"]
    )


def test_hosted_only_and_media_only_replies_are_not_empty_and_replay(paths, tmp_path, discovered):
    ws = tmp_path / "ws"
    ws.mkdir()
    turn_bodies = []

    def handle(request):
        assert request.url.path == "/v1/responses"
        turn_bodies.append(json.loads(request.content))
        if len(turn_bodies) == 1:
            # Hosted-only reply: completed image_generation_call, zero text, zero calls.
            events = [
                {
                    "type": "response.output_item.done",
                    "output_index": 0,
                    "item": {
                        "id": "ig_only", "type": "image_generation_call",
                        "status": "completed", "result": "iVBORw0KGgo=",
                    },
                },
                {
                    "type": "response.completed",
                    "response": {
                        "status": "completed",
                        "usage": {"input_tokens": 15, "output_tokens": 10},
                    },
                },
            ]
        else:
            events = [
                {"type": "response.output_text.delta", "delta": "Here is the follow-up."},
                {
                    "type": "response.completed",
                    "response": {
                        "status": "completed",
                        "usage": {"input_tokens": 25, "output_tokens": 6},
                    },
                },
            ]
        return httpx2.Response(200, text=_sse_frames(events), headers={"Content-Type": "text/event-stream"})

    sid = "hosted_only"
    info = {"model": "openai/prism", "workspace": str(ws), "mode": "full"}
    with httpx2.Client(transport=httpx2.MockTransport(handle)) as http, OpenAI(
        api_key="fixture", base_url="https://hosted-image.example.test/v1", http_client=http,
    ) as client:
        session = assembly.server_session(paths, sid, info, client=client)
        assert session.run_turn("Generate an image") == "answered"
        assistant_records = [
            r.entry for r in session.log.records()
            if entries.has(r.entry, "assistant_reply")
        ]
        assert len(assistant_records) == 1
        assert not assistant_records[0].get("empty")
        assert not any(
            entries.has(r.entry, "note") and r.entry.get("kind") == "empty"
            for r in session.log.records()
        )
        private, = entries.matching(assistant_records[0], "private_continuation")
        assert private.get("attachment_id") and "result" not in private.get("item")
        session = assembly.server_session(paths, sid, info, client=client)
        assert session.run_turn("Describe it") == "answered"

    assert len(turn_bodies) == 2
    assert any(
        item.get("type") == "image_generation_call" and item.get("id") == "ig_only"
        and item["result"] == "iVBORw0KGgo="
        for item in turn_bodies[1]["input"]
    )

    # Media-only reply with an attachments/file child stays non-empty in replay.
    attachment = entries.Entry(
        "attachments/file",
        fields={"id": "att_1", "media_type": "image/png", "name": "plot.png"},
    )
    media_reply_entry = entries.make(
        "assistant_reply", id="reply-media", origin="model",
        created_at="2026-11-24T09:00:00-05:00",
        fields={"empty": True},
        entries=(attachment,),
    )
    assert replay_log.reply_has_output(media_reply_entry)
    rec = replay_log.LogRecord(seq=2, entry=media_reply_entry)
    assert replay_log.model_entry(rec) is media_reply_entry

    # Step.read_reply also keeps reasoning-only replies empty.
    reasoning_draft = Draft()
    reasoning_draft.reasoning = "Just thinking."
    reasoning_draft.finish_reason = "stop"
    step = Step(Turn(None, "q"), 1)
    step.reply = Reply(reasoning_draft, route="r")
    step.read_reply()
    assert step.empty is True


def test_google_interactions_hosted_steps_dedup_replay_and_fail_closed(
    monkeypatch, tmp_path,
):
    ws = tmp_path / "ws"
    ws.mkdir()
    bodies = []

    def handle(path, body, idx):
        bodies.append(body)
        if idx == 0:
            # Hosted google_search + code_execution + url_context steps repeated in
            # terminal interaction.steps, with zero text (hosted-only reply).
            gs_call = {
                "type": "google_search_call", "id": "gs_1",
                "arguments": {"queries": ["zero agent"]},
            }
            gs_res = {
                "type": "google_search_result", "call_id": "gs_1",
                "result": [{"url": "https://example.test", "title": "Example"}],
            }
            ce_call = {
                "type": "code_execution_call", "id": "ce_1",
                "arguments": {"language": "PYTHON", "code": "print(42)"},
            }
            ce_res = {
                "type": "code_execution_result", "call_id": "ce_1",
                "result": "42\n", "is_error": False,
            }
            uc_call = {
                "type": "url_context_call", "id": "uc_1",
                "arguments": {"urls": ["https://example.test"]},
            }
            uc_res = {
                "type": "url_context_result", "call_id": "uc_1",
                "result": [{"url": "https://example.test", "status": "ok"}],
            }
            step_list = [gs_call, gs_res, ce_call, ce_res, uc_call, uc_res]
            frames = []
            for step_idx, step_obj in enumerate(step_list):
                frames.append((
                    "step.start",
                    {"event_type": "step.start", "index": step_idx, "step": step_obj},
                ))
                frames.append((
                    "step.stop",
                    {"event_type": "step.stop", "index": step_idx},
                ))
            frames.append(("interaction.completed", {
                "event_type": "interaction.completed",
                "interaction": {
                    "status": "completed",
                    "steps": step_list,
                    "usage": {
                        "total_input_tokens": 20, "total_cached_tokens": 0,
                        "total_output_tokens": 10, "total_thought_tokens": 0,
                    },
                },
            }))
            return 200, "text/event-stream", _google_sse(frames)
        if idx == 1:
            return 200, "text/event-stream", _google_sse([
                ("step.start", {
                    "event_type": "step.start", "index": 0,
                    "step": {"type": "model_output", "content": []},
                }),
                ("step.delta", {
                    "event_type": "step.delta", "index": 0,
                    "delta": {"type": "text", "text": "Done."},
                }),
                ("step.stop", {"event_type": "step.stop", "index": 0}),
                ("interaction.completed", {
                    "event_type": "interaction.completed",
                    "interaction": {
                        "status": "completed",
                        "usage": {
                            "total_input_tokens": 30, "total_cached_tokens": 0,
                            "total_output_tokens": 4, "total_thought_tokens": 0,
                        },
                    },
                }),
            ])
        # Third call: pending client obligation + local write fails closed (0 retries).
        return 200, "text/event-stream", _google_sse([
            ("step.start", {
                "event_type": "step.start", "index": 0,
                "step": {
                    "type": "tool_search_call", "id": "ts_g",
                    "execution": "client", "status": "completed",
                },
            }),
            ("step.start", {
                "event_type": "step.start", "index": 1,
                "step": {
                    "type": "function_call", "id": "call_write_g",
                    "name": "write_file",
                    "arguments": {"path": "never_google.txt", "text": "nope"},
                },
            }),
            ("interaction.completed", {
                "event_type": "interaction.completed",
                "interaction": {
                    "status": "requires_action",
                    "usage": {
                        "total_input_tokens": 40, "total_cached_tokens": 0,
                        "total_output_tokens": 8, "total_thought_tokens": 0,
                    },
                },
            }),
        ])

    with _LoopbackHTTP(handle) as srv:
        server = servers.ModelServer(
            "google",
            {"url": srv.url, "api": "google_interactions", "key": "none",
             "models": {"aurora": {"context_window": 128_000}}},
            "aurora",
            refresh=False,
        )
        session = _loopback_session(
            monkeypatch, server, "aurora",
            tmp_path / "google_hosted.jsonl", ws,
            limits={"model_retries": 3, "model_retry_seconds": 0.01},
        )
        assert session.run_turn("Run search and code") == "answered"
        assistant = [
            r.entry for r in session.log.records()
            if entries.has(r.entry, "assistant_reply")
        ][0]
        assert not assistant.get("empty")
        hosted = list(entries.matching(
            assistant, "hosted_output", include_private=False,
        ))
        # Deduplicated: 6 hosted steps despite terminal interaction.steps repeat.
        assert [node.get("kind") for node in hosted] == [
            "google_search_call",
            "google_search_result",
            "code_execution_call",
            "code_execution_result",
            "url_context_call",
            "url_context_result",
        ]

        assert session.run_turn("Continue") == "answered"
        replayed_types = [step.get("type") for step in bodies[1]["input"]]
        assert "google_search_call" in replayed_types
        assert "code_execution_result" in replayed_types
        assert "url_context_result" in replayed_types

        assert session.run_turn("Trigger client obligation") == "model_error"
    assert len(bodies) == 3
    assert not (ws / "never_google.txt").exists()


def test_fake_server_rejects_shell_call_as_unsupported_execution_condition():
    def server_reply(handler, body):
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream")
        handler.end_headers()
        count = iter(range(10))
        handler.typed("response.output_item.done", count, output_index=0, item={
            "type": "shell_call", "id": "sh_x", "call_id": "call_sh_x",
            "status": "completed", "action": {"commands": ["uname -a"]},
        })
        handler.typed("response.completed", count, response={
            "id": "response", "object": "response", "model": body["model"],
            "created_at": 0, "status": "completed", "output": [],
            "tool_choice": "auto", "tools": [], "parallel_tool_calls": True,
        })
        return True

    with FakeServer(answer_model=server_reply) as server:
        with OpenAI(base_url=server.url, api_key="test", max_retries=0) as client:
            with pytest.raises(UnsupportedExecutionCondition, match="shell_call"):
                complete(responses, client, "small", _talk(), silence=5)


def test_cross_route_hosted_output_replay_preserves_valid_roles_and_ordering():
    from components.model.apis import chat_completions, google_interactions
    from dev.tests.core.test_entries import assert_chat_roles

    ts = "2026-11-24T09:00:00-05:00"
    user = entries.make(
        "user_message", id="u1", origin="user", created_at=ts,
        fields={"text": "Find docs"},
    )
    hosted = entries.make(
        "hosted_output",
        fields={
            "kind": "web_search_call", "execution": "server",
            "status": "completed", "summary": "query='zero'",
        },
    )
    text_node = entries.make("text", fields={"text": "Done."})
    call = entries.make(
        "tool_call", id="c1",
        fields={"call_id": "c1", "name": "read_file", "arguments": '{"path":"a"}'},
    )
    tool_res = entries.make(
        "tool_result", id="t1", origin="tool", created_at=ts,
        links=(entries.Link("answers", "c1"),),
        fields={"call": "c1", "tool": "read_file", "result": "ok"},
    )
    user2 = entries.make(
        "user_message", id="u2", origin="user", created_at=ts,
        fields={"text": "Next"},
    )

    # 1. Hosted-only reply -> single non-empty assistant message (no empty/dup).
    hosted_only = entries.make(
        "assistant_reply", id="a1", origin="model", created_at=ts,
        entries=(hosted,),
    )
    chat1 = chat_completions.messages([user, hosted_only, user2], route="r-other")
    assert_chat_roles(chat1)
    assert [m["role"] for m in chat1] == ["user", "assistant", "user"]
    assert "query='zero'" in chat1[1]["content"]

    # 2. Text + hosted reply -> single combined assistant message.
    text_hosted = entries.make(
        "assistant_reply", id="a2", origin="model", created_at=ts,
        entries=(hosted, text_node),
    )
    chat2 = chat_completions.messages([user, text_hosted, user2], route="r-other")
    assert_chat_roles(chat2)
    assert [m["role"] for m in chat2] == ["user", "assistant", "user"]
    assert "Done." in chat2[1]["content"]
    assert "query='zero'" in chat2[1]["content"]

    # 3. Hosted + tool_call reply -> hosted summary precedes tool results on all APIs.
    hosted_call = entries.make(
        "assistant_reply", id="a3", origin="model", created_at=ts,
        entries=(hosted, call),
    )
    chat3 = chat_completions.messages(
        [user, hosted_call, tool_res, user2], route="r-other",
    )
    assert_chat_roles(chat3)
    assert [m["role"] for m in chat3] == ["user", "assistant", "tool", "user"]
    assert "query='zero'" in chat3[1]["content"]
    assert len(chat3[1]["tool_calls"]) == 1

    _, resp_items = responses.items(
        [user, hosted_call, tool_res, user2], route="r-other",
    )
    hosted_idx = next(
        i for i, it in enumerate(resp_items)
        if it.get("role") == "assistant"
        and "query='zero'" in str(it.get("content", ""))
    )
    output_idx = next(
        i for i, it in enumerate(resp_items)
        if it.get("type") == "function_call_output"
    )
    assert hosted_idx < output_idx

    _, gi_steps = google_interactions.input_steps(
        [user, hosted_call, tool_res, user2], route="r-other",
    )
    gi_hosted_idx = next(
        i for i, st in enumerate(gi_steps)
        if st.get("type") == "model_output"
        and "query='zero'" in str(st.get("content", ""))
    )
    gi_result_idx = next(
        i for i, st in enumerate(gi_steps)
        if st.get("type") == "function_result"
    )
    assert gi_hosted_idx < gi_result_idx


def test_responses_search_converts_unsupported_execution_condition_to_search_error():
    from components.model.apis.search import SearchError

    def server_reply(handler, body):
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream")
        handler.end_headers()
        count = iter(range(10))
        handler.typed("response.output_item.done", count, output_index=0, item={
            "type": "shell_call", "id": "sh_search", "call_id": "call_sh_s",
            "status": "completed", "action": {"commands": ["id"]},
        })
        handler.typed("response.completed", count, response={
            "id": "response", "object": "response", "model": body["model"],
            "created_at": 0, "status": "completed", "output": [],
            "tool_choice": "auto", "tools": [], "parallel_tool_calls": True,
        })
        return True

    key = "synthetic-search-key"
    with FakeServer(answer_model=server_reply, key=key) as server:
        paths.models_file().write_text(
            f'[search_fixture]\nurl = "{server.url}"\n'
            'search_api = "responses_search"\nsearch_model = "prism-small"\n'
        )
        connect.set_key("search_fixture", key)
        service = servers.utility_services("search")["search_fixture"]
        with pytest.raises(SearchError, match="did not complete"):
            responses.ResponsesSearch.search(
                service, "zero", 5, 5, None, lambda: None,
            )
