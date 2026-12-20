"""Offline native token counting and input_tokens_by_modality tests."""

import base64
import hashlib
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
from types import SimpleNamespace

import httpx2
from openai import APIStatusError, OpenAI
import pytest

import assembly
import paths
from components.attachments.entries import make_attachment_entry
from components.model import ModalitySupport, ModelCapabilities, servers
from components.model.apis import (
    chat_completions,
    google_interactions,
    responses,
)
from components.model.usage import normalize_modality_tokens
from core import entries
from core.llm import Draft, ModelHTTPError, QuotaExhausted, complete
from sessions.log import Log

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + b"\x01" * 32
PDF_BYTES = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF\n"

ALL_CAPS = ModelCapabilities(
    input=ModalitySupport(
        text=True, image=True, audio=True, video=True, pdf=True,
    ),
    output=ModalitySupport(text=True),
    reasoning=True,
    tool_calling=True,
)
UNKNOWN_CAPS = ModelCapabilities(
    input=ModalitySupport(text=True),
    output=ModalitySupport(text=True),
)
NO_PDF_CAPS = ModelCapabilities(
    input=ModalitySupport(text=True, image=True, pdf=False),
    output=ModalitySupport(text=True),
)


class _Loopback:
    def __init__(self, handler):
        self.handler = handler
        self.requests = []
        self.errors = []
        self._server = None
        self._thread = None

    def __enter__(self):
        parent = self

        class _H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                body = json.loads(raw) if raw else None
                rec = {"method": "POST", "path": self.path, "body": body}
                parent.requests.append(rec)
                try:
                    status, ctype, payload = parent.handler(rec)
                except Exception as exc:
                    parent.errors.append(exc)
                    status, ctype, payload = (
                        500, "application/json", b'{"error":{"message":"boom"}}',
                    )
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(payload)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _H)
        self._thread = threading.Thread(
            target=self._server.serve_forever, daemon=True,
        )
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)
        if exc == (None, None, None):
            assert not self.errors, self.errors

    @property
    def v1_url(self):
        host, port = self._server.server_address
        return f"http://{host}:{port}/v1"

    @property
    def v1beta_url(self):
        host, port = self._server.server_address
        return f"http://{host}:{port}/v1beta"


def _json(payload, status=200):
    return status, "application/json", json.dumps(payload).encode("utf-8")


def _sse(events):
    chunks = []
    for name, data in events:
        chunks.append(f"event: {name}\ndata: {json.dumps(data)}\n\n".encode())
    return 200, "text/event-stream", b"".join(chunks)


def _pdf_conv(tmp_path, *, pages=None):
    pdf = tmp_path / "report.pdf"
    pdf.write_bytes(PDF_BYTES)
    meta = {"pages": pages} if pages is not None else {}
    att = make_attachment_entry(
        "att_pdf",
        name="report.pdf",
        media_type="application/pdf",
        size_bytes=len(PDF_BYTES),
        sha256=hashlib.sha256(PDF_BYTES).hexdigest(),
        path=str(pdf),
        metadata=meta,
    )
    return (
        entries.root("system_prompt", "system", text="System."),
        entries.make(
            "user_message",
            id="u1",
            origin="user",
            fields={"text": "Summarize this PDF."},
            entries=(att,),
        ),
    )


def count_client(api, status, *, quota=False):
    key = "private-counting-key"
    body = {"error": {"message": f"Count refused for {key}"}}
    if quota:
        body["error"]["code"] = quota
    sent = []

    def reject(path, *args, **kwargs):
        sent.append(path)
        if api is responses:
            request = httpx2.Request("POST", f"https://count.example{path}")
            reply = httpx2.Response(status, request=request)
            raise APIStatusError("Count refused", response=reply, body=body)
        raise ModelHTTPError(status, body=body)

    return SimpleNamespace(
        api_key=key, supports_native_counting=True, post=reject, post_json=reject,
    ), sent


@pytest.mark.parametrize("api", [responses, google_interactions])
@pytest.mark.parametrize("status,code", [(404, None), (500, None), (429, "insufficient_quota"),
                                         (429, "usage_limit_reached"), (429, "quota_exhausted")])
def test_count_propagates_confirmed_quota_and_ordinary_errors_return_none(api, status, code):
    client, sent = count_client(api, status, quota=code)
    route = f"native-count-fixture-{api.NAME}-{status}"
    body = {"model": "fixture", "input": []}
    if status == 429:
        with pytest.raises(QuotaExhausted) as stopped:
            api.count_input_tokens(client, body, route=route)
        assert stopped.value.report["operation"] == "generate_reply"
        assert stopped.value.report["http_status"] == 429
        assert stopped.value.report["provider_code"] == code
        assert stopped.value.report["provider_message"] == "Count refused for private-counting-key"
    else:
        assert api.count_input_tokens(client, body, route=route) is None
    assert sent == [
        "/responses/input_tokens" if api is responses else "/models/fixture:countTokens"
    ]


@pytest.mark.parametrize("api", [responses, google_interactions])
def test_quota_during_session_preparation_stops_before_generation(tmp_path, api):
    client, sent = count_client(api, 429, quota="insufficient_quota")
    paths.models_file().write_text(
        '[count_fixture]\nurl = "https://count.example"\n'
        f'api = "{api.NAME}"\ncontext_window = 65536\n'
        'capabilities = { input = { text = true, pdf = true }, output = { text = true } }\n'
    )
    servers.CACHE.clear()
    session = assembly.make_session(
        "count_fixture/fixture", tmp_path / "logs", client=client,
        mode="full", network="on", workspace=tmp_path / "work",
        limits={"model_retry_seconds": 0},
    )
    attachment, = _pdf_conv(tmp_path)[-1].entries
    turn = session.open_turn("Summarize the PDF.", carried={"entries": (attachment,)})
    assert session.run(turn) == "quota_exhausted"
    assert sent == [
        "/responses/input_tokens" if api is responses else "/models/fixture:countTokens"
    ]
    end = session.log.records()[-1].entry
    failure = end.get("model_failure")
    assert end.get("outcome") == "quota_exhausted"
    assert failure["server"] == "count_fixture"
    assert failure["provider_code"] == "insufficient_quota"
    assert failure["next_action"] == "stop"
    assert failure["provider_message"] == f"Count refused for {client.api_key}"


def test_responses_input_tokens_cache_404_memo_and_no_probes(tmp_path):
    responses.clear_input_tokens_cache()
    conv = _pdf_conv(tmp_path, pages=None)
    text_only = (
        entries.root("system_prompt", "system", text="System."),
        entries.root("user_message", "user", text="Just text."),
    )

    def handle_ok(req):
        if req["path"] == "/v1/responses/input_tokens":
            return _json({
                "object": "response.input_tokens", "input_tokens": 1450,
            })
        return _json({"error": {"message": "unexpected"}}, status=404)

    with _Loopback(handle_ok) as srv:
        with OpenAI(base_url=srv.v1_url, api_key="k", max_retries=0) as client:
            # 1. Zero calls on text-only turns.
            p_text = responses.prepare_request(
                "prism", text_only, route="r1",
                capabilities=ALL_CAPS, client=client,
            )
            assert p_text.native_token_estimate is None
            assert srv.requests == []

            # Explicit rejection withholds the PDF without trying to count it.
            p_no = responses.prepare_request(
                "prism", conv, route="r1", capabilities=NO_PDF_CAPS, client=client,
            )
            assert p_no.native_token_estimate is None
            assert not p_no.has_native_media
            assert srv.requests == []

            # Unknown support can use a real count and share it with the declared route.
            p1 = responses.prepare_request(
                "prism", conv, route="r1",
                capabilities=UNKNOWN_CAPS, total_budget=5000, client=client,
            )
            p2 = responses.prepare_request(
                "prism", conv, route="r1",
                capabilities=ALL_CAPS, total_budget=5000, client=client,
            )
            assert p1.has_native_media
            assert p1.native_token_estimate.tokens == 1450
            assert p1.native_token_estimate.method == "native_input_tokens"
            assert p2.native_token_estimate == p1.native_token_estimate
            assert len(srv.requests) == 1
            assert srv.requests[0]["path"] == "/v1/responses/input_tokens"
            # Counted input matches sent input verbatim.
            assert srv.requests[0]["body"]["input"] == p1.body["input"]

            # 4. Over-budget native count cleanly withholds the PDF to reference.
            p_over = responses.prepare_request(
                "prism", conv, route="r1",
                capabilities=ALL_CAPS, total_budget=1000, client=client,
            )
            assert not p_over.has_native_media
            assert "1,450 tokens" in json.dumps(p_over.body)

    # 5. Compat server returning 404 is memoized and falls back to withholding.
    responses.clear_input_tokens_cache()

    def handle_404(req):
        return _json({"error": {"message": "not found"}}, status=404)

    with _Loopback(handle_404) as srv404:
        with OpenAI(base_url=srv404.v1_url, api_key="k", max_retries=0) as client:
            r1 = responses.prepare_request(
                "compat-m", conv, route="compat-route",
                capabilities=ALL_CAPS, client=client,
            )
            r2 = responses.prepare_request(
                "compat-m", conv, route="compat-route",
                capabilities=ALL_CAPS, client=client,
            )
            assert not r1.has_native_media
            assert not r2.has_native_media
            assert len(srv404.requests) == 1


def test_google_count_tokens_translation_uncertainty_cache_and_404(tmp_path):
    google_interactions.clear_count_tokens_cache()
    conv = _pdf_conv(tmp_path, pages=None)
    sample_tool = {
        "type": "function",
        "function": {
            "name": "ping",
            "description": "Ping.",
            "parameters": {"type": "object", "properties": {}},
        },
    }

    def handle_gem(req):
        if req["path"] == "/v1beta/models/aurora:countTokens":
            return _json({"totalTokens": 2000})
        return _json({"error": {"message": "not found"}}, status=404)

    with _Loopback(handle_gem) as srv:
        with google_interactions.make_client(srv.v1beta_url, "gem-k", 5) as client:
            # Zero calls on text-only turns.
            text_only = (
                entries.root("system_prompt", "system", text="System."),
                entries.root("user_message", "user", text="Plain."),
            )
            p_text = google_interactions.prepare_request(
                "aurora", text_only, route="g1",
                capabilities=ALL_CAPS, client=client,
            )
            assert p_text.native_token_estimate is None
            assert srv.requests == []

            # No native counting for an explicitly unsupported type.
            p_no = google_interactions.prepare_request(
                "aurora", conv, route="g1",
                capabilities=NO_PDF_CAPS, client=client,
            )
            assert not p_no.has_native_media
            assert srv.requests == []

            # Unknown PDF support still translates to GenerateContentRequest and adds
            # explicit uncertainty margin for Interactions framing/signatures/tools.
            p1 = google_interactions.prepare_request(
                "aurora", conv, tools=[sample_tool], route="g1",
                capabilities=UNKNOWN_CAPS, total_budget=10_000, client=client,
            )
            p2 = google_interactions.prepare_request(
                "aurora", conv, tools=[sample_tool], route="g1",
                capabilities=ALL_CAPS, total_budget=10_000, client=client,
            )
            assert p1.has_native_media
            est = p1.native_token_estimate
            assert est is not None and est.native is True
            assert est.method == "native_count_tokens"
            assert est.margin_tokens >= 100
            assert est.tokens == 2000 + est.margin_tokens
            assert "margin" in est.uncertainty
            assert p2.native_token_estimate == est
            assert len(srv.requests) == 1
            raw_sent = srv.requests[0]["body"]
            # Real Gemini :countTokens requires generateContentRequest wrapper
            # whenever systemInstruction or tools are included.
            assert "systemInstruction" not in raw_sent
            assert "tools" not in raw_sent
            gc_sent = raw_sent["generateContentRequest"]
            assert gc_sent["model"] == "models/aurora"
            assert gc_sent["systemInstruction"] == {"parts": [{"text": "System."}]}
            assert gc_sent["tools"][0]["functionDeclarations"][0]["name"] == "ping"
            user_parts = gc_sent["contents"][0]["parts"]
            assert any(
                "inlineData" in p
                and p["inlineData"]["mimeType"] == "application/pdf"
                and p["inlineData"]["data"] == base64.b64encode(PDF_BYTES).decode()
                for p in user_parts
            )

    # 404 memoized cleanly.
    google_interactions.clear_count_tokens_cache()
    with _Loopback(lambda req: _json({"error": "nope"}, status=404)) as srv404:
        with google_interactions.make_client(srv404.v1beta_url, "k", 5) as client:
            r1 = google_interactions.prepare_request(
                "aurora", conv, route="g404",
                capabilities=ALL_CAPS, client=client,
            )
            r2 = google_interactions.prepare_request(
                "aurora", conv, route="g404",
                capabilities=ALL_CAPS, client=client,
            )
            assert not r1.has_native_media and not r2.has_native_media
            assert len(srv404.requests) == 1


def test_input_tokens_by_modality_captured_and_persisted(tmp_path):
    # 1. Unit normalization across Google list and OpenAI detail shapes.
    assert normalize_modality_tokens([
        {"modality": "TEXT", "tokenCount": 120},
        {"modality": "IMAGE", "tokenCount": 258},
        {"modality": "DOCUMENT", "token_count": 600},
    ]) == {"text": 120, "image": 258, "pdf": 600}

    # 2. Google Interactions captures promptTokensDetails / input_tokens_by_modality.
    g_draft = Draft()
    google_interactions.fold(g_draft, {
        "event_type": "step.start", "index": 0,
        "step": {"type": "model_output", "content": [{"type": "text", "text": "ok"}]},
    })
    google_interactions.fold(g_draft, {
        "event_type": "interaction.completed",
        "interaction": {
            "status": "completed",
            "usage": {
                "total_input_tokens": 500,
                "total_cached_tokens": 100,
                "total_output_tokens": 20,
                "promptTokensDetails": [
                    {"modality": "TEXT", "tokenCount": 242},
                    {"modality": "IMAGE", "tokenCount": 258},
                ],
            },
        },
    })
    assert g_draft.input_tokens_by_modality == {"text": 242, "image": 258}

    # 3. Chat Completions fold captures prompt_tokens_details modality breakdown.
    from openai.types.chat import ChatCompletionChunk

    cc_draft = Draft()
    chunk = ChatCompletionChunk.model_validate({
        "id": "c1", "object": "chat.completion.chunk", "created": 0, "model": "m",
        "choices": [],
        "usage": {
            "prompt_tokens": 400,
            "completion_tokens": 15,
            "total_tokens": 415,
            "prompt_tokens_details": {
                "cached_tokens": 50,
                "text_tokens": 145,
                "image_tokens": 255,
                "audio_tokens": 0,
            },
        },
    })
    chat_completions.fold(cc_draft, chunk)
    assert cc_draft.input_tokens_by_modality == {"text": 145, "image": 255}

    # 4. End-to-end persistence on chat/assistant_reply via loopback Responses SSE.
    responses.clear_input_tokens_cache()
    img = tmp_path / "shot.png"
    img.write_bytes(PNG_BYTES)
    att = make_attachment_entry(
        "att_shot", name="shot.png", media_type="image/png",
        size_bytes=len(PNG_BYTES),
        sha256=hashlib.sha256(PNG_BYTES).hexdigest(),
        path=str(img),
        metadata={"width": 512, "height": 512},
    )

    def handle_resp(req):
        if req["path"] == "/v1/responses":
            return _sse([
                ("response.output_text.delta", {
                    "type": "response.output_text.delta",
                    "item_id": "m1", "output_index": 0, "content_index": 0,
                    "delta": "Seen it.", "sequence_number": 0, "logprobs": [],
                }),
                ("response.completed", {
                    "type": "response.completed",
                    "sequence_number": 1,
                    "response": {
                        "id": "r1", "object": "response", "created_at": 0,
                        "status": "completed", "model": "prism",
                        "output": [{
                            "type": "message", "id": "m1", "role": "assistant",
                            "status": "completed",
                            "content": [{
                                "type": "output_text", "text": "Seen it.",
                                "annotations": [],
                            }],
                        }],
                        "tools": [], "tool_choice": "auto",
                        "parallel_tool_calls": True,
                        "usage": {
                            "input_tokens": 350,
                            "output_tokens": 5,
                            "total_tokens": 355,
                            "input_tokens_details": {
                                "cached_tokens": 0,
                                "cache_write_tokens": 0,
                                "text_tokens": 95,
                                "image_tokens": 255,
                            },
                            "output_tokens_details": {"reasoning_tokens": 0},
                        },
                    },
                }),
            ])
        return _json({"error": "unexpected"}, status=404)

    with _Loopback(handle_resp) as srv:
        paths.models_file().write_text(
            f'[resp_srv]\nurl = "{srv.v1_url}"\napi = "responses"\n'
            'context_window = 65536\n'
            'capabilities = { input = { text = true, image = true, pdf = true }, '
            'output = { text = true }, tool_calling = true }\n'
        )
        servers.CACHE.clear()
        with OpenAI(base_url=srv.v1_url, api_key="k", max_retries=0) as client:
            session = assembly.make_session(
                "resp_srv/prism",
                tmp_path / "logs",
                client=client,
                mode="full",
                workspace=tmp_path / "ws",
                limits={"model_retry_seconds": 0},
            )
            turn = session.open_turn("Describe.", carried={"entries": (att,)})
            assert session.run(turn) == "answered"

    reopened = Log(session.log.path)
    [reply_rec] = [
        r for r in reopened.branch() if entries.has(r.entry, "assistant_reply")
    ]
    assert reply_rec.entry.get("input_tokens_by_modality") == {
        "text": 95, "image": 255,
    }
    assert reply_rec.entry.get("native_media_count") == 1


def test_google_count_tokens_coalesces_adjacent_same_role_parallel_tool_turns():
    body = {
        "model": "aurora",
        "system_instruction": "System.",
        "input": [
            {"type": "user_input", "content": [{"type": "text", "text": "Run two."}]},
            {"type": "thought", "summary": [{"type": "text", "text": "Plan."}],
             "signature": "sig_1"},
            {"type": "model_output",
             "content": [{"type": "text", "text": "Calling tools."}]},
            {"type": "function_call", "id": "c1", "name": "alpha",
             "arguments": {"x": 1}},
            {"type": "function_call", "id": "c2", "name": "beta",
             "arguments": {"y": 2}},
            {"type": "function_result", "call_id": "c1", "name": "alpha",
             "result": "ok1"},
            {"type": "function_result", "call_id": "c2", "name": "beta",
             "result": [
                 {"type": "text", "text": "ok2"},
                 {"type": "image", "mime_type": "image/png",
                  "data": base64.b64encode(PNG_BYTES).decode()},
             ]},
            {"type": "model_output",
             "content": [{"type": "text", "text": "Done."}]},
        ],
    }
    gc, omitted = google_interactions.interactions_to_generate_content(body)
    contents = gc["contents"]
    roles = [c["role"] for c in contents]
    assert roles == ["user", "model", "user", "model"]
    # Model turn coalesced thought + model_output + 2 parallel functionCalls.
    model_parts = contents[1]["parts"]
    fn_calls = [p["functionCall"]["name"] for p in model_parts if "functionCall" in p]
    assert fn_calls == ["alpha", "beta"]
    assert len(model_parts) == 4
    # User tool-result turn coalesced both parallel functionResponses + image.
    res_parts = contents[2]["parts"]
    fn_res = [
        p["functionResponse"]["name"] for p in res_parts if "functionResponse" in p
    ]
    assert fn_res == ["alpha", "beta"]
    assert any("inlineData" in p for p in res_parts)
    assert omitted > 0
