"""Offline native API adapter, built-in server, and caller compatibility tests."""

import copy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Event, Lock, Thread
import traceback
from types import SimpleNamespace

import pytest

import assembly
from components.context import compaction
from core import entries, llm, replay
from dev.stress import probes
from components.model import connect, directory, features
from components.model import retry, servers
from components.model.apis import (
    APIS, chat_completions, deepseek_search, moonshot_search,
)
from components.model.apis import responses
import paths
from components.permissions.consent import Consent
from sessions.log import Log


KEY = "sk-test-secret-0123456789"
READ_SERVER_VERSION = directory.read_server_version


def _sse_bytes(events):
    chunks = []
    for event in events:
        if isinstance(event, str):
            chunks.append(f"data: {event}\n\n".encode())
        else:
            name = event.get("type")
            head = f"event: {name}\n" if name else ""
            data = json.dumps(event, ensure_ascii=False)
            chunks.append(f"{head}data: {data}\n\n".encode())
    return b"".join(chunks)


def sse_reply(events, status=200):
    return status, "text/event-stream; charset=utf-8", _sse_bytes(events)


def json_reply(payload, status=200):
    body = json.dumps(payload, ensure_ascii=False).encode()
    return status, "application/json", body


class LoopbackServer:
    """Thread-safe loopback HTTP server that surfaces handler assertions."""

    def __init__(self, handler_fn):
        self.handler_fn = handler_fn
        self.requests = []
        self.errors = []
        self._lock = Lock()
        self._server = None
        self._thread = None

    @property
    def url(self):
        host, port = self._server.server_address
        return f"http://{host}:{port}"

    def assert_ok(self):
        with self._lock:
            found = list(self.errors)
        if found:
            formatted = "\n\n".join(
                f"{method} {path}:\n{trace}" for method, path, trace in found
            )
            raise AssertionError(f"Loopback handler assertions failed:\n{formatted}")

    def __enter__(self):
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):
                return

            def _dispatch(self, method):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                body = None
                if raw:
                    try:
                        body = json.loads(raw.decode("utf-8"))
                    except ValueError:
                        body = raw.decode("utf-8", errors="replace")
                record = SimpleNamespace(
                    method=method,
                    path=self.path,
                    headers=dict(self.headers.items()),
                    body=body,
                )
                with outer._lock:
                    outer.requests.append(record)
                    idx = len(outer.requests) - 1
                try:
                    status, ctype, data = outer.handler_fn(record, idx)
                except BaseException:
                    with outer._lock:
                        outer.errors.append(
                            (method, self.path, traceback.format_exc())
                        )
                    status, ctype, data = json_reply(
                        {"error": {"message": "handler assertion failed"}}, status=500
                    )
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                self._dispatch("GET")

            def do_POST(self):
                self._dispatch("POST")

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)
        if exc_type is None:
            self.assert_ok()


class _RecordingControl:
    def __init__(self):
        self.stop = Event()
        self.deltas = []

    def check(self):
        return None

    def steers(self):
        return ()

    def draft(self, step_no, draft):
        self.deltas.append((step_no, draft.reasoning, draft.content))

    def write_ask(self, write):
        return write()


def _common_aux(req, models=("prism",)):
    if req.path.endswith("/models"):
        return json_reply({"data": [{"id": m} for m in models]})
    if req.path.endswith("/tokenize"):
        return json_reply({}, status=404)
    return None


def _clear_model_caches():
    servers.CACHE.clear()
    directory._listings.clear()
    directory._server_versions.clear()
    features.CACHE.clear()


def _conv(text):
    return (
        entries.root("system_prompt", "system", text="sys"),
        entries.root("text", "user", text=text),
    )


def _patch_catalog(monkeypatch, updates, *, models_toml=None):
    _clear_model_caches()
    base = copy.deepcopy(servers.catalog())
    for name, fields in updates.items():
        merged = {**base.get(name, {}), "context_window": 128_000, **fields}
        if name == "openai":
            merged["models"] = {
                "special-search-api": {"reply_api": "chat_completions"},
                "prism": {"chat_tool_efforts": []},
            }
            merged["search_model"] = "prism-small"
        if name == "kimi":
            merged["models"] = {
                model: {"reply_api": "chat_completions", "thinking_toggle": True,
                        "chat_thinking_field": "thinking"}
                for model in ("lunar", "lunar-code")
            }
            merged["search_model"] = "lunar"
        if name == "qwen":
            merged["chat_thinking_field"] = "enable_thinking"
            merged["thinking_toggle"] = True
        merged.pop("_env_key", None)
        base[name] = merged
    monkeypatch.setitem(servers.CACHE, "shipped", base)
    servers.CACHE.pop("tables", None)
    for name, fields in updates.items():
        env_name = base[name].get("key_env")
        if env_name:
            monkeypatch.setenv(env_name, fields.get("_env_key", KEY))
    if models_toml is not None:
        mfile = paths.models_file()
        mfile.parent.mkdir(parents=True, exist_ok=True)
        mfile.write_text(models_toml, encoding="utf-8")


def _make_session(model_name, tmp_path, *, effort="high", log=None, ws=None,
                  limits=None):
    workspace = ws or (tmp_path / "workspace")
    workspace.mkdir(parents=True, exist_ok=True)
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    return assembly.make_session(
        model_name,
        folder=sessions_dir,
        workspace=workspace,
        mode="full",
        thinking_effort=effort,
        log=log,
        limits=limits,
    )


@pytest.fixture(autouse=True)
def _reset_caches():
    _clear_model_caches()
    yield
    _clear_model_caches()


def test_native_callers_for_consent_compaction_connect_and_features(
    monkeypatch, tmp_path
):
    consent_out = json.dumps({"yes": True, "choice": "yes", "reason": "Confirmed."})
    colour_out = json.dumps({"colour": "blue"})
    seen_openai_bodies = []

    def handle_openai(req, idx):
        aux = _common_aux(req, models=("prism", "prism-unlisted"))
        if aux is not None:
            return aux
        assert req.path == "/v1/responses"
        body = req.body
        seen_openai_bodies.append(body)
        assert body["store"] is False
        # OpenAI never accepts temperature=0 on any caller.
        assert "temperature" not in body
        text = json.dumps(body)
        if body["model"] == "prism-unlisted":
            reasoning = body.get("reasoning") or {}
            if body.get("text"):
                assert "summary" not in reasoning
                return sse_reply([
                    {"type": "response.output_text.delta", "delta": colour_out},
                    {"type": "response.completed", "response": {"status": "completed"}},
                ])
            if reasoning.get("effort") == "high":
                assert reasoning == {"effort": "high", "summary": "auto"}
                return sse_reply([
                    {
                        "type": "response.reasoning_summary_text.delta",
                        "delta": "Computing 23 * 17.",
                    },
                    {"type": "response.output_text.delta", "delta": "391"},
                    {"type": "response.completed", "response": {"status": "completed"}},
                ])
            if reasoning.get("effort") == "none":
                assert "summary" not in reasoning
                return sse_reply([
                    {"type": "response.output_text.delta", "delta": "391"},
                    {"type": "response.completed", "response": {"status": "completed"}},
                ])
            return sse_reply([
                {"type": "response.output_text.delta", "delta": "ok"},
                {"type": "response.completed", "response": {"status": "completed"}},
            ])
        if "question the user saw" in text:
            assert "include" not in body
            return sse_reply([
                {"type": "response.output_text.delta", "delta": consent_out},
                {
                    "type": "response.completed",
                    "response": {
                        "status": "completed",
                        "usage": {"input_tokens": 5, "output_tokens": 3},
                    },
                },
            ])
        if "credential labels" in text:
            assert body["include"] == ["reasoning.encrypted_content"]
            return sse_reply([
                {"type": "response.output_text.delta", "delta": '["alpha"]'},
                {
                    "type": "response.completed",
                    "response": {
                        "status": "completed",
                        "usage": {"input_tokens": 4, "output_tokens": 2},
                    },
                },
            ])
        if any('<notice from="compaction">' in str(item) for item in body.get("input", ())):
            assert body["include"] == ["reasoning.encrypted_content"]
            assert body["reasoning"] == {"effort": "high", "summary": "auto"}
            assert body["tools"]
            assert body["tool_choice"] == "none"
            return sse_reply([
                {"type": "response.output_text.delta", "delta": "Compact summary."},
                {
                    "type": "response.completed",
                    "response": {
                        "status": "completed",
                        "usage": {"input_tokens": 8, "output_tokens": 3},
                    },
                },
            ])
        if body.get("max_output_tokens") == responses.MIN_OUTPUT_TOKENS:
            return sse_reply([
                {"type": "response.output_text.delta", "delta": "OK"},
                {"type": "response.completed", "response": {"status": "completed"}},
            ])
        return sse_reply([
            {"type": "response.output_text.delta", "delta": "Hello from native."},
            {
                "type": "response.completed",
                "response": {
                    "status": "completed",
                    "usage": {
                        "input_tokens": 10,
                        "input_tokens_details": {"cached_tokens": 2},
                        "output_tokens": 5,
                    },
                },
            },
        ])

    def handle_zero_temp_refused(req, idx):
        aux = _common_aux(req, models=("lunar", "openai/prism-small"))
        if aux is not None:
            return aux
        assert "temperature" not in req.body
        if req.path == "/v1/chat/completions":
            return sse_reply([
                {
                    "choices": [{
                        "delta": {"content": consent_out},
                        "finish_reason": "stop",
                    }]
                },
                "[DONE]",
            ])
        assert req.path == "/v1/responses"
        return sse_reply([
            {"type": "response.output_text.delta", "delta": consent_out},
            {"type": "response.completed", "response": {"status": "completed"}},
        ])

    def handle_deepseek_zero_temp(req, idx):
        aux = _common_aux(req, models=("swift",))
        if aux is not None:
            return aux
        assert req.path == "/responses"
        assert req.body["temperature"] == 0
        assert "summary" not in req.body.get("reasoning", {})
        text = json.dumps(req.body)
        assert "question the user saw" in text
        out = consent_out
        return sse_reply([
            {"type": "response.output_text.delta", "delta": out},
            {"type": "response.completed", "response": {"status": "completed"}},
        ])

    with (
        LoopbackServer(handle_openai) as openai_srv,
        LoopbackServer(handle_zero_temp_refused) as no_temp_srv,
        LoopbackServer(handle_deepseek_zero_temp) as ds_srv,
    ):
        _patch_catalog(
            monkeypatch,
            {
                "openai": {"url": f"{openai_srv.url}/v1"},
                "kimi": {"url": f"{no_temp_srv.url}/v1"},
                "openrouter": {"url": f"{no_temp_srv.url}/v1"},
                "deepseek": {"url": ds_srv.url},
            },
            models_toml=(
                '[openai.models."prism-unlisted"]\n'
                "context_window = 128000\n"
            ),
        )
        model = servers.Model("openai/prism", timeout=10, effort="high")
        assert model.api is responses
        assert model.server.api is responses

        # TimedApi wraps native adapters cleanly for stress probes.
        timed = probes.TimedApi(responses, 0.0)
        timed_reply = llm.complete(
            timed,
            model.client_for(10),
            model.served_name,
            _conv("hi"),
            silence=10,
            route=model.server.history_route,
        )
        assert timed_reply.content == "Hello from native."
        assert (
            timed_reply.prompt_tokens,
            timed_reply.cached_tokens,
            timed_reply.completion_tokens,
        ) == (10, 2, 5)
        timed_chat = probes.TimedApi(chat_completions, 0.0)
        assert timed_chat.alive(
            SimpleNamespace(model_extra={"prompt_progress": {"processed": 10}})
        )
        assert not timed_chat.alive(SimpleNamespace(model_extra={}))
        assert timed_chat.keeps_continuation(model.server) is True

        # Session and compaction through native Responses.
        ws = tmp_path / "ws"
        ws.mkdir()
        session = _make_session("openai/prism", tmp_path, ws=ws)
        assert session.run_turn("hello one") == "answered"
        assert session.run_turn("hello two") == "answered"
        compacted = compaction.compact(
            session,
            "user",
            50_000,
            tmp_path / "cleared",
            limits=assembly.DEFAULT_LIMITS,
        )
        assert replay.boundary_summary(compacted.entry) == "Compact summary."

        # Consent omits temperature on OpenAI, Kimi, and OpenRouter.
        ask = {"tool": "run_command", "command": "ls", "why": "list", "choices": {}}
        assert Consent(model).decide(ask, "yes")["yes"] is True
        kimi_model = servers.Model("kimi/lunar", timeout=10)
        assert Consent(kimi_model).decide(ask, "yes")["yes"] is True
        or_model = servers.Model("openrouter/openai/prism-small", timeout=10)
        assert Consent(or_model).decide(ask, "yes")["yes"] is True
        # Consent sends temperature=0 on DeepSeek.
        ds_model = servers.Model("deepseek/swift", timeout=10)
        assert Consent(ds_model).decide(ask, "yes")["yes"] is True

        # connect.test_call through native Responses.
        assert (
            connect.test_call(
                f"{openai_srv.url}/v1",
                KEY,
                "prism",
                APIS["responses"],
                server="openai",
            )
            is None
        )

        # features.measure on an unlisted OpenAI model passes reasoning.summary.
        unlisted = servers.Model("openai/prism-unlisted", timeout=10)
        measured = features.measure(
            "openai/prism-unlisted",
            unlisted.api,
            unlisted.client_for(10),
            unlisted.served_name,
            timeout=10,
            server=unlisted.server, effort="high",
        )
        assert measured["efforts"]["high"] is True
        assert measured["features"]["strict_json"] is True
        assert seen_openai_bodies


def test_features_measure_sends_chat_thinking_field_on_unlisted_chat_model(
    monkeypatch,
):
    colour_out = json.dumps({"colour": "red"})
    qwen_bodies = []
    or_bodies = []

    def handle_qwen(req, idx):
        aux = _common_aux(req, models=("orchid-unlisted",))
        if aux is not None:
            return aux
        assert req.path == "/v1/chat/completions"
        body = req.body
        qwen_bodies.append(body)
        if body.get("response_format"):
            assert body.get("enable_thinking") is False
            assert "reasoning_effort" not in body
            content = colour_out
            reasoning = None
        elif body.get("enable_thinking") is False:
            assert "reasoning_effort" not in body
            content = "391"
            reasoning = None
        elif body.get("reasoning_effort") == "high":
            content = "391"
            reasoning = "Multiplying 23 by 17."
        else:
            content = "hello"
            reasoning = None
        delta = {"content": content}
        if reasoning is not None:
            delta["reasoning_content"] = reasoning
        return sse_reply([
            {"choices": [{"delta": delta, "finish_reason": "stop"}]},
            "[DONE]",
        ])

    def handle_or(req, idx):
        aux = _common_aux(req, models=("vendor/unlisted-chat",))
        if aux is not None:
            return aux
        assert req.path == "/v1/chat/completions"
        body = req.body
        or_bodies.append(body)
        assert "temperature" not in body
        assert "reasoning_effort" not in body
        if body.get("response_format"):
            assert "reasoning" not in body
            delta = {"content": colour_out}
        elif body.get("reasoning") == {"effort": "none"}:
            delta = {"content": "391"}
        elif body.get("reasoning") == {"effort": "high"}:
            delta = {"content": "391", "reasoning": "Computing."}
        else:
            delta = {"content": "hello"}
        return sse_reply([
            {"choices": [{"delta": delta, "finish_reason": "stop"}]},
            "[DONE]",
        ])

    with LoopbackServer(handle_qwen) as qwen_srv, LoopbackServer(handle_or) as or_srv:
        _patch_catalog(
            monkeypatch,
            {
                "qwen": {
                    "url": f"{qwen_srv.url}/v1",
                    "reply_api": "chat_completions",
                    "chat_thinking_field": "enable_thinking",
                    "thinking_toggle": True,
                },
                "openrouter": {
                    "url": f"{or_srv.url}/v1",
                    "reply_api": "chat_completions",
                },
            },
            models_toml=(
                '[qwen.models."orchid-unlisted"]\n'
                "context_window = 65536\n\n"
                '[openrouter.models."vendor/unlisted-chat"]\n'
                "context_window = 65536\n"
            ),
        )
        m_qwen = servers.Model("qwen/orchid-unlisted", timeout=10)
        assert m_qwen.api is chat_completions
        row_qwen = features.measure(
            "qwen/orchid-unlisted",
            m_qwen.api,
            m_qwen.client_for(10),
            m_qwen.served_name,
            timeout=10,
            server=m_qwen.server, effort="off",
        )
        assert row_qwen["efforts"]["off"] is True
        assert any(b.get("enable_thinking") is False for b in qwen_bodies)

        m_or = servers.Model("openrouter/vendor/unlisted-chat", timeout=10)
        assert m_or.api is chat_completions
        row_or = features.measure(
            "openrouter/vendor/unlisted-chat",
            m_or.api,
            m_or.client_for(10),
            m_or.served_name,
            timeout=10,
            server=m_or.server, effort="none",
        )
        assert row_or["efforts"]["none"] is True
        assert any(b.get("reasoning") == {"effort": "none"} for b in or_bodies)


def test_openai_summary_400_no_silent_fallback_and_per_model_override(
    monkeypatch, tmp_path
):
    err_msg = f"organization must be verified to request reasoning.summary ({KEY})"

    def handle_400(req, idx):
        aux = _common_aux(req)
        if aux is not None:
            return aux
        assert req.path == "/v1/responses"
        assert req.body["reasoning"] == {"effort": "high", "summary": "auto"}
        return json_reply(
            {"error": {"code": "unsupported_value", "message": err_msg}},
            status=400,
        )

    with LoopbackServer(handle_400) as srv:
        _patch_catalog(monkeypatch, {"openai": {"url": f"{srv.url}/v1"}})
        session = _make_session("openai/prism", tmp_path / "s400", effort="high")
        assert session.run_turn("hello") == "model_error"
        inference = [r for r in srv.requests if r.path == "/v1/responses"]
        # Zero silent retry or fallback to summary-less request.
        assert len(inference) == 1
        raw_log = session.log.path.read_text(encoding="utf-8")
        assert err_msg in raw_log
        assert "unsupported_value" in raw_log

    # Per-model requests_reasoning_summary = false suppresses summary cleanly.
    def handle_override(req, idx):
        aux = _common_aux(req)
        if aux is not None:
            return aux
        assert req.path == "/v1/responses"
        assert req.body["reasoning"] == {"effort": "high"}
        assert "summary" not in req.body["reasoning"]
        assert req.body["include"] == ["reasoning.encrypted_content"]
        return sse_reply([
            {"type": "response.output_text.delta", "delta": "Override ok."},
            {"type": "response.completed", "response": {"status": "completed"}},
        ])

    with LoopbackServer(handle_override) as srv:
        _patch_catalog(
            monkeypatch,
            {"openai": {"url": f"{srv.url}/v1"}},
            models_toml=(
                '[openai.models."prism"]\n'
                "requests_reasoning_summary = false\n"
            ),
        )
        m = servers.Model("openai/prism", timeout=5, effort="high")
        assert m.server.requests_reasoning_summary is False
        assert m.call(_conv("hi"), []).content == "Override ok."


def test_openai_prism_responses_encrypted_reasoning_restart_and_fail_closed(
    monkeypatch, tmp_path
):
    call_counter = {"n": 0}
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "alpha.txt").write_text("ALPHA_LINE\n")

    def handle(req, idx):
        aux = _common_aux(req)
        if aux is not None:
            return aux
        assert req.path == "/v1/responses", f"unexpected route {req.path}"
        body = req.body
        assert body["model"] == "prism"
        assert body["store"] is False
        assert body["include"] == ["reasoning.encrypted_content"]
        assert body["reasoning"] == {"effort": "high", "summary": "auto"}
        assert any(t.get("name") == "read_file" for t in body.get("tools", []))

        call_counter["n"] += 1
        turn_step = call_counter["n"]

        if turn_step == 1:
            return sse_reply([
                {
                    "type": "response.reasoning_summary_text.delta",
                    "delta": "Reading alpha.txt first.",
                },
                {
                    "type": "response.output_item.added",
                    "output_index": 0,
                    "item": {
                        "id": "rs_1",
                        "type": "reasoning",
                        "encrypted_content": "enc-early-1",
                        "summary": [],
                    },
                },
                {
                    "type": "response.output_item.done",
                    "output_index": 0,
                    "item": {
                        "id": "rs_1",
                        "type": "reasoning",
                        "summary": [{"type": "summary_text", "text": "Reading alpha."}],
                    },
                },
                {
                    "type": "response.output_item.done",
                    "output_index": 1,
                    "item": {
                        "id": "fc_1",
                        "type": "function_call",
                        "call_id": "call_read_1",
                        "name": "read_file",
                        "arguments": json.dumps({"path": "alpha.txt"}),
                    },
                },
                {
                    "type": "response.completed",
                    "response": {
                        "status": "completed",
                        "usage": {
                            "input_tokens": 120,
                            "input_tokens_details": {"cached_tokens": 80},
                            "output_tokens": 25,
                        },
                    },
                },
            ])

        if turn_step == 2:
            # Verify encrypted_content from added event and call_id round-trip.
            inp = body["input"]
            assert any(
                item.get("type") == "reasoning"
                and item.get("encrypted_content") == "enc-early-1"
                for item in inp
            )
            assert any(
                item.get("type") == "function_call"
                and item.get("call_id") == "call_read_1"
                for item in inp
            )
            assert any(
                item.get("type") == "function_call_output"
                and item.get("call_id") == "call_read_1"
                and "ALPHA_LINE" in item.get("output", "")
                for item in inp
            )
            return sse_reply([
                {
                    "type": "response.output_item.added",
                    "output_index": 0,
                    "item": {"id": "rs_2", "type": "reasoning", "summary": []},
                },
                {
                    "type": "response.output_item.done",
                    "output_index": 0,
                    "item": {
                        "id": "rs_2",
                        "type": "reasoning",
                        "encrypted_content": "enc-done-2",
                        "summary": [],
                    },
                },
                {
                    "type": "response.output_text.delta",
                    "delta": "Alpha reads ALPHA_LINE.",
                },
                {
                    "type": "response.completed",
                    "response": {
                        "status": "completed",
                        "usage": {
                            "input_tokens": 200,
                            "input_tokens_details": {"cached_tokens": 100},
                            "output_tokens": 18,
                        },
                    },
                },
            ])

        if turn_step == 3:
            # Turn after disk reload replays prior encrypted reasoning items.
            inp = body["input"]
            enc = [
                item.get("encrypted_content")
                for item in inp
                if item.get("type") == "reasoning"
            ]
            assert "enc-early-1" in enc
            assert "enc-done-2" in enc
            return sse_reply([
                {"type": "response.output_text.delta", "delta": "Reloaded ok."},
                {
                    "type": "response.completed",
                    "response": {
                        "status": "completed",
                        "usage": {"input_tokens": 250, "output_tokens": 10},
                    },
                },
            ])

        if turn_step == 4:
            # Unrecognized computer_call alongside write tool must fail closed.
            return sse_reply([
                {
                    "type": "response.output_item.done",
                    "output_index": 0,
                    "item": {
                        "id": "unk_1",
                        "type": "computer_call",
                        "action": {"type": "wait"},
                    },
                },
                {
                    "type": "response.output_item.done",
                    "output_index": 1,
                    "item": {
                        "id": "fc_bad",
                        "type": "function_call",
                        "call_id": "call_write_never",
                        "name": "write_file",
                        "arguments": json.dumps(
                            {"path": "must_not_exist.txt", "text": "bad"}
                        ),
                    },
                },
                {
                    "type": "response.completed",
                    "response": {
                        "status": "completed",
                        "usage": {"input_tokens": 50, "output_tokens": 5},
                    },
                },
            ])

        if turn_step == 5:
            # Completed web_search_call folds as non-executable hosted_output
            # while a valid local read sibling runs cleanly.
            return sse_reply([
                {
                    "type": "response.output_item.done",
                    "output_index": 0,
                    "item": {
                        "id": "ws_hosted_ok",
                        "type": "web_search_call",
                        "status": "completed",
                    },
                },
                {
                    "type": "response.output_item.done",
                    "output_index": 1,
                    "item": {
                        "id": "fc_read_after_ws",
                        "type": "function_call",
                        "call_id": "call_read_ws",
                        "name": "read_file",
                        "arguments": json.dumps({"path": "alpha.txt"}),
                    },
                },
                {
                    "type": "response.completed",
                    "response": {
                        "status": "completed",
                        "usage": {"input_tokens": 50, "output_tokens": 5},
                    },
                },
            ])

        if turn_step == 6:
            return sse_reply([
                {"type": "response.output_text.delta", "delta": "Hosted search ok."},
                {
                    "type": "response.completed",
                    "response": {
                        "status": "completed",
                        "usage": {"input_tokens": 55, "output_tokens": 5},
                    },
                },
            ])

        # Pending client obligation (mcp_approval_request) fails closed before
        # any local write sibling can execute.
        return sse_reply([
            {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": {
                    "id": "mcpr_unhandled",
                    "type": "mcp_approval_request",
                    "server_label": "remote",
                    "name": "deploy",
                    "arguments": "{}",
                },
            },
            {
                "type": "response.output_item.done",
                "output_index": 1,
                "item": {
                    "id": "fc_bad_ws",
                    "type": "function_call",
                    "call_id": "call_write_ws",
                    "name": "write_file",
                    "arguments": json.dumps(
                        {"path": "must_not_exist_ws.txt", "text": "bad"}
                    ),
                },
            },
            {
                "type": "response.completed",
                "response": {
                    "status": "completed",
                    "usage": {"input_tokens": 50, "output_tokens": 5},
                },
            },
        ])

    def handle_chat(req, idx):
        aux = _common_aux(req, models=("cloud-small",))
        if aux is not None:
            return aux
        # Switched chat model must never receive responses continuation items.
        assert req.path == "/v1/chat/completions"
        msgs = req.body["messages"]
        serialized = json.dumps(msgs)
        assert "enc-early-1" not in serialized
        assert "enc-done-2" not in serialized
        assert "reasoning_details" not in serialized
        return sse_reply([
            {
                "choices": [{
                    "delta": {"content": "Chat isolated ok."},
                    "finish_reason": "stop",
                }]
            },
            "[DONE]",
        ])

    with LoopbackServer(handle) as srv, LoopbackServer(handle_chat) as chat_srv:
        _patch_catalog(
            monkeypatch,
            {
                "openai": {"url": f"{srv.url}/v1"},
                "google": {
                    "url": f"{chat_srv.url}/v1",
                    "reply_api": "chat_completions",
                },
            },
        )
        session = _make_session("openai/prism", tmp_path, effort="high", ws=ws)
        ctrl = _RecordingControl()
        turn = session.open_turn("read alpha.txt", control=ctrl)
        assert session.run(turn) == "answered"
        assert any("Reading alpha.txt first." in r for _, r, _ in ctrl.deltas)

        # Persist to disk and reload a fresh Session instance.
        log_path = session.log.path
        reloaded = _make_session(
            "openai/prism", tmp_path, effort="high", log=Log(log_path), ws=ws
        )
        assert reloaded.run_turn("follow up") == "answered"

        # Switch to chat_completions server and verify route-scoped isolation.
        switched = _make_session(
            "google/cloud-small",
            tmp_path,
            effort="high",
            log=Log(log_path),
            ws=ws,
        )
        assert switched.run_turn("on chat") == "answered"

        # Unrecognized computer_call fails closed without executing write tool.
        s_bad = _make_session(
            "openai/prism",
            tmp_path,
            effort="high",
            log=Log(log_path),
            ws=ws,
            limits={"model_retries": 0},
        )
        assert s_bad.run_turn("trigger unrecognized") == "model_error"
        assert not (ws / "must_not_exist.txt").exists()

        # Completed web_search_call folds as non-executable hosted_output
        # while its local read sibling runs cleanly.
        s_ws = _make_session(
            "openai/prism",
            tmp_path,
            effort="high",
            log=Log(log_path),
            ws=ws,
            limits={"model_retries": 0},
        )
        assert s_ws.run_turn("trigger completed hosted search") == "answered"

        # Pending mcp_approval_request fails closed with 0 retries before write runs.
        s_apr = _make_session(
            "openai/prism",
            tmp_path,
            effort="high",
            log=Log(log_path),
            ws=ws,
            limits={"model_retries": 2},
        )
        before_calls = call_counter["n"]
        assert s_apr.run_turn("trigger pending approval") == "model_error"
        assert call_counter["n"] == before_calls + 1
        assert not (ws / "must_not_exist_ws.txt").exists()


def test_deepseek_flash_native_responses_no_provider_item_replay(
    monkeypatch, tmp_path
):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "beta.txt").write_text("BETA_VAL\n")
    step = {"n": 0}

    def handle(req, idx):
        aux = _common_aux(req, models=("swift",))
        if aux is not None:
            return aux
        assert req.path == "/responses"
        body = req.body
        assert body["model"] == "swift"
        assert "include" not in body
        assert body["reasoning"] == {"effort": "high"}
        assert "summary" not in body["reasoning"]

        step["n"] += 1
        if step["n"] == 1:
            return sse_reply([
                {
                    "type": "response.reasoning_text.delta",
                    "delta": "Checking beta.txt.",
                },
                {
                    "type": "response.output_item.done",
                    "output_index": 0,
                    "item": {
                        "id": "rs_ds",
                        "type": "reasoning",
                        "summary": [{"type": "summary_text", "text": "Internal."}],
                    },
                },
                {
                    "type": "response.output_item.done",
                    "output_index": 1,
                    "item": {
                        "id": "fc_ds",
                        "type": "function_call",
                        "call_id": "call_ds_1",
                        "name": "read_file",
                        "arguments": json.dumps({"path": "beta.txt"}),
                    },
                },
                {
                    "type": "response.completed",
                    "response": {
                        "status": "completed",
                        "usage": {"input_tokens": 40, "output_tokens": 12},
                    },
                },
            ])
        if step["n"] == 2:
            inp = body["input"]
            assert any(
                i.get("type") == "function_call" and i.get("call_id") == "call_ds_1"
                for i in inp
            )
            assert any(
                i.get("type") == "function_call_output"
                and i.get("call_id") == "call_ds_1"
                and "BETA_VAL" in i.get("output", "")
                for i in inp
            )
            return sse_reply([
                {"type": "response.output_text.delta", "delta": "Found BETA_VAL."},
                {
                    "type": "response.completed",
                    "response": {
                        "status": "completed",
                        "usage": {"input_tokens": 60, "output_tokens": 8},
                    },
                },
            ])
        # After disk restart: plain reasoning text replays, no provider items.
        inp_text = json.dumps(body["input"])
        assert "Checking beta.txt." in inp_text
        return sse_reply([
            {"type": "response.output_text.delta", "delta": "Restarted clean."},
            {
                "type": "response.completed",
                "response": {
                    "status": "completed",
                    "usage": {"input_tokens": 70, "output_tokens": 5},
                },
            },
        ])

    with LoopbackServer(handle) as srv:
        _patch_catalog(monkeypatch, {"deepseek": {"url": srv.url}})
        session = _make_session(
            "deepseek/swift", tmp_path, effort="high", ws=ws
        )
        assert session.run_turn("read beta") == "answered"

        # replays_response_items = False: log omits model/provider_item.
        raw_log = session.log.path.read_text()
        assert "model/provider_item" not in raw_log

        reloaded = _make_session(
            "deepseek/swift",
            tmp_path,
            effort="high",
            log=Log(session.log.path),
            ws=ws,
        )
        assert reloaded.run_turn("again") == "answered"


def test_forced_chat_completions_on_openai_with_tools_fails_before_request(
    monkeypatch,
):
    def handle(req, idx):
        aux = _common_aux(req)
        if aux is not None:
            return aux
        raise AssertionError(f"must not send inference request, got {req.path}")

    with LoopbackServer(handle) as srv:
        _patch_catalog(
            monkeypatch,
            {"openai": {"url": f"{srv.url}/v1", "reply_api": "chat_completions"}},
        )
        model = servers.Model("openai/prism", timeout=5, effort="high")
        tool = {"type": "function", "function": {"name": "read_file", "parameters": {}}}
        with pytest.raises(features.UnsupportedModelRequest):
            model.call(_conv("hi"), [tool])
        inference_reqs = [
            r for r in srv.requests if "responses" in r.path or "chat" in r.path
        ]
        assert inference_reqs == []


def test_all_eight_builtin_servers_and_chat_exceptions(monkeypatch, tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()

    # 1) Google Gemini Chat Completions + chunked thought_signature merging.
    g_step = {"n": 0}

    def handle_google(req, idx):
        aux = _common_aux(req, models=("cloud-small",))
        if aux is not None:
            return aux
        assert req.path == "/v1/chat/completions"
        g_step["n"] += 1
        if g_step["n"] == 1:
            return sse_reply([
                {
                    "choices": [{
                        "delta": {
                            "tool_calls": [{
                                "index": 0,
                                "id": "",
                                "function": {"name": "", "arguments": '{"path":'},
                                "extra_content": {
                                    "google": {"thought_signature": "sig-gem-1"}
                                },
                            }]
                        }
                    }]
                },
                {
                    "choices": [{
                        "delta": {
                            "tool_calls": [{
                                "index": 0,
                                "id": "call_g1",
                                "function": {
                                    "name": "read_file",
                                    "arguments": '"g.txt"}',
                                },
                            }]
                        },
                        "finish_reason": "tool_calls",
                    }]
                },
                "[DONE]",
            ])
        assistant = [
            m for m in req.body["messages"] if m.get("role") == "assistant"
        ][0]
        tc = assistant["tool_calls"][0]
        assert tc["id"] == "call_g1"
        assert tc["extra_content"]["google"]["thought_signature"] == "sig-gem-1"
        return sse_reply([
            {
                "choices": [
                    {"delta": {"content": "Gemini ok."}, "finish_reason": "stop"}
                ]
            },
            "[DONE]",
        ])

    (ws / "g.txt").write_text("GEM\n")
    with LoopbackServer(handle_google) as srv:
        _patch_catalog(
            monkeypatch,
            {"google": {"url": f"{srv.url}/v1", "reply_api": "chat_completions"}},
        )
        s = _make_session("google/cloud-small", tmp_path / "g", ws=ws)
        assert s.run_turn("read g") == "answered"

    # 2) OpenAI special-search-api Chat exception, Kimi, Qwen, and OpenRouter Chat.
    def handle_chat_variants(req, idx):
        aux = _common_aux(
            req,
            models=(
                "special-search-api",
                "lunar",
                "lunar-code",
                "orchid-plus",
                "openai/prism-small",
            ),
        )
        if aux is not None:
            return aux
        assert req.path == "/v1/chat/completions"
        return sse_reply([
            {
                "choices": [{
                    "delta": {
                        "content": "Variant ok.",
                        "reasoning_details": [{"type": "reasoning.text", "text": "OR"}],
                    },
                    "finish_reason": "stop",
                }]
            },
            "[DONE]",
        ])

    with LoopbackServer(handle_chat_variants) as srv:
        _patch_catalog(
            monkeypatch,
            {
                "openai": {"url": f"{srv.url}/v1"},
                "kimi": {"url": f"{srv.url}/v1"},
                "qwen": {"url": f"{srv.url}/v1", "reply_api": "chat_completions"},
                "openrouter": {
                    "url": f"{srv.url}/v1",
                    "reply_api": "chat_completions",
                },
            },
            models_toml=(
                '[openai.models."special-search-api"]\n'
                "context_window = 128000\n"
            ),
        )
        m_search = servers.Model("openai/special-search-api", timeout=5, effort=None)
        assert m_search.api is chat_completions
        m_search.call(_conv("hi"), [])
        assert "reasoning" not in srv.requests[-1].body

        m_k26 = servers.Model("kimi/lunar", timeout=5, effort="off")
        assert m_k26.api is chat_completions
        assert m_k26.call(_conv("hi"), []).content == "Variant ok."
        assert srv.requests[-1].body["thinking"] == {"type": "disabled"}

        m_k27 = servers.Model("kimi/lunar-code", timeout=5, effort=None)
        assert m_k27.api is chat_completions
        m_k27.call(_conv("hi"), [])

        m_qwen = servers.Model("qwen/orchid-plus", timeout=5, effort="off")
        assert m_qwen.api is chat_completions
        m_qwen.call(_conv("hi"), [])
        assert srv.requests[-1].body["enable_thinking"] is False

        or_sess = _make_session(
            "openrouter/openai/prism-small", tmp_path / "or", effort="high", ws=ws
        )
        assert or_sess.run_turn("first") == "answered"
        assert or_sess.run_turn("second") == "answered"
        assert "reasoning_details" in json.dumps(srv.requests[-1].body["messages"])

    # 3) Ollama version routing: < 0.13.3 -> chat, >= 0.13.3 -> responses.
    def make_ollama(version):
        def handle(req, idx):
            aux = _common_aux(req, models=("orchid:9b",))
            if aux is not None:
                return aux
            if req.path == "/api/version":
                return json_reply({"version": version})
            if req.path == "/v1/chat/completions":
                return sse_reply([
                    {
                        "choices": [{
                            "delta": {"content": "old ollama"},
                            "finish_reason": "stop",
                        }]
                    },
                    "[DONE]",
                ])
            if req.path == "/v1/responses":
                return sse_reply([
                    {"type": "response.output_text.delta", "delta": "new ollama"},
                    {
                        "type": "response.completed",
                        "response": {"status": "completed"},
                    },
                ])
            return json_reply({}, status=404)

        return handle

    with LoopbackServer(make_ollama("0.13.2")) as old_ol:
        monkeypatch.setattr(directory, "read_server_version", READ_SERVER_VERSION)
        _patch_catalog(
            monkeypatch,
            {"ollama": {"url": f"{old_ol.url}/v1"}},
            models_toml=(
                '[ollama.models."orchid:9b"]\n'
                "context_window = 32768\n"
            ),
        )
        m_old = servers.Model("orchid:9b", timeout=5)
        assert m_old.server.name == "ollama"
        assert m_old.api is chat_completions
        assert m_old.call(_conv("hi"), []).content == "old ollama"

    with LoopbackServer(make_ollama("0.13.3")) as new_ol:
        monkeypatch.setattr(directory, "read_server_version", READ_SERVER_VERSION)
        _patch_catalog(
            monkeypatch,
            {"ollama": {"url": f"{new_ol.url}/v1"}},
            models_toml=(
                '[ollama.models."orchid:9b"]\n'
                "context_window = 32768\n"
            ),
        )
        m_new = servers.Model("orchid:9b", timeout=5)
        assert m_new.server.name == "ollama"
        assert m_new.api is responses
        assert m_new.call(_conv("hi"), []).content == "new ollama"

    # 4) GLM separate responses_url vs Chat url on the same origin.
    def handle_glm(req, idx):
        if req.path == "/api/v1/responses":
            return sse_reply([
                {"type": "response.output_text.delta", "delta": "glm responses"},
                {"type": "response.completed", "response": {"status": "completed"}},
            ])
        if req.path == "/api/paas/v4/chat/completions":
            return sse_reply([
                {
                    "choices": [{
                        "delta": {"content": "glm chat"},
                        "finish_reason": "stop",
                    }]
                },
                "[DONE]",
            ])
        if req.path == "/api/paas/v4/models":
            return json_reply({"data": [{"id": "heavy"}, {"id": "heavy-early"}]})
        return json_reply({}, status=404)

    with LoopbackServer(handle_glm) as glm_srv:
        _patch_catalog(
            monkeypatch,
            {
                "glm": {
                    "url": f"{glm_srv.url}/api/paas/v4",
                    "responses_url": f"{glm_srv.url}/api/v1",
                }
            },
        )
        m_glm_r = servers.Model("glm/heavy", timeout=5, effort="high")
        glm_out = m_glm_r.call(_conv("hi"), []).content
        assert glm_out == "glm responses"
        assert glm_srv.requests[-1].path == "/api/v1/responses"

        _patch_catalog(
            monkeypatch,
            {
                "glm": {
                    "url": f"{glm_srv.url}/api/paas/v4",
                    "responses_url": f"{glm_srv.url}/api/v1",
                    "reply_api": "chat_completions",
                }
            },
        )
        m_glm_c = servers.Model("glm/heavy-early", timeout=5, effort="off")
        assert m_glm_c.api is chat_completions
        glm_chat = m_glm_c.call(_conv("hi"), []).content
        assert glm_chat == "glm chat"
        assert glm_srv.requests[-1].path == "/api/paas/v4/chat/completions"

        rows = directory.listing(f"{glm_srv.url}/api/paas/v4", KEY)
        assert any(row["id"] == "heavy" for row in rows)

    # 5) OpenRouter Responses: encrypted_reasoning enabled, no summary.
    def handle_or_resp(req, idx):
        aux = _common_aux(req, models=("openai/prism-small",))
        if aux is not None:
            return aux
        assert req.path == "/v1/responses"
        assert req.body["include"] == ["reasoning.encrypted_content"]
        assert "summary" not in req.body.get("reasoning", {})
        return sse_reply([
            {"type": "response.output_text.delta", "delta": "or resp ok"},
            {"type": "response.completed", "response": {"status": "completed"}},
        ])

    with LoopbackServer(handle_or_resp) as or_srv:
        _patch_catalog(monkeypatch, {"openrouter": {"url": f"{or_srv.url}/v1"}})
        m_or = servers.Model("openrouter/openai/prism-small", timeout=5, effort="high")
        assert m_or.call(_conv("hi"), []).content == "or resp ok"


def test_web_search_directory_cancellation_limits_and_retries(monkeypatch):
    def handle(req, idx):
        aux = _common_aux(req)
        if aux is not None:
            return aux
        if req.path == "/v1/tools/search":
            hit = [{"title": "Hit", "url": "https://ex.test/1", "snippet": "S1"}]
            return json_reply({"results": hit, "search_results": hit})
        if (
            req.path == "/v1/responses"
            and any(
                t.get("type", "").startswith("web_search")
                for t in (req.body.get("tools") or ())
            )
        ):
            out_items = [
                {
                    "id": "ws_1",
                    "type": "web_search_call",
                    "status": "completed",
                    "action": {
                        "type": "search",
                        "sources": [{"url": "https://ex.test/2", "title": "Cite"}],
                    },
                },
                {
                    "id": "msg_1",
                    "type": "message",
                    "role": "assistant",
                    "status": "completed",
                    "content": [{
                        "type": "output_text",
                        "text": "Result summary",
                        "annotations": [{
                            "type": "url_citation",
                            "title": "Cite",
                            "url": "https://ex.test/2",
                            "start_index": 0,
                            "end_index": 14,
                        }],
                    }],
                },
            ]
            return sse_reply([
                {"type": "response.output_text.delta", "delta": "Result summary"},
                {
                    "type": "response.completed",
                    "response": {
                        "id": "resp_search_1",
                        "object": "response",
                        "created_at": 1,
                        "model": "prism-small",
                        "status": "completed",
                        "output": out_items,
                    },
                },
            ])
        if (
            req.path == "/v1/responses"
            and "fail401" in json.dumps(req.body or {})
        ):
            return json_reply({"error": {"message": f"bad key {KEY}"}}, status=401)
        if req.path == "/v1/responses":
            return sse_reply([
                {"type": "response.output_text.delta", "delta": "first "},
                {"type": "response.output_text.delta", "delta": "second"},
                {
                    "type": "response.completed",
                    "response": {
                        "status": "completed",
                        "usage": {
                            "input_tokens": 11,
                            "input_tokens_details": {"cached_tokens": 4},
                            "output_tokens": 7,
                        },
                    },
                },
            ])
        return json_reply({}, status=404)

    with LoopbackServer(handle) as srv:
        _patch_catalog(monkeypatch, {
            "openai": {"url": f"{srv.url}/v1"},
            "deepseek": {"url": srv.url},
            "kimi": {"url": f"{srv.url}/v1"},
        })

        # directory.listing over loopback HTTP.
        rows = directory.listing(f"{srv.url}/v1", KEY)
        assert any(row["id"] == "prism" for row in rows)

        # Web search APIs against loopback endpoints.
        services = servers.utility_services("search")

        def noop():
            return None

        rs_out = responses.ResponsesSearch.search(services["openai"], "query", 5, 10, None, noop)
        assert rs_out.sources[0].url == "https://ex.test/2"

        ds_out = deepseek_search.search(services["deepseek"], "query", 5, 10, None, noop)
        assert ds_out.sources[0].title == "Hit"

        ms_out = moonshot_search.search(services["kimi"], "query", 5, 10, None, noop)
        assert ms_out.sources[0].url == "https://ex.test/1"

        # Mid-stream cancellation stops before reply completes.
        class _UserStop(Exception):
            pass

        model = servers.Model("openai/prism", timeout=10, effort="high")
        seen_deltas = []

        def stop_on_delta(_draft):
            seen_deltas.append(1)

        def check_abort():
            if seen_deltas:
                raise _UserStop("aborted")

        with pytest.raises(_UserStop):
            model.call(
                _conv("hi"),
                [],
                check=check_abort,
                on_delta=stop_on_delta,
            )

        # A named error message keeps the provider text, and 401 is terminal.
        client = model.client_for(10)
        with pytest.raises(Exception) as exc_info:
            model.call(_conv("fail401"), [])
        assert KEY in llm.request_error_text(exc_info.value, client)
        assert retry.retry_delay(exc_info.value, 0, 1.0) is None

        # Usage accounting and token limit enforcement.
        ok = model.call(_conv("ok"), [])
        assert (ok.prompt_tokens, ok.cached_tokens, ok.completion_tokens) == (11, 4, 7)

        caps = model.server
        assert caps.context_window > responses.MIN_OUTPUT_TOKENS
