"""Offline tests for TTS_APIS (OpenAI Realtime WS, compat, Google, DeepSeek)
and the permission-gated `generate_speech` tool."""

import base64
import json
from types import SimpleNamespace

import httpx2
import pytest
from credential_fixtures import utility_service

from components.media import tools as media_tools, transcribe
from components.media.speech import SpeechError, SpeechManager
from components.model.apis import TTS_APIS
from components.model.apis.tts import (
    DeepSeekSpeech,
    GoogleSpeech,
    OpenAISpeech,
    OpenAISpeechCompat,
    TTSError,
    pcm16_to_wav,
)
from components.permissions.approval import crossing_of


@pytest.mark.parametrize("api", [OpenAISpeechCompat, GoogleSpeech, DeepSeekSpeech])
def test_http_tts_errors_preserve_both_structured_fields(api):
    service = utility_service(
        "speech", "Speech", "https://speech.example/api", api, "tts", "sensitive-key",
    )
    transport = httpx2.MockTransport(lambda request: httpx2.Response(
        429,
        json={"error": {"code": "sensitive-key", "message": "slow\nsensitive-key"}},
    ))
    with pytest.raises(TTSError) as error:
        api.synthesize(service, "Read this", transport=transport)
    assert str(error.value) == (
        "HTTP 429 (Too Many Requests). sensitive-key · slow sensitive-key"
    )


def test_http_tts_preserves_provider_spellings():
    service = utility_service(
        "speech", "Speech", "https://speech.example/api", OpenAISpeechCompat,
        "tts", "fixture/voice/key",
    )
    reflected = (
        r"fixture%2fvoice%2Fkey, fixture\/voice\/key, "
        r"fixture/voice\/key and fixture\/voice/key"
    )
    transport = httpx2.MockTransport(lambda request: httpx2.Response(
        403, json={"error": {"code": reflected, "message": reflected + " none"}},
    ))
    with pytest.raises(TTSError) as error:
        service.api.synthesize(service, "Read this", transport=transport)
    assert str(error.value) == (
        f"HTTP 403 (Forbidden). {reflected} · {reflected} none"
    )


@pytest.mark.parametrize(
    "status, payload, message",
    [
        (502, {"content": b"<html>proxy-secret</html>"}, "HTTP 502 (Bad Gateway)."),
        (502, {"json": "scalar-secret"}, "HTTP 502 (Bad Gateway)."),
        (502, {}, "HTTP 502 (Bad Gateway)."),
        (502, {"json": {"error": "none available"}},
         "HTTP 502 (Bad Gateway). none available"),
        (307, {"json": {"error": "redirect body"}},
         "HTTP 307. The speech service redirected the request."),
    ],
)
def test_http_tts_uses_only_json_objects_and_keeps_the_no_key_word(
    status, payload, message,
):
    service = utility_service(
        "speech", "Speech", "https://speech.example/speech",
        OpenAISpeechCompat, "tts", "none",
    )

    def handler(request):
        return httpx2.Response(
            status, headers={"X-Private": "header-secret", "Location": "https://other"},
            **payload,
        )

    with pytest.raises(TTSError) as error:
        OpenAISpeechCompat.synthesize(
            service, "Read this", transport=httpx2.MockTransport(handler),
        )
    assert str(error.value) == message


class _FakeWS:
    def __init__(self, events, sent_log, captured_calls):
        self._events = list(events)
        self._sent = sent_log
        self._calls = captured_calls

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def send(self, payload):
        self._sent.append(json.loads(payload))

    def recv(self, timeout=None):
        if not self._events:
            return None
        return json.dumps(self._events.pop(0))

    def close(self):
        pass


@pytest.mark.parametrize(
    "failure", ["event", "done", "reason", "connector_os", "connector_value"],
)
def test_realtime_speech_failures_are_safe_in_listen_and_tool(monkeypatch, failure):
    key = "realtime-fixture/key"
    message = f"Provider denied {key}\r\n" + "detail " * 150
    events = [{"type": "error", "error": {"code": key, "message": message}}]
    if failure in ("done", "reason"):
        details = {"reason": f"denied\n{key}"}
        if failure == "done":
            details["error"] = {"message": message}
        events = [{"type": "response.done", "response": {
            "status": f"failed\n{key}", "status_details": details,
        }}]

    def connector(url, **kwargs):
        if failure == "connector_os":
            raise OSError(f"private-connector-marker {key}")
        if failure == "connector_value":
            raise ValueError(f"private-connector-marker {key}")
        return _FakeWS(events, [], [])

    service = utility_service(
        "openai", "OpenAI", "wss://speech.example/realtime",
        OpenAISpeech, "realtime", key,
    )
    services = {"openai": service}
    manager = SpeechManager(ws_connect=connector, services_provider=lambda: services)

    def no_cache(entry):
        pytest.fail("a speech error cannot create a cache entry")

    with pytest.raises(SpeechError) as listen_error:
        manager.synthesize_reply(
            sid="speech-session", reply_entry_id="reply", text="Read this",
            model="openai/fixture", tts_service="auto",
            session_attachments=SimpleNamespace(), read_records=list,
            prepare_cache_writer=lambda: None, append_cache_entry=no_cache,
        )
    monkeypatch.setattr(media_tools, "available_media_services", lambda cap: services)
    media = transcribe.Media(model_server="openai")
    media.ws_connect = connector
    result = media_tools.generate_speech("Read this", media=media)
    assert result.failed
    diagnostic = str(listen_error.value)
    assert diagnostic in result.text
    assert len(diagnostic) <= 600
    assert len(diagnostic.splitlines()) == len(result.text.splitlines()) == 1
    assert "private-connector-marker" not in result.text
    if failure in ("event", "done", "reason"):
        assert key in diagnostic
        assert "denied" in diagnostic.lower()


def test_tts_registry_includes_all_four_adapters():
    assert set(TTS_APIS) == {
        "openai_speech",
        "openai_speech_compat",
        "google_speech",
        "deepseek_speech",
    }


def test_openai_realtime_tts_single_turn_pcm16_to_wav():
    sent = []
    calls = []
    pcm1 = b"\x01\x00\x02\x00" * 100
    pcm2 = b"\x03\x00\x04\x00" * 100
    events = [
        {"type": "session.updated"},
        {
            "type": "response.output_audio.delta",
            "delta": base64.b64encode(pcm1).decode("ascii"),
        },
        {
            "type": "response.audio.delta",
            "delta": base64.b64encode(pcm2).decode("ascii"),
        },
        {"type": "response.done", "response": {"status": "completed"}},
    ]

    def fake_ws(url, **kwargs):
        calls.append((url, kwargs))
        return _FakeWS(events, sent, calls)

    svc = utility_service(
        "openai",
        "OpenAI",
        OpenAISpeech.endpoint("https://api.openai.com/v1"),
        OpenAISpeech,
        model="studio-realtime-small",
        key="sk-test-secret",
    )
    resp = OpenAISpeech.synthesize(svc, "Hello world", voice="nova", ws_connect=fake_ws)
    assert resp.media_type == "audio/wav"
    assert resp.audio.startswith(b"RIFF")
    assert b"WAVE" in resp.audio[:16]
    assert resp.model == "studio-realtime-small"
    assert resp.voice == "nova"
    assert calls[0][0] == "wss://api.openai.com/v1/realtime?model=studio-realtime-small"
    assert calls[0][1]["additional_headers"]["Authorization"] == "Bearer sk-test-secret"
    assert [m["type"] for m in sent] == [
        "session.update",
        "conversation.item.create",
        "response.create",
    ]
    # Assert GA Realtime schema and forbid retired Beta keys.
    sess_payload = sent[0]["session"]
    assert sess_payload["type"] == "realtime"
    assert sess_payload["output_modalities"] == ["audio"]
    assert "voice" not in sess_payload
    assert sess_payload["instructions"]
    assert sess_payload["audio"]["output"]["voice"] == "nova"
    assert sess_payload["audio"]["output"]["format"] == {
        "type": "audio/pcm",
        "rate": 24000,
    }
    resp_payload = sent[2]["response"]
    assert resp_payload["output_modalities"] == ["audio"]
    assert "modalities" not in resp_payload
    assert "voice" not in resp_payload
    assert resp_payload["instructions"]
    assert resp_payload["audio"]["output"]["voice"] == "nova"
    assert resp_payload["audio"]["output"]["format"] == {
        "type": "audio/pcm",
        "rate": 24000,
    }


def test_openai_realtime_tts_stalled_socket_times_out():
    class _StalledWS(_FakeWS):
        def recv(self, timeout=None):
            import time as _time
            _time.sleep(min(0.02, float(timeout or 0.02)))
            raise TimeoutError()

    svc = utility_service(
        "openai",
        "OpenAI",
        OpenAISpeech.endpoint("https://api.openai.com/v1"),
        OpenAISpeech,
        model="studio-realtime-small",
        key="sk-test-secret",
    )
    with pytest.raises(TTSError, match="gave no response"):
        OpenAISpeech.synthesize(
            svc,
            "Hello stalled socket",
            seconds=0.05,
            ws_connect=lambda url, **kw: _StalledWS([], [], []),
        )


def test_openai_speech_compat_posts_v1_audio_speech():
    seen = {}
    wav = pcm16_to_wav(b"\x00\x00" * 200, sample_rate=24000)

    def handler(request):
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content)
        return httpx2.Response(
            200, content=wav, headers={"content-type": "audio/wav"},
        )

    svc = utility_service(
        "custom",
        "Custom TTS",
        OpenAISpeechCompat.endpoint("http://localhost:8000/v1"),
        OpenAISpeechCompat,
        model="kokoro-1",
        key="k-local",
    )
    resp = OpenAISpeechCompat.synthesize(
        svc, "Speak compat", voice="alloy", transport=httpx2.MockTransport(handler),
    )
    assert seen["url"] == "http://localhost:8000/v1/audio/speech"
    assert seen["body"]["model"] == "kokoro-1"
    assert seen["body"]["input"] == "Speak compat"
    assert resp.audio == wav
    assert resp.media_type == "audio/wav"


def test_google_speech_wraps_pcm_inline_data_to_wav():
    seen = {}
    pcm = b"\x05\x00\x06\x00" * 160

    def handler(request):
        seen["url"] = str(request.url)
        seen["key"] = request.headers.get("x-goog-api-key")
        seen["body"] = json.loads(request.content)
        return httpx2.Response(200, json={
            "candidates": [{
                "content": {
                    "parts": [{
                        "inlineData": {
                            "mimeType": "audio/L16;codec=pcm;rate=24000",
                            "data": base64.b64encode(pcm).decode("ascii"),
                        },
                    }],
                },
            }],
        })

    svc = utility_service(
        "google",
        "Google Gemini",
        GoogleSpeech.endpoint("https://generativelanguage.googleapis.com/v1beta"),
        GoogleSpeech,
        model="cloud-tts",
        key="g-secret",
    )
    resp = GoogleSpeech.synthesize(
        svc, "Hi Gemini", transport=httpx2.MockTransport(handler),
    )
    assert seen["url"].endswith("/models/cloud-tts:generateContent")
    assert seen["key"] == "g-secret"
    assert seen["body"]["generationConfig"]["responseModalities"] == ["AUDIO"]
    assert resp.media_type == "audio/wav"
    assert resp.audio.startswith(b"RIFF")


def test_deepseek_speech_sends_no_model_and_filter_markdown():
    seen = {}
    wav = pcm16_to_wav(b"\x01\x00" * 200, sample_rate=24000)

    def handler(request):
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content)
        return httpx2.Response(
            200, content=wav, headers={"content-type": "audio/wav"},
        )

    svc = utility_service(
        "deepseek",
        "DeepSeek",
        DeepSeekSpeech.endpoint("https://api.deepseek.com"),
        DeepSeekSpeech,
        model=None,
        key="ds-secret",
    )
    resp = DeepSeekSpeech.synthesize(
        svc, "**Bold** hello", transport=httpx2.MockTransport(handler),
    )
    assert seen["url"] == "https://api.deepseek.com/v1/tools/tts"
    assert "model" not in seen["body"]
    assert seen["body"]["voice_id"] == "stella"
    assert seen["body"]["format"] == "wav"
    assert seen["body"]["filter_markdown"] is True
    assert resp.audio == wav
    assert resp.model is None


def test_generate_speech_respects_auto_source_and_permissions(
    monkeypatch,
):
    assert crossing_of("generate_speech", {"text": "hi"}) is not None

    wav = pcm16_to_wav(b"\x01\x00" * 100, sample_rate=24000)
    ds_svc = utility_service(
        "deepseek", "DeepSeek", "https://api.deepseek.com/v1/tools/tts",
        DeepSeekSpeech, None, "ds-key",
    )
    monkeypatch.setattr(
        media_tools, "available_media_services", lambda cap: {"deepseek": ds_svc},
    )

    # Under auto with openai model, deepseek paid TTS must NOT bill silently.
    media = transcribe.Media(
        transport=httpx2.MockTransport(
            lambda req: httpx2.Response(
                200, content=wav, headers={"content-type": "audio/wav"},
            )
        ),
        model_server="openai",
    )
    refused = media_tools.generate_speech("Hello", media=media)
    assert refused.failed is True
    assert "No text-to-speech" in refused.output

    # Switching model_server to deepseek succeeds and returns reference deliverable.
    media.model_server = "deepseek"
    ok = media_tools.generate_speech("Hello", media=media)
    assert ok.failed is False
    assert ok.fields["service"] == "deepseek"
    assert len(ok.entries) == 1
    assert ok.entries[0].type == "attachments/file"
    assert ok.entries[0].get("delivery") == "reference"
    assert ok.entries[0].get("media_type") == "audio/wav"
