"""Passive ModelCapabilities discovery, precedence, format upgrades, and routing."""

import json
import threading
import tomllib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx2
import pytest
from fake_server import FakeServer

import paths
from components.model import (
    MODALITIES,
    ModalitySupport,
    ModelCapabilities,
    directory,
    servers,
)
from components.model.apis import (
    IMAGE_APIS,
    SEARCH_APIS,
    STT_APIS,
    TTS_APIS,
    VIDEO_APIS,
    adapter_capabilities,
    chat_completions,
    discover_utility_services,
    google_interactions,
    responses,
    select_utility_service,
)
from components.model.providers import local


class _HTTPFixture:
    """Minimal loopback HTTP server for offline discovery fixtures."""

    def __init__(self, handler_fn):
        self.requests = []
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _handle(self, method):
                length = int(self.headers.get("Content-Length", 0))
                raw = self.rfile.read(length) if length else b""
                body = json.loads(raw) if raw else None
                req = {
                    "method": method,
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": body,
                }
                fixture.requests.append(req)
                status, payload = handler_fn(req)
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                self._handle("GET")

            def do_POST(self):
                self._handle("POST")

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}/v1"
        self.v1beta_url = f"http://127.0.0.1:{self.port}/v1beta"
        self._thread = threading.Thread(
            target=self._server.serve_forever, daemon=True,
        )

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=3)


# --------------------------------------------------- ModelCapabilities core


def test_precedence_and_explicit_false_vs_unknown():
    adapter = adapter_capabilities("responses", role="chat")
    # Sources: user_config > endpoint_metadata > catalog.toml > published_catalog
    user = {"input": {"image": False}, "reasoning": False}
    endpoint = {"input": {"image": True, "audio": True}, "reasoning": True}
    catalog_layer = {"input": {"pdf": True}, "tool_calling": True}
    published = {
        "input_modalities": ["text", "image", "audio", "pdf"],
        "output_modalities": ["text"],
        "reasoning": True,
        "tool_calling": False,
    }
    caps = ModelCapabilities.resolve(
        adapter, user, endpoint, catalog_layer, published,
        context_window=128_000, role="chat", api="responses",
    )
    # Explicit False in user_config beats True in endpoint/published.
    assert caps.input.image is False
    assert not caps.supports_input("image")
    assert caps.reasoning is False
    assert not caps.supports_reasoning()
    # Omitted in user_config falls through to endpoint, catalog, published;
    # Responses adapter itself disables audio (False beats endpoint True).
    assert caps.input.audio is False and not caps.supports_input("audio")
    assert caps.input.pdf is True and caps.supports_input("pdf")
    assert caps.input.text is True and caps.supports_input("text")
    assert caps.output.text is True and caps.supports_output("text")
    # Catalog tool_calling=True beats published tool_calling=False.
    assert caps.tool_calling is True and caps.supports_tool_calling()
    assert caps.context_window == 128_000

    # Unknown stays None (unavailable) — never assumed True.
    empty = ModelCapabilities.resolve(adapter, {}, {}, {}, {})
    for modality in MODALITIES:
        assert not empty.supports_input(modality)
    assert empty.input.image is None
    assert empty.input.video is False
    assert empty.reasoning is None and not empty.supports_reasoning()
    assert empty.tool_calling is None and not empty.supports_tool_calling()


def test_adapter_intersection_varies_by_api_and_role():
    full_model = {
        "input": {m: True for m in MODALITIES},
        "output": {"text": True, "image": True},
        "reasoning": True,
        "tool_calling": True,
    }
    chat_cc = ModelCapabilities.resolve(
        adapter_capabilities(chat_completions, "chat"), full_model,
    )
    assert chat_cc.supports_input("image")
    assert chat_cc.supports_input("audio")
    assert chat_cc.supports_input("pdf")
    assert chat_cc.input.video is False and not chat_cc.supports_input("video")
    assert chat_cc.supports_tool_calling()

    chat_resp = ModelCapabilities.resolve(
        adapter_capabilities(responses, "chat"), full_model,
    )
    assert chat_resp.supports_input("pdf")
    assert chat_resp.input.video is False

    chat_google = ModelCapabilities.resolve(
        adapter_capabilities(google_interactions, "chat"), full_model,
    )
    assert chat_google.supports_input("pdf")
    assert chat_google.supports_input("video")
    assert chat_google.supports_tool_calling()

    # Non-chat roles (compaction, judge) disable tool_calling via adapter.
    compaction = ModelCapabilities.resolve(
        adapter_capabilities(responses, "compaction"), full_model,
    )
    assert compaction.tool_calling is False
    assert not compaction.supports_tool_calling()


def test_model_server_and_model_expose_layered_capabilities(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic")
    # User declarations, endpoint evidence and adapter limits all participate.
    paths.models_file().write_text(
        '[openai.models."prism-small".capabilities]\n'
        'input = { pdf = false }\n',
    )
    directory.remember_model(
        "https://api.openai.com/v1",
        "prism-small",
        {"context_window": 65536, "capabilities": {
            "input": {"audio": True, "text": True, "pdf": True, "image": True},
            "output": {"text": True}, "tool_calling": True, "reasoning": True,
        }},
        connection=directory.connection_key("https://api.openai.com/v1", "openai", "synthetic"),
    )
    srv, _ = servers.resolve("openai/prism-small", refresh=False)
    caps = srv.capabilities
    assert caps.supports_input("text")
    assert caps.supports_input("image")
    # Generic Responses adapter disables audio; chat_completions exposes endpoint True.
    assert caps.input.audio is False and not caps.supports_input("audio")
    cc_caps = srv.capabilities_for("chat", api=chat_completions)
    assert cc_caps.supports_input("audio")
    # Explicit user False beats published True.
    assert caps.input.pdf is False and not caps.supports_input("pdf")
    assert caps.supports_reasoning()
    assert caps.supports_tool_calling()
    assert caps.context_window == srv.context_window

    # Model wrapper delegates to server capabilities per role.
    model = servers.Model("openai/prism-small", client=object(), timeout=5)
    assert model.capabilities == caps
    assert model.capabilities_for("compaction").tool_calling is False


def test_models_toml_validates_capabilities_schema():
    paths.models_file().write_text(
        '[mine]\nurl = "http://localhost:8080/v1"\ncontext_window = 8192\n'
        '[mine.capabilities]\ninput = { hologram = true }\n',
    )
    with pytest.raises(servers.ModelServerError, match="unknown modality"):
        servers.table()

    paths.models_file().write_text(
        '[mine]\nurl = "http://localhost:8080/v1"\ncontext_window = 8192\n'
        '[mine.capabilities]\nreasoning = "yes"\n',
    )
    servers.CACHE.clear()
    with pytest.raises(servers.ModelServerError, match="must be a boolean"):
        servers.table()


# ----------------------------------- directory format upgrades and Google


def test_directory_retries_after_an_interrupted_cache_write(monkeypatch):
    class CacheWriteInterrupted(BaseException):
        pass

    url = "https://models.example.test/v1"
    models = [{"id": "example-model", "context_window": 65_536}]
    cache_path = directory.windows_file()
    identity = (cache_path, directory.endpoint(url), "example", None, None,
                directory.connection_key(url, "example", "test-key"))
    fetches = []
    replies = []
    write_whole = paths.write_whole

    def fetch(url, key, api, *, documents):
        fetches.append(url)
        return models

    def interrupt_once(path, data):
        assert path == cache_path
        if not replies:
            _, listing = directory._listings[identity]
            replies.append(listing.reply)
            raise CacheWriteInterrupted()
        return write_whole(path, data)

    monkeypatch.setattr(directory, "rows", fetch)
    monkeypatch.setattr(paths, "write_whole", interrupt_once)
    with pytest.raises(CacheWriteInterrupted):
        directory.listing(url, "test-key", server="example", cached=True)

    [interrupted] = replies
    with pytest.raises(CacheWriteInterrupted):
        interrupted.result(timeout=0)
    assert identity not in directory._listings
    assert directory.listing(url, "test-key", server="example", cached=True) == models
    assert fetches == [url, url]
    assert cache_path.is_file()


@pytest.mark.parametrize("old_format", [1, 2, 3])
def test_directory_discards_obsolete_observations_and_writes_only_current_format(old_format):
    url = "http://127.0.0.1:9999/v1"
    endpoint_key = directory.endpoint_key(url)
    connection_key = directory.connection_key(url, "example", "test-key")
    cache_path = directory.windows_file()
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    legacy = {"context_window": 32_768}
    if old_format == 2:
        legacy["reasoning"] = {"supported": True, "supported_efforts": ["max"]}
    cache_path.write_text(json.dumps({
        "file_format": old_format,
        "endpoints": {endpoint_key: {"legacy-model": legacy}},
    }))
    directory._saved_reports.clear()
    assert directory.reported(url, "legacy-model").context_window is None
    assert directory.reported_efforts(connection_key, "legacy-model") is None

    directory.remember_model(url, "new-model", {
        "context_window": 65_536,
        "capabilities": {"input": {"text": True, "image": True}, "tool_calling": True},
        "reasoning": {"supported": True},
        "supported_methods": ["generateContent", "countTokens"],
    })
    saved = json.loads(cache_path.read_text())
    assert saved["file_format"] == directory.FILE_FORMAT == 4
    assert saved["connections"] == {}
    assert directory.reported(url, "legacy-model").context_window is None
    assert not directory.reported_capabilities(url, "legacy-model")
    assert "legacy-model" not in saved["shown"][endpoint_key]
    assert directory.reported(url, "new-model").context_window == 65_536
    assert directory.reported_methods(url, "new-model") == (
        "generateContent", "countTokens",
    )
    caps = directory.reported_capabilities(url, "new-model")
    assert caps["input"]["image"] is True
    assert caps["tool_calling"] is True
    assert caps["reasoning"] is True


def test_google_widened_listing_persists_methods_and_filters_chat_pickers():
    def handler(req):
        if req["path"].startswith("/v1beta/models"):
            return 200, {
                "models": [
                    {
                        "name": "models/aurora",
                        "supportedGenerationMethods": [
                            "generateContent", "countTokens",
                        ],
                        "inputTokenLimit": 1_048_576,
                        "outputTokenLimit": 65_536,
                        "thinking": True,
                    },
                    {
                        "name": "models/embed-only",
                        "supportedGenerationMethods": ["embedContent"],
                        "inputTokenLimit": 2048,
                    },
                    {
                        "name": "models/cloud-transcribe",
                        "supportedGenerationMethods": ["transcribeAudio"],
                        "inputTokenLimit": 64_000,
                    },
                ],
            }
        return 404, {"error": "not found"}

    with _HTTPFixture(handler) as srv:
        # Raw adapter list_models returns all models with supported_methods.
        raw = directory.rows(srv.v1beta_url, "gem-key", google_interactions)
        assert [row["id"] for row in raw] == [
            "aurora", "embed-only", "cloud-transcribe",
        ]
        assert raw[0]["reply_capable"] is True
        assert raw[1]["reply_capable"] is False
        assert raw[1]["supported_methods"] == ["embedContent"]

        # Chat picker listing (reply_only=True default) stays reply-capable only.
        chat_rows = directory.listing(
            srv.v1beta_url, "none", server="custom_google", api=google_interactions,
        )
        assert [row["id"] for row in chat_rows] == ["aurora"]

        # Full directory listing (reply_only=False) returns all cached models.
        all_rows = directory.listing(
            srv.v1beta_url, "none", server="custom_google", api=google_interactions,
            cached=True, reply_only=False,
        )
        assert len(all_rows) == 3

        # All models' methods were persisted to the current directory.
        assert directory.reported_methods(srv.v1beta_url, "embed-only") == (
            "embedContent",
        )
        assert directory.reported_methods(
            srv.v1beta_url, "cloud-transcribe",
        ) == ("transcribeAudio",)

        # Non-reply-capable model resolves reply_capable=False for chat role.
        entry = {
            "url": srv.v1beta_url,
            "reply_api": "google_interactions",
            "context_window": 2048,
        }
        embed_srv = servers.ModelServer(
            "custom_google", entry, "embed-only", refresh=False,
        )
        assert embed_srv.capabilities.reply_capable is False
        assert not embed_srv.capabilities.is_reply_capable()
        assert embed_srv.capabilities.output.text is False
        assert embed_srv.capabilities.tool_calling is False


# --------------------- chat_completions: context_window, OpenRouter, Ollama


def test_context_window_field_and_openrouter_architecture_parsing():
    def metadata(name, seen):
        if name == "generic-cw":
            return {"context_window": 64_000}
        if name == "loaded-llama":
            return {
                "owned_by": "llamacpp",
                "context_window": 262_144,
                "meta": {"n_ctx": 32_768},
            }
        if name == "unloaded-llama":
            return {
                "owned_by": "llamacpp",
                "context_window": 262_144,
                "meta": {},
            }
        if name == "or-vision":
            return {
                "context_length": 200_000,
                "architecture": {
                    "modality": "text+image->text",
                    "input_modalities": ["text", "image", "file"],
                    "output_modalities": ["text"],
                },
                "supported_parameters": ["tools", "reasoning", "temperature"],
                "reasoning": {"supported": True},
            }
        if name == "or-legacy":
            return {
                "context_length": 16_000,
                "architecture": {"modality": "text+audio->text"},
                "supported_parameters": ["temperature"],
            }
        return {}

    models = ["generic-cw", "loaded-llama", "unloaded-llama", "or-vision", "or-legacy"]
    with FakeServer(models=models, model_metadata=metadata) as srv:
        listed = {
            row["id"]: row
            for row in directory.listing(srv.url, "none", server="or", api=chat_completions)
        }
        # "context_window" accepted without overriding loaded-window precedence.
        assert listed["generic-cw"]["context_window"] == 64_000
        assert listed["loaded-llama"]["context_window"] == 32_768
        assert listed["unloaded-llama"]["context_window"] is None
        assert listed["unloaded-llama"]["context_reported_on_load"] is True

        # OpenRouter architecture.* + supported_parameters parsed & persisted.
        or_caps = listed["or-vision"]["capabilities"]
        assert or_caps["input"] == {
            "text": True, "image": True, "audio": False, "video": False, "pdf": True,
        }
        assert or_caps["output"]["text"] is True
        assert or_caps["tool_calling"] is True
        assert or_caps["reasoning"] is True

        legacy_caps = listed["or-legacy"]["capabilities"]
        assert legacy_caps["input"]["audio"] is True
        assert legacy_caps["input"]["image"] is False
        assert legacy_caps["tool_calling"] is False

        # Persisted metadata feeds ModelCapabilities cleanly.
        entry = {"url": srv.url, "api": "chat_completions"}
        ms_cc = servers.ModelServer("or", entry, "or-vision", refresh=False)
        assert ms_cc.capabilities.supports_input("image")
        # Chat Completions adapter supports PDF when the model reports file input.
        assert ms_cc.capabilities.supports_input("pdf")
        assert ms_cc.capabilities.input.video is False
        # Responses adapter ALSO supports PDF.
        assert ms_cc.capabilities_for("chat", api=responses).supports_input("pdf")


def test_ollama_show_lazy_per_selected_model_cached_and_negative_404():
    local.clear_show_cache()

    def ollama_handler(req):
        if req["method"] == "GET" and req["path"] == "/v1/models":
            return 200, {
                "object": "list",
                "data": [
                    {"id": f"m{i}", "object": "model", "owned_by": "library"}
                    for i in range(6)
                ],
            }
        if req["method"] == "POST" and req["path"] == "/api/show":
            model = (req["body"] or {}).get("model")
            if model == "m1":
                return 200, {
                    "parameters": "temperature 0.7\nnum_ctx 32768\n",
                    "model_info": {"fixture.context_length": 131_072},
                    "capabilities": ["completion", "vision", "tools", "thinking"],
                }
            if model == "m2":
                return 200, {
                    "model_info": {"llama.context_length": 65_536},
                    "capabilities": ["completion"],
                }
            return 404, {"error": f"model '{model}' not found"}
        return 404, {"error": "not found"}

    with _HTTPFixture(ollama_handler) as srv:
        # 1. list_models NEVER calls /api/show (zero O(N) probes).
        listed = directory.rows(srv.url, "none", chat_completions)
        assert len(listed) == 6
        assert [r["path"] for r in srv.requests] == ["/v1/models"]

        # 2. Selecting m1 queries /api/show lazily once, parses num_ctx + caps.
        paths.models_file().write_text(
            f'[myollama]\nurl = "{srv.url}"\nsupports_model_show = true\n',
        )
        server, _ = servers.resolve("myollama/m1", check_endpoint=True)
        assert server.context_window == 32_768
        assert server.capabilities.supports_input("image")
        assert server.capabilities.supports_tool_calling()
        assert server.capabilities.supports_reasoning()
        show_calls = [r for r in srv.requests if r["path"] == "/api/show"]
        assert len(show_calls) == 1 and show_calls[0]["body"] == {"model": "m1"}

        # 3. Second resolve reuses cached /api/show with zero extra HTTP calls.
        server_again, _ = servers.resolve("myollama/m1", check_endpoint=True)
        assert server_again.context_window == 32_768
        assert len([r for r in srv.requests if r["path"] == "/api/show"]) == 1

        # 4. Missing model returns 404 -> negative-cached per-model only.
        assert local.show_model(srv.url, "ghost") is None
        assert local.show_model(srv.url, "ghost") is None
        ghost_calls = [
            r for r in srv.requests
            if r["path"] == "/api/show" and r["body"] == {"model": "ghost"}
        ]
        assert len(ghost_calls) == 1

        # 5. Another real model (m2) on the same Ollama endpoint still works.
        m2_meta = local.show_model(srv.url, "m2")
        assert m2_meta["context_window"] == 65_536
        assert m2_meta["capabilities"]["input"]["image"] is False
        assert m2_meta["capabilities"]["tool_calling"] is False

    # 6. Non-Ollama server returning route-level 404 memoizes endpoint-wide.
    local.clear_show_cache()
    route_404_hits = []

    def non_ollama_transport(request):
        route_404_hits.append(str(request.url))
        return httpx2.Response(404, json={"detail": "Not Found"})

    transport = httpx2.MockTransport(non_ollama_transport)
    assert local.show_model(
        "http://non-ollama.local/v1", "model-a", transport=transport,
    ) is None
    assert local.show_model(
        "http://non-ollama.local/v1", "model-b", transport=transport,
    ) is None
    assert len(route_404_hits) == 1


# ----------------------------------------- Shared utility registries & helper


def test_auto_prefers_active_server_over_keyless_with_environment_keys(monkeypatch, discovered):
    assert "google_search" in SEARCH_APIS
    assert isinstance(STT_APIS, dict)
    assert isinstance(TTS_APIS, dict)
    assert isinstance(IMAGE_APIS, dict)
    assert isinstance(VIDEO_APIS, dict)

    shipped = servers.catalog()
    assert shipped["google"]["search_api"] == "google_search"
    assert "search_model" not in shipped["google"]
    assert servers.utility_table()["google"]["search_model"] == "aurora"

    # Verify shared helper works uniformly for future media routes (e.g. stt).
    class FakeSTT:
        NAME = "fake_stt"
        REQUIRES_MODEL = False

        @staticmethod
        def endpoint(base_url):
            return base_url.rstrip("/") + "/audio/transcriptions"

    class FakeLocalSTT:
        NAME = "local_stt"
        TITLE = "Local STT"
        URL = ""

    monkeypatch.setitem(STT_APIS, "fake_stt", FakeSTT)
    monkeypatch.setattr(
        "components.model.apis.UTILITY_CAPABILITIES",
        {
            **__import__(
                "components.model.apis", fromlist=["UTILITY_CAPABILITIES"],
            ).UTILITY_CAPABILITIES,
            "stt": ("stt_api", "stt_model", STT_APIS, (FakeLocalSTT,)),
        },
    )
    table = {
        "provider_a": {
            "title": "Provider A",
            "url": "https://a.example/v1",
            "stt_api": "fake_stt",
        },
        "provider_b": {
            "title": "Provider B",
            "url": "https://b.example/v1",
            "stt_api": "fake_stt",
        },
    }
    found = discover_utility_services(
        "stt", table, lambda name, entry: "environment",
    )
    assert set(found) == {"provider_a", "provider_b", "local_stt"}
    # An environment key alone is eligible only on the active server or by pin.
    svc, _ = select_utility_service(found, "provider_a", "auto")
    assert svc.name == "provider_a"
    fallback, _ = select_utility_service(found, "other_server", "auto")
    assert fallback.name == "local_stt"
    none_off, _ = select_utility_service(found, "provider_a", "off")
    assert none_off is None


def test_first_party_capabilities_and_media_api_fields(discovered, monkeypatch):
    # The last directory provides modalities and tools without a new request.
    sol, _ = servers.resolve("openai/prism", refresh=False)
    assert sol.capabilities.supports_input("text")
    assert sol.capabilities.supports_input("image")
    assert sol.capabilities.supports_input("pdf")
    assert sol.capabilities.supports_output("text")
    assert sol.capabilities.supports_tool_calling()

    mini, _ = servers.resolve("openai/prism-small", refresh=False)
    assert mini.capabilities.supports_input("image")
    assert mini.capabilities.supports_input("pdf")
    assert mini.capabilities.supports_tool_calling()

    classic = servers.ModelServer(
        "openai", servers.catalog()["openai"], "classic-0613", refresh=False,
    )
    assert classic.capabilities.supports_input("text")
    assert classic.capabilities.input.image is False
    assert classic.capabilities.input.pdf is False

    audio_m = servers.ModelServer(
        "openai",
        servers.catalog()["openai"],
        "speech-preview",
        refresh=False,
    )
    assert audio_m.capabilities.supports_input("audio")
    # Chat Completions adapter does not declare audio output, so effective is False.
    assert not audio_m.capabilities.supports_output("audio")

    neon, _ = servers.resolve("google/aurora", refresh=False)
    assert neon.capabilities.supports_input("text")
    assert neon.capabilities.supports_input("image")
    assert neon.capabilities.supports_input("audio")
    assert neon.capabilities.supports_input("video")
    assert neon.capabilities.supports_input("pdf")
    assert neon.capabilities.supports_tool_calling()

    ds, _ = servers.resolve("deepseek/swift", refresh=False)
    assert ds.capabilities.supports_input("text")
    assert ds.capabilities.supports_input("image")
    assert ds.capabilities.supports_tool_calling()
    assert not any(ds.capabilities.supports_input(kind) for kind in ("audio", "video", "pdf"))
    pro, _ = servers.resolve("deepseek/swift-pro", refresh=False)
    assert pro.capabilities.input.image is False

    # Unknown OpenRouter models stay unknown (unavailable) until metadata arrives.
    or_srv = servers.ModelServer(
        "openrouter",
        {**servers.catalog()["openrouter"], "context_window": 32768},
        "vendor/unknown-model",
        refresh=False,
    )
    assert or_srv.capabilities.input.image is None
    assert not or_srv.capabilities.supports_input("image")

    # servers.py accepts and validates stt/tts/image/video_api & model fields.
    from components.model.apis import IMAGE_APIS, STT_APIS, TTS_APIS, VIDEO_APIS

    monkeypatch.setitem(STT_APIS, "test_stt", object())
    monkeypatch.setitem(TTS_APIS, "test_tts", object())
    monkeypatch.setitem(IMAGE_APIS, "test_img", object())
    monkeypatch.setitem(VIDEO_APIS, "test_vid", object())
    paths.models_file().write_text(
        '[media_srv]\n'
        'url = "https://media.example/v1"\n'
        'context_window = 32768\n'
        'stt_api = "test_stt"\n'
        'stt_model = "stt-1"\n'
        'stt_live_model = "stt-live-1"\n'
        'tts_api = "test_tts"\n'
        'tts_model = "fixture-voice"\n'
        'image_api = "test_img"\n'
        'image_model = "img-1"\n'
        'video_api = "test_vid"\n'
        'video_model = "vid-1"\n',
    )
    servers.CACHE.clear()
    loaded = servers.table()
    assert loaded["media_srv"]["stt_api"] == "test_stt"
    assert loaded["media_srv"]["tts_model"] == "fixture-voice"
    assert loaded["media_srv"]["video_model"] == "vid-1"

    # Unregistered media API name is rejected cleanly.
    paths.models_file().write_text(
        '[bad_media]\n'
        'url = "https://media.example/v1"\n'
        'context_window = 32768\n'
        'stt_api = "not_registered"\n',
    )
    servers.CACHE.clear()
    with pytest.raises(servers.ModelServerError, match="stt_api"):
        servers.table()
