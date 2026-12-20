"""Real directory, SDK and history paths with isolated HTTP fixtures."""

import json
from types import SimpleNamespace

import httpx2
from openai import BadRequestError, OpenAI
import pytest

from helpers import wire_entries
import paths
from components.model import directory, features, servers
from components.model.apis import responses
from components.model.providers import openai, registry
from components.model.retry import retry_delay
from components.usage.spend import record_dollars
from core.llm import InterruptedStream, ModelConnectionError, ModelHTTPError, UnsupportedModelRequest
from test_multimodal_delivery import PNG_BYTES, _att, _sys, _user, _write_blob
from test_siwc import completed, event_stream


def intercept(monkeypatch, receive):
    def send(transport, request):
        response = receive(request)
        response.request = request
        return response

    monkeypatch.setattr(httpx2.HTTPTransport, "handle_request", send)


def inventory(name, *, cached=False, key="first"):
    server = servers.find(name)
    return directory.listing(server.url, key, server=name, api=server.api,
                             cached=cached, reply_only=False)


def reboot():
    directory._saved_reports.clear()
    directory._listings.clear()
    features.CACHE.clear()


def test_per_document_etag_offline_reboot_account_isolation_and_rotation(monkeypatch):
    requests = []
    online = True
    slug = "example-language"

    def receive(request):
        assert request.method == "GET"
        requests.append(request)
        if not online:
            raise httpx2.ConnectError("disconnected")
        if request.headers.get("authorization") != "Bearer first":
            return httpx2.Response(401)
        account = str(request.url) == openai.CODEX_DIRECTORY
        if tag := request.headers.get("if-none-match"):
            assert tag == ('"account"' if account else '"api"')
            return httpx2.Response(304)
        if not account:
            assert str(request.url) == "https://api.openai.com/v1/models"
            return httpx2.Response(200, headers={"etag": '"api"'}, json={"data": [
                {"id": slug}, {"id": slug + "-other"}, {"id": "native-transcribe-live"},
            ]})
        return httpx2.Response(200, headers={"etag": '"account"'}, json={"models": [{
            "slug": slug, "base_instructions": "private directory prose", "context_window": 88888,
            "max_context_window": 123456, "visibility": "list", "input_modalities": ["text", "image"],
            "supported_reasoning_levels": [{"effort": "persistent"}, {"effort": "ultra"}, {"effort": "high"}],
            "default_reasoning_level": "persistent", "supports_search_tool": True,
            "upgrade": {"id": "successor"}, "retirement_at": "2030-06-01",
        }, {"slug": "unlisted-in-api"}]})

    intercept(monkeypatch, receive)
    rows = inventory("openai")
    assert [r["id"] for r in rows] == [slug, slug + "-other", "native-transcribe-live"]
    row, other, _ = rows
    assert (row["context_window"], row["max_context_window"], other["context_window"]) == (88888, 123456, None)
    assert row["capabilities"]["input"]["image"] is True
    assert row["supported_reasoning_levels"] == ["disabled", "high"]
    assert row["default_reasoning_level"] == "disabled"
    assert (row["upgrade"], row["retirement_at"]) == ("successor", "2030-06-01")
    assert registry.utilities(rows) == {"search_model": slug, "stt_live_model": "native-transcribe-live"}
    text = directory.windows_file().read_text(encoding="utf-8")
    assert "private directory prose" not in text and "first" not in text
    reboot()
    assert inventory("openai", cached=True) == rows and len(requests) == 2
    assert inventory("openai") == rows and len(requests) == 4
    assert all("if-none-match" in req.headers for req in requests[-2:])
    with pytest.raises(ModelHTTPError):
        inventory("openai", key="other", cached=True)
    assert "if-none-match" not in requests[-1].headers
    online = False
    reboot()
    monkeypatch.setattr(directory, "FRESH_SECONDS", 0)
    assert inventory("openai", cached=True) == rows
    assert len(requests) == 6
    with pytest.raises(ModelConnectionError):
        inventory("openai")


def test_routing_uses_the_configured_origin_even_for_a_known_server_name(monkeypatch):
    called = []

    def receive(request):
        called.append(str(request.url))
        return httpx2.Response(200, json={"data": [
            {"id": "new-vision", "max_model_len": 128000, "input_modalities": ["text", "image"]},
        ]})

    intercept(monkeypatch, receive)
    rows = directory.listing("https://custom.invalid/v1", "local", server="openai")
    assert called == ["https://custom.invalid/v1/models"]
    assert rows[0]["context_window"] == 128000 and rows[0]["capabilities"]["input"]["image"]


def test_model_methods_split_chat_audio_video_prediction_and_embeddings(monkeypatch):
    reports = [
        ("think", ["generateContent", "batchGenerateContent"]),
        ("think-transcribe-live", ["bidiGenerateContent"]), ("think-transcribe", ["generateContent"]),
        ("audio-tts", ["generateContent"]), ("draw-image", ["generateContent"]),
        ("roll-omni", ["generateContent"]), ("index", ["embedContent"]),
        ("render", ["predict", "predictLongRunning"]), ("fast", ["generateContent", "batchGenerateContent"]),
    ]

    def receive(request):
        assert request.headers["x-goog-api-key"] == "first"
        assert request.url.path == "/v1beta/models"
        if request.url.params.get("pageToken") == "more":
            return httpx2.Response(200, json={"models": [
                {"name": "models/undocumented", "inputTokenLimit": 12000},
            ]})
        return httpx2.Response(200, json={"nextPageToken": "more", "models": [
            {"name": "models/" + name, "inputTokenLimit": 8000, "outputTokenLimit": 1024,
             "thinking": True, "supportedGenerationMethods": methods, "supportsSearch": name == "think"}
            for name, methods in reports
        ]})

    intercept(monkeypatch, receive)
    rows = inventory("google")
    assert registry.utilities(rows) == {
        "search_model": "think", "stt_live_model": "think-transcribe-live", "stt_model": "think-transcribe",
        "tts_model": "audio-tts", "image_model": "draw-image", "video_model": "roll-omni",
    }
    assert [r["id"] for r in rows if directory.is_reply_capable(r)] == ["think", "fast", "undocumented"]
    assert rows[0]["max_input_tokens"] == 8000 and rows[0]["max_output_tokens"] == 1024
    assert rows[0]["reasoning"] and rows[-2]["supported_methods"] == ["generateContent", "batchGenerateContent"]
    assert "utilities" not in rows[-2] and "utilities" not in rows[-3]
    assert "supported_reasoning_levels" not in rows[0]


def test_provider_contracts_and_exact_first_party_usd(monkeypatch):
    def receive(request):
        host = request.url.host
        if host == "api.anthropic.com":
            assert request.headers["x-api-key"] == "first" and "authorization" not in request.headers
            if request.url.params.get("after_id") == "next":
                return httpx2.Response(200, json={"data": [{"id": "second"}]})
            return httpx2.Response(200, json={
                "has_more": True, "last_id": "next", "data": [{
                    "id": "first", "max_input_tokens": 50000, "max_tokens": 2000,
                    "capabilities": {"image_input": {"supported": True}, "pdf_input": {"supported": False},
                                     "thinking": {"supported": True}, "effort": {"high": {"supported": True}}},
                }],
            })
        assert request.headers["authorization"] == "Bearer first"
        if host == "api.x.ai":
            if request.url.path == "/v1/language-models":
                return httpx2.Response(200, json={"models": [{
                    "id": "x", "capabilities": {"reasoning_effort": ["high"]},
                    "input_modalities": ["text", "image"], "fingerprint": "rev-2",
                    "prompt_text_token_price": 30000, "cached_prompt_text_token_price": 3000,
                    "completion_text_token_price": 45000, "long_context_threshold": 4096,
                    "prompt_text_token_price_long_context": 60000,
                }]})
            return httpx2.Response(200, json={"data": [{"id": "x", "context_length": 128000}]})
        if host == "api.moonshot.cn":
            return httpx2.Response(200, json={"data": [
                {"id": "k", "context_length": 100000, "supports": {"image_in": True, "tool_calling": True}},
            ]})
        assert host == "openrouter.ai"
        return httpx2.Response(200, json={"data": [{
            "id": "family/reason", "architecture": {"modality": "text+image->text"},
            "context_length": 123456, "top_provider": {"max_completion_tokens": 8000},
            "supported_parameters": ["reasoning", "tools"],
            "pricing": {"input_cache_read": "0.0000001", "prompt": "0.000001", "completion": "0.000004"},
        }, {"id": "family/no-cache", "context_length": 10000,
            "pricing": {"prompt": "0.000005", "completion": "0.000008"}},
            {"id": "unpriced", "pricing": {"input_cache_read": 0, "prompt": "-1", "completion": "NaN"}}]})

    intercept(monkeypatch, receive)
    monkeypatch.setenv("OPENROUTER_API_KEY", "first")
    monkeypatch.setenv("XAI_API_KEY", "first")
    a, b = inventory("anthropic")
    assert b["id"] == "second" and a["context_window"] == 50000 and a["max_output_tokens"] == 2000
    assert a["capabilities"]["input"] == {"text": True, "image": True, "pdf": False}
    assert a["supported_reasoning_levels"] == ["high"]
    x, = inventory("xai")
    assert x["supported_reasoning_levels"] == ["high"] and x["capabilities"]["input"]["image"]
    assert x["version"] == "rev-2" and x["context_window"] == 128000
    xr, _ = servers.resolve("xai/x", refresh=False)
    assert xr.price == (0.3, 3.0, 4.5)
    assert xr.call_price(SimpleNamespace(prompt_tokens=4097)) == (0.3, 6.0, 4.5)
    k, = inventory("kimi")
    assert k["context_window"] == 100000 and k["capabilities"]["input"]["image"]
    assert k["capabilities"]["tool_calling"]
    r, _, missing = inventory("openrouter")
    assert r["max_output_tokens"] == 8000 and r["capabilities"]["tool_calling"]
    assert r["capabilities"]["input"]["image"] and "price" not in missing
    server, _ = servers.resolve("openrouter/family/reason", refresh=False)
    assert server.price == (0.1, 1.0, 4.0)
    uncached, _ = servers.resolve("openrouter/family/no-cache", refresh=False)
    assert uncached.price is None
    assert uncached.call_price(SimpleNamespace(cached_tokens=1)) is None
    assert uncached.call_price(SimpleNamespace(cached_tokens=0)) == (5.0, 5.0, 8.0)
    paths.models_file().write_text('[openrouter.models."family/reason"]\nprice = [1,2,3]\n', encoding="utf-8")
    assert servers.resolve("openrouter/family/reason", refresh=False)[0].price == (1, 2, 3)


def model_client(url, handler, key="first"):
    return OpenAI(base_url=url, api_key=key, max_retries=0,
                  http_client=httpx2.Client(transport=httpx2.MockTransport(handler)))


def test_reported_cost_including_zero_takes_precedence_over_token_prices(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "first")
    costs = iter((0.00019, 0, -3))

    def reply(request):
        return event_stream({"type": "response.output_text.delta", "delta": "ok", "content_index": 0,
                             "output_index": 0, "item_id": "msg"},
                            {"type": "response.completed", "response": {
                                "id": "r", "output": [], "usage": {"input_tokens": 99, "output_tokens": 1,
                                    "total_tokens": 100, "cost": next(costs)}}})

    inventory("openrouter")
    with model_client(servers.find("openrouter").url, reply) as client:
        model = servers.Model("openrouter/openai/prism-small", client, timeout=2)
        for expected in (0.00019, 0, None):
            answer = model.call((_sys(), _user("ok")), [])
            bill = getattr(answer, "billed_dollars", None)
            assert bill == expected
            assert (answer.prompt_tokens, answer.cached_tokens, answer.completion_tokens) == (99, 0, 1)
            record = SimpleNamespace(entry={"billed_dollars": bill, "prompt_tokens": answer.prompt_tokens,
                                            "completion_tokens": answer.completion_tokens})
            assert record_dollars(record, (1, 2, 3)) == expected
            record.entry["cached_tokens"] = answer.cached_tokens
            assert record_dollars(record, (1, 2, 3)) == (expected if expected is not None else 201e-6)


def test_new_model_learns_exact_limit_modalities_and_efforts_then_reconsiders(monkeypatch, tmp_path):
    version = "a"

    def listing(request):
        return httpx2.Response(200, json={"data": [{"id": "new", "version": version, "context_window": 90000}]})

    monkeypatch.setenv("DEEPSEEK_API_KEY", "first")
    intercept(monkeypatch, listing)
    inventory("deepseek")
    name = "deepseek/new"
    rows = [
        {"code": "context_length_exceeded",
         "message": "This model's maximum context length is 65,536 tokens. You requested 71000."},
        {"param": "reasoning.effort", "message": "Unsupported reasoning effort."},
        {"message": "Unsupported image input format."},
        {"message": "This model does not support image input."},
    ]
    requests = []

    def respond(request):
        requests.append(json.loads(request.content))
        if rows:
            return httpx2.Response(400, json={"error": rows.pop(0)})
        return completed("ok")

    image = _att(_write_blob(tmp_path, "picture.png", PNG_BYTES), media_type="image/png",
                 metadata={"width": 80, "height": 80})
    messages = (_sys(), _user("Question", image))
    plain = wire_entries([{"role": "user", "content": "Q"}])
    with model_client(servers.find("deepseek").url, respond) as sdk:
        model = servers.Model(name, sdk, timeout=3, effort="high")
        assert model.server.price is None and model.server.context_window == 90000
        assert features.effort_support(name, model.server, "high") is None
        with pytest.raises(BadRequestError, match="65,536"):
            model.call(plain, [])
        model.server.refresh_limits()
        assert model.server.context_window == 65536
        with pytest.raises(BadRequestError, match="reasoning effort"):
            model.call(plain, [])
        assert requests[-1]["reasoning"]["effort"] == "high"
        assert features.effort_support(name, model.server, "high") is False
        assert features.effort_support(name, model.server, "high", tools=True) is None
        with pytest.raises(UnsupportedModelRequest):
            model.call(plain, [])
        assert len(requests) == 2
        model.effort = "low"
        for expected in (None, False):
            with pytest.raises(BadRequestError, match="image input"):
                model.call(messages, [])
            assert "input_image" in json.dumps(requests[-1])
            model.server.refresh_limits()
            assert model.server.capabilities.input.image is expected
        reboot()
        reopened = servers.Model(name, sdk, timeout=3)
        assert reopened.server.capabilities.input.image is False
        assert reopened.server.context_window == 65536
        assert features.effort_support(name, reopened.server, "high") is False
        assert reopened.call(messages, []).content == "ok"
        assert "input_image" not in json.dumps(requests[-1])
        assert "requested 71000" not in features.features_file().read_text(encoding="utf-8")
        with monkeypatch.context() as expired:
            now = features.time.time()
            expired.setattr(features.time, "time", lambda: now + features.EVIDENCE_SECONDS + 1)
            reopened.server.refresh_limits()
            assert reopened.server.capabilities.input.image is None
            assert reopened.server.context_window == 90000
            assert features.effort_support(name, reopened.server, "high") is None
        version = "b"
        inventory("deepseek")
        model.server.refresh_limits()
        assert model.server.context_window == 90000
        assert model.server.capabilities.input.image is None
        model.effort = "high"
        assert model.call(messages, []).content == "ok"
        assert "input_image" in json.dumps(requests[-1])
        reboot()
        verified = servers.Model(name, sdk, timeout=3)
        assert verified.server.capabilities.input.image is True
        assert features.effort_support(name, verified.server, "high") is True


@pytest.mark.parametrize("error", [httpx2.RemoteProtocolError, httpx2.ReadError, ConnectionResetError])
@pytest.mark.parametrize("partial", [False, True])
def test_responses_retry_resets_only_before_the_first_token(discovered, tmp_path, error, partial):
    import assembly

    requests = []

    class Broken(httpx2.SyncByteStream):
        def __iter__(self):
            if partial:
                yield b'data: {"type":"response.output_text.delta","delta":"early","content_index":0,"output_index":0,"item_id":"msg","sequence_number":0}\n\n'
            else:
                yield b': waiting\n\n'
            raise error("connection reset")

    def respond(request):
        requests.append(json.loads(request.content))
        if len(requests) > 1:
            return completed("success")
        return httpx2.Response(200, stream=Broken(), headers={"content-type": "text/event-stream"})

    with model_client(servers.find("deepseek").url, respond, key="offline-fixture") as client:
        session = assembly.make_session("deepseek/swift", tmp_path / "logs", client=client,
                                        mode="full", workspace=tmp_path,
                                        limits={"model_retry_seconds": 0, "model_retries": 1})
        outcome = session.run_turn("hello")
        if partial:
            assert outcome == "model_error" and len(requests) == 1
            assert retry_delay(InterruptedStream("lost"), 0, 1) is None
        else:
            assert outcome == "answered" and len(requests) == 2
            assert requests[0] == requests[1]


@pytest.mark.parametrize("tag", [None, '"language-v1"'])
def test_transient_supplement_failure_retains_only_matching_inventory_rows(monkeypatch, tag):
    revision = 0

    def receive(request):
        if str(request.url) != openai.CODEX_DIRECTORY:
            ids = ("kept", "withdrawn") if not revision else ("kept", "new")
            return httpx2.Response(200, json={"data": [{"id": slug} for slug in ids]})
        if revision:
            return httpx2.Response(revision)
        return httpx2.Response(200, headers={"etag": tag} if tag else {}, json={"models": [
            {"slug": name, "context_window": 24680} for name in ("kept", "withdrawn")
        ]})

    intercept(monkeypatch, receive)
    assert inventory("openai")[0]["context_window"] == 24680
    reboot()
    revision = 503
    assert [(r["id"], r["context_window"]) for r in inventory("openai")] == [
        ("kept", 24680), ("new", None),
    ]
    assert inventory("openai", key="different")[0]["context_window"] is None
    revision = 403
    assert inventory("openai")[0]["context_window"] is None


def test_siwc_directory_reuses_registration_and_excludes_hidden_models():
    from components.model.auth_providers import OPENAI_SIWC
    from test_siwc import AuthKernel, install_account

    seen = []

    def receive(request):
        seen.append(str(request.url))
        assert request.method == "GET" and request.headers["Authorization"] == "Bearer fixture-bearer"
        if seen[-1] != openai.CODEX_DIRECTORY:
            return httpx2.Response(403)
        return httpx2.Response(200, json={"models": [
            {"slug": "missing", "visibility": "hide"},
            {"slug": "current", "context_window": 65500, "input_modalities": ["text", "image"],
             "supported_reasoning_levels": [{"effort": "high"}], "supports_search_tool": True},
        ]})

    accounts = AuthKernel(OPENAI_SIWC.provider, None, owner="model", target=OPENAI_SIWC.server_name,
                          transport=httpx2.MockTransport(receive))
    registration = install_account(accounts)
    rows = OPENAI_SIWC.models_directory(accounts, registration)
    assert seen == [OPENAI_SIWC.provider.resource + "/models", openai.CODEX_DIRECTORY]
    assert [row["id"] for row in rows] == ["current"]
    assert rows[0]["context_window"] == 65500
    assert rows[0]["supported_reasoning_levels"] == ["high"]
    assert rows[0]["capabilities"]["input"]["image"] is True
    assert registry.utilities(rows) == {}


def test_refreshed_model_drops_an_old_effort_refusal_and_reloads_user_prices(monkeypatch):
    facts = {"reasoning": False}

    def receive(request):
        return httpx2.Response(200, json={"data": [{"id": "new", "context_window": 8000, **facts}]})

    monkeypatch.setenv("DEEPSEEK_API_KEY", "first")
    intercept(monkeypatch, receive)
    inventory("deepseek")
    name = "deepseek/new"
    server, _ = servers.resolve(name, refresh=False)
    assert features.effort_support(name, server, "high") is False
    facts.clear()
    facts["version"] = "new-version"
    inventory("deepseek")
    paths.models_file().write_text('[deepseek.models.new]\nprice = [1, 2, 4]\n', encoding="utf-8")
    server.refresh_limits()
    assert features.effort_support(name, server, "high") is None
    assert server.price == (1, 2, 4)
    paths.models_file().write_text('[deepseek.models.new]\nreasoning_efforts = ["low"]\n', encoding="utf-8")
    server.refresh_limits()
    assert features.effort_support(name, server, "high") is False
    assert features.effort_support(name, server, "low") is True
    assert server.price is None


def test_malformed_optional_facts_cannot_block_a_new_model_or_enter_cache(monkeypatch):
    def receive(request):
        return httpx2.Response(200, json={"data": [
            {"id": "novel", "supported_reasoning_levels": [{"effort": {"id": "arbitrary-prose"}}],
             "pricing": {"prompt": "9e9999999", "completion": "1"}},
        ]})

    intercept(monkeypatch, receive)
    assert inventory("openrouter") == [{"id": "novel", "context_window": None}]
    assert "arbitrary-prose" not in directory.windows_file().read_text(encoding="utf-8")


@pytest.mark.parametrize("quoted", [True, False])
def test_each_answer_preserves_the_rates_seen_on_that_call(discovered, tmp_path, quoted):
    import assembly

    if quoted:
        paths.models_file().write_text('[deepseek.models.swift]\nprice = [1, 2, 4]\n', encoding="utf-8")
    with model_client(servers.find("deepseek").url, lambda _: completed("success"),
                      key="offline-fixture") as client:
        session = assembly.make_session("deepseek/swift", tmp_path / "logs", client=client,
                                        mode="full", workspace=tmp_path)
        assert session.run_turn("hello") == "answered"
        reply = next(row for row in session.log.records() if row.entry.get("prompt_tokens") == 50)
        assert record_dollars(reply, (40, 80, 160)) == (120 / 1e6 if quoted else None)


@pytest.mark.parametrize("code", ["insufficient_quota", "usage_limit_reached", "quota_exhausted"])
@pytest.mark.parametrize("stream", [False, True])
def test_quota_never_retries_or_selects_a_spare(discovered, tmp_path, code, stream):
    import assembly

    calls = []
    def respond(request):
        calls.append(json.loads(request.content)["model"])
        error = {"code": code, "message": "quota"}
        if stream:
            return event_stream({"type": "response.failed", "response": {"error": error}})
        return httpx2.Response(429, json={"error": error})

    with model_client(servers.find("deepseek").url, respond) as client:
        session = assembly.make_session(
            "deepseek/swift", tmp_path / "logs", client=client, mode="full", workspace=tmp_path,
            limits={"model_retry_seconds": 0, "model_retries": 1, "fallback_model": "openai/prism-small"},
        )
        session.fallback = lambda: pytest.fail("selected a paid fallback")
        assert session.run_turn("hello") == "quota_exhausted"
        assert calls == ["swift"]


@pytest.mark.parametrize("ending", ["reset", "eof", "failed", "silent"])
@pytest.mark.parametrize("item", [
    {"type": "response.output_text.delta", "delta": "early", "content_index": 0,
     "output_index": 0, "item_id": "msg", "sequence_number": 0},
    {"type": "response.output_item.added", "output_index": 0, "sequence_number": 0,
     "item": {"type": "function_call", "name": "job", "call_id": "c", "arguments": ""}},
])
def test_interrupted_output_skips_retry_hooks_and_fallback(discovered, tmp_path, ending, item):
    import assembly
    import time
    from core.hooks import Hook

    class NoRetry(Hook):
        def model_error(self, failure):
            pytest.fail("post-output retry hook ran")

    calls = []
    class Broken(httpx2.SyncByteStream):
        def __iter__(self):
            yield f"data: {json.dumps(item)}\n\n".encode()
            if ending == "reset":
                raise ConnectionResetError("reset")
            if ending == "failed":
                yield b'data: {"type":"response.failed","response":{"error":{"code":"error","message":"lost"}}}\n\n'
            if ending == "silent":
                time.sleep(0.5)

    def respond(request):
        calls.append(request.url)
        return httpx2.Response(200, stream=Broken(), headers={"content-type": "text/event-stream"})

    with model_client(servers.find("deepseek").url, respond) as client:
        session = assembly.make_session(
            "deepseek/swift", tmp_path / "logs", client=client, mode="full", workspace=tmp_path,
            limits={"model_retry_seconds": 0, "model_retries": 1, "model_silence_seconds": 0.2},
        )
        session.hooks.hooks.insert(0, NoRetry())
        session.fallback = lambda: pytest.fail("selected a fallback")
        assert session.run_turn("hello") == "model_error"
        assert len(calls) == 1


def priced_response_record(tmp_path, usage):
    import assembly
    from core import entries

    paths.models_file().write_text('[deepseek.models.swift]\nprice = [1, 2, 3]\n', encoding="utf-8")
    response = {"id": "r", "output": []}
    if usage is not None:
        response["usage"] = usage

    def reply(request):
        return event_stream({"type": "response.output_text.delta", "delta": "ok", "content_index": 0,
                             "output_index": 0, "item_id": "msg"},
                            {"type": "response.completed", "response": response})

    with model_client(servers.find("deepseek").url, reply, key="offline-fixture") as client:
        session = assembly.make_session("deepseek/swift", tmp_path / "logs", client=client,
                                        mode="full", workspace=tmp_path)
        assert session.run_turn("hello") == "answered"
        row, = (r for r in session.log.records() if entries.has(r.entry, "assistant_reply"))
        return row


@pytest.mark.parametrize("measured", [False, True])
def test_missing_usage_is_not_measured_zero(discovered, tmp_path, measured):
    usage = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
    row = priced_response_record(tmp_path, usage if measured else None)
    for name in ("prompt_tokens", "cached_tokens", "completion_tokens"):
        assert row.entry.get(name) == (0 if measured else None)
    assert record_dollars(row, (1, 2, 3)) == (0.0 if measured else None)


@pytest.mark.parametrize("details", [{}, {"audio_tokens": 0}, {"cached_tokens": None}])
def test_chat_optional_cache_counts(details):
    from openai.types.completion_usage import CompletionUsage
    from components.model.apis import chat_completions
    from components.usage.spend import call_dollars
    from core.llm import Draft

    usage = CompletionUsage(prompt_tokens=10, completion_tokens=1, total_tokens=11,
                            prompt_tokens_details=details)
    assert usage.prompt_tokens_details.cached_tokens is None
    draft = Draft()
    chat_completions.fold(draft, SimpleNamespace(usage=usage, choices=[]))
    assert draft.tokens == (10, 0, 1)
    assert call_dollars(*draft.tokens, (1, 2, 3)) == 0.000023


@pytest.mark.parametrize("details", [{}, {"audio_tokens": 0}, {"cached_tokens": None}])
def test_responses_optional_cache_counts(discovered, tmp_path, details):
    row = priced_response_record(tmp_path, {
        "input_tokens": 10, "input_tokens_details": details,
        "output_tokens": 1, "total_tokens": 11,
    })
    assert row.entry.get("cached_tokens") == 0
    assert record_dollars(row, (1, 2, 3)) == 0.000023


@pytest.mark.parametrize("cached,thought,expected,dollars", [
    (None, None, (10, 0, 1), 0.000023),
    (None, 2, (10, 0, 3), 0.000029),
    (4, None, (10, 4, 1), 0.000019),
    (False, 0, (10, None, 1), None),
    (-1, 0, (10, None, 1), None),
    (100, 0, (10, None, 1), None),
    (0, False, (10, 0, None), None),
    (0, -1, (10, 0, None), None),
    (0, 0.0, (10, 0, None), None),
])
def test_google_optional_usage_counts(cached, thought, expected, dollars):
    from components.model.apis import google_interactions
    from components.usage.spend import call_dollars
    from core.llm import Draft

    draft = Draft()
    google_interactions.fold(draft, {
        "event_type": "interaction.completed",
        "interaction": {"status": "completed", "usage": {
            "total_input_tokens": 10, "total_output_tokens": 1,
            "total_cached_tokens": cached, "total_thought_tokens": thought,
        }},
    })
    assert draft.tokens == expected
    assert call_dollars(*draft.tokens, (1, 2, 3)) == dollars


@pytest.mark.parametrize("cached,saved,dollars,weighted", [
    (0, 0, 0.000023, 14),
    (10, 10, 0.000013, 5),
    (False, None, None, 14),
    (100, None, None, 14),
    (-1, None, None, 14),
])
def test_responses_cache_attribution_preserves_billing_and_budget(
    discovered, tmp_path, cached, saved, dollars, weighted,
):
    from components.usage import spend

    row = priced_response_record(tmp_path, {
        "input_tokens": 10, "input_tokens_details": {"cached_tokens": cached},
        "output_tokens": 1, "total_tokens": 11,
    })
    rates = (1, 2, 3)
    assert row.entry.get("cached_tokens") == saved
    assert record_dollars(row, rates) == dollars
    assert spend.record_weighted_tokens(row) == weighted
    receipt = spend.turn_usage_receipt([row], {}, elapsed_seconds=0)
    assert receipt["weighted_tokens"] == weighted
    assert receipt["cached_tokens"] == (saved or 0)

    # A saved log can predate the wire check. Replaying it must never refund tokens.
    raw = SimpleNamespace(entry={
        "prompt_tokens": 10, "cached_tokens": cached, "completion_tokens": 1,
    })
    budget = spend.Use(weighted_tokens=50, cached_tokens=2)
    budget.add_call(raw, {"price": rates})
    assert budget.dollars == dollars
    assert budget.weighted_tokens == 50 + weighted
    assert budget.cached_tokens == 2 + (saved or 0)


def test_long_context_price_preserves_free_rates_and_unknown_counts():
    from core.llm import Draft, Reply
    from components.model.apis import chat_completions
    from components.model.providers import xai

    report = xai.describe({"id": "x", "long_context_threshold": 4096,
                           **dict.fromkeys(xai.RATES, 10000),
                           "prompt_text_token_price_long_context": 0})
    server = SimpleNamespace(_report=report, price=tuple(report["price"]), billing="api",
                             _configured_price=None)
    draft = Draft()
    draft.add_content("ok")
    draft.finish_reason = "stop"
    for count in (None, "missing", 4097):
        usage = SimpleNamespace(prompt_tokens=count, completion_tokens=1)
        chat_completions.fold(draft, SimpleNamespace(usage=usage, choices=[]))
        reply = Reply(draft)
        assert reply.prompt_tokens == (4097 if count == 4097 else None)
        expected = (1, 0, 1) if count == 4097 else (1, 1, 1)
        assert servers.ModelServer.call_price(server, reply) == expected


def test_independent_generation_search_and_transcription_roles():
    from components.model.providers import google

    image = openai.describe({"id": "art", "supported_endpoints": ["/v1/images/generations"],
                             "supports_search_tool": False})
    assert openai.roles(image) == ["image"]
    assert openai.roles({**image, "supports_search_tool": True}) == ["search", "image"]
    dual = google.describe({"supportedGenerationMethods": ["generateContent", "bidiGenerateContent"]},
                           "dual-transcribe")
    assert set(dual["utilities"]) == {"stt_live", "stt"}
    mixed = google.describe({"supportedGenerationMethods": ["generateContent"],
                             "outputModalities": ["text", "image"]}, "mixed")
    assert directory.is_reply_capable(mixed)
    assert registry.utilities([dual, mixed]) == {
        "stt_live_model": "dual-transcribe", "stt_model": "dual-transcribe", "image_model": "mixed",
    }


@pytest.mark.parametrize("server", ["openai", "google", "anthropic"])
def test_reflected_credential_is_never_persisted_as_validator(monkeypatch, server):
    from credential_fixtures import seed_model_key

    key = "synthetic-validator-credential"
    seed_model_key(server, key)
    seen = []
    def receive(request):
        assert any(key in value for value in request.headers.values())
        seen.append(request.headers.get("if-none-match"))
        return httpx2.Response(200, headers={"etag": f'"echo-{key}"'},
                               json={"data": [{"id": "chat"}], "models": [{"name": "models/chat", "slug": "chat"}]})

    intercept(monkeypatch, receive)
    for _ in range(2):
        assert inventory(server, key=servers.api_key(servers.find(server)))
        assert key not in directory.windows_file().read_text(encoding="utf-8")
        reboot()
    assert seen and not any(seen)


def test_hourly_account_rotations_bound_disk_and_memory_without_losing_live_routes(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    now = 1000
    monkeypatch.setattr(directory, "time", lambda: now)
    monkeypatch.setattr(directory, "monotonic", lambda: now)
    monkeypatch.setattr(features, "time", SimpleNamespace(time=lambda: now))
    monkeypatch.setenv("OPENAI_API_KEY", "active")
    server = servers.find("openai")
    url = server.url
    path = directory.windows_file()

    def fetch(_):
        return [{"id": "chat", "context_window": 65000}]

    def list_account(key, read=fetch):
        return directory.listing(url, key, server="openai", fetch=read)

    started, release = Event(), Event()
    def delayed(documents):
        started.set()
        assert release.wait(10)
        return fetch(documents)

    list_account("active")
    list_account("utility")
    for index in range(12):
        directory.bind_saved("openai", url, f"replaced-{index}", "utility")
    directory.bind_saved("openai", url, "utility-slot", "utility")
    with ThreadPoolExecutor(1) as worker:
        pending = worker.submit(list_account, "slow", delayed)
        try:
            assert started.wait(2)
            for generation in range(129):
                now += 3600
                key = f"rev-{generation}"
                list_account(key)
                route = directory.connection_key(url, "openai", key)
                features.save_record("openai/chat", {"api": "responses", "route": route,
                                                     "features": {"strict_json": True}})
        finally:
            release.set()
        assert pending.result(timeout=2) == fetch(None)
    assert len([item for item in directory._listings if item[0] == path]) <= 12
    saved = json.loads(path.read_bytes())
    assert len(saved["connections"]) <= 11
    assert len(saved["endpoints"]) <= 3
    assert len(features.records()["openai/chat"]) <= features.RECENT_ROUTES
    reboot()
    for key in ("active", "utility", "slow", "rev-128"):
        assert directory.inventory(directory.connection_key(url, "openai", key))["chat"]["context_window"] == 65000
    assert not directory.inventory(directory.connection_key(url, "openai", "rev-0"))
    assert directory.saved_connection("openai", url, "utility-slot") == directory.connection_key(
        url, "openai", "utility",
    )
    assert features.honoured("openai/chat", responses, "strict_json", route=route) is True


@pytest.mark.parametrize("endpoints,batch,live", [
    (["/v1/audio/transcriptions", "/v1/realtime"], True, True),
    (["/v1/audio/transcriptions"], True, False),
    (["/v1/realtime"], False, True),
    (["/v1/responses"], False, False),
    (None, False, True),
])
def test_openai_transcription_routes_follow_advertised_endpoints(monkeypatch, endpoints, batch, live):
    model = "live-transcribe"
    row = {"id": model}
    if endpoints is not None:
        row["supported_endpoints"] = endpoints

    def receive(request):
        if str(request.url) == openai.CODEX_DIRECTORY:
            return httpx2.Response(200, json={"models": []})
        return httpx2.Response(200, json={"data": [row]})

    intercept(monkeypatch, receive)
    monkeypatch.setenv("OPENAI_API_KEY", "first")
    listed, = inventory("openai")
    roles = set(listed.get("utilities", ()))
    assert roles == {role for role, supported in (("stt", batch), ("stt_live", live)) if supported}
    service = servers.utility_services("stt", refresh=False).get("openai")
    if not (batch or live):
        assert service is None
        return
    assert service.model == (model if batch else None)
    assert service.live_model == (model if live else None)
    assert service.supports_batch is batch
