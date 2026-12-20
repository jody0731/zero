"""Offline tests for live WS dictation (OpenAI item_id ordering, Google Gemini
Live interim/final without turnComplete), bounded same-route batch fallback,
pre-session frozen draft routing, owner scoping, and inactivity timeout."""

import base64
import json
import queue
import threading
import time
from types import SimpleNamespace

import httpx2
import pytest
from credential_fixtures import utility_service
from websockets.datastructures import Headers
from websockets.exceptions import InvalidStatus
from websockets.http11 import Response

from paths import Paths
from components.media.dictation import DictationError, DictationManager
from components.media.service import MediaService
from components.model.apis.stt import DeepSeekAudio, GoogleAudio, OpenAIAudio, STTError
from components.model.apis.stt_live import (
    GoogleLiveSTT,
    OpenAIItemOrderTracker,
    OpenAILiveSTT,
    resample_pcm16_mono,
)
from server.services import Principal, Refused


@pytest.mark.parametrize("provider, batch, live", [
    ("openai", OpenAIAudio, OpenAILiveSTT), ("google", GoogleAudio, GoogleLiveSTT),
])
@pytest.mark.parametrize("status, nested_body", [(403, False), (None, False),
                                                (403, True)])
def test_live_handshake_failure_warns_once_and_preserves_dictation_start_reply(
    provider, batch, live, status, nested_body, capsys,
):
    key = "dictation-fixture-key"
    service = utility_service(
        provider, provider.title(), batch.endpoint("https://speech.example/v1"),
        batch, model="batch-model", key=key, live_model="streaming",
    )
    connection_attempts = []

    def websocket(url, **options):
        connection_attempts.append(url)
        response = None
        if status is not None:
            body = json.dumps({"error": {
                "code": key, "message": f"denied\r\n{key}",
            }}).encode()
            if nested_body:
                body = b"[" * 4000 + b'"nested-secret"' + b"]" * 4000
            response = Response(
                status, "reason-secret",
                Headers({"X-Private": "header-secret"}),
                body=body,
            )
        raise InvalidStatus(response)

    with pytest.raises(STTError) as error:
        live(service, ws_connect=websocket).connect()
    diagnostic = str(error.value)
    if status is None:
        assert diagnostic == "Could not start live transcription (InvalidStatus)."
    elif nested_body:
        assert diagnostic == "Could not start live transcription. HTTP 403 (Forbidden)."
    else:
        assert diagnostic == (
            "Could not start live transcription. "
            f"HTTP 403 (Forbidden). {key} · denied {key}"
        )
    media = MediaService(
        ws_connect=websocket, stt_services_provider=lambda: {provider: service},
    )
    media.attach(SimpleNamespace(model=f"{provider}/fixture", config=lambda: {}, paths=Paths()))
    try:
        started = media.dictation_start({"mode": "live"})
        assert started == {
            "ok": True, "dictation_id": started["dictation_id"], "service": provider,
            "model": "batch-model", "mode": "batch", "sample_rate": 16_000,
        }
        assert started["dictation_id"].startswith("dict-")
        warning, = capsys.readouterr().err.splitlines()
        assert f"Dictation warning for {provider}: using batch mode." in warning
        assert warning.endswith(diagnostic)
        assert "header-secret" not in warning and "reason-secret" not in warning
        assert (key in warning) == (status is not None and not nested_body)

        explicit_batch = media.dictation_start({"mode": "batch"})
        assert explicit_batch["mode"] == "batch"
        assert len(connection_attempts) == 2
        assert capsys.readouterr().err == ""
    finally:
        media.shutdown()


def test_live_stt_handshake_drops_raw_body_and_keeps_http_status():
    key = "fixture-credential"
    service = utility_service(
        "openai", "OpenAI", "https://speech.example/v1",
        OpenAIAudio, model="batch-model", key=key,
    )

    def websocket(url, **options):
        raise InvalidStatus(Response(
            502, "reason-secret", Headers(),
            body=b"<html>raw websocket handshake data</html>",
        ))

    with pytest.raises(STTError) as error:
        OpenAILiveSTT(service, ws_connect=websocket).connect()
    assert str(error.value) == (
        "Could not start live transcription. HTTP 502 (Bad Gateway)."
    )


def test_keyless_batch_dictation_preserves_the_word_none(capsys):
    service = utility_service(
        "deepseek", "DeepSeek", "https://speech.example/asr", DeepSeekAudio, key="none",
    )
    manager = DictationManager(
        services_provider=lambda: {"deepseek": service},
        transport=httpx2.MockTransport(lambda request: httpx2.Response(
            200, json={"text": "none of the above"},
        )),
    )
    try:
        started = manager.start("local", model="deepseek/swift", mode="batch")
        did = started["dictation_id"]
        manager.chunk(did, "local", seq=0, data_b64=base64.b64encode(b"\0\0").decode())
        assert manager.stop(did, "local")["text"] == "none of the above"
        assert capsys.readouterr().err == ""
    finally:
        manager.shutdown()


class _ScriptedLiveWS:
    def __init__(self, on_commit_events, on_append_events=None, *, keep_open=False):
        self.sent = []
        self._incoming = queue.Queue()
        self._on_commit = list(on_commit_events)
        self._on_append = list(on_append_events or ())
        self._keep_open = keep_open
        self.closed = False

    def send(self, payload):
        msg = json.loads(payload)
        self.sent.append(msg)
        if msg.get("type") == "input_audio_buffer.append" or "realtimeInput" in msg:
            if "audioStreamEnd" in (msg.get("realtimeInput") or {}):
                for ev in self._on_commit:
                    self._incoming.put(json.dumps(ev))
                if not self._keep_open:
                    self._incoming.put(None)
                return
            if self._on_append:
                for ev in self._on_append.pop(0):
                    self._incoming.put(json.dumps(ev))
        elif msg.get("type") == "input_audio_buffer.commit":
            for ev in self._on_commit:
                self._incoming.put(json.dumps(ev))
        elif msg.get("type") == "input_audio_buffer.clear":
            self._incoming.put(json.dumps({"type": "input_audio_buffer.cleared"}))

    def recv(self, timeout=0.25):
        if self.closed:
            return None
        try:
            return self._incoming.get(timeout=timeout)
        except queue.Empty:
            raise TimeoutError()

    def close(self):
        self.closed = True
        self._incoming.put(None)


def test_dictation_chunk_refusal_omits_the_peers_private_close_reason():
    class ClosingSocket(_ScriptedLiveWS):
        def send(self, payload):
            if self.sent:
                raise OSError("private-peer-close-marker")
            super().send(payload)

    route = utility_service(
        "openai", "OpenAI", "https://speech.example/v1/audio/transcriptions",
        OpenAIAudio, model="batch-model", key="fixture-key", live_model="streaming",
    )
    socket = ClosingSocket(on_commit_events=[])
    service = MediaService(
        ws_connect=lambda *args, **fields: socket,
        stt_services_provider=lambda: {"openai": route},
    )
    service.attach(SimpleNamespace(model="openai/fixture", config=lambda: {}, paths=Paths()))
    try:
        started = service.dictation_start({"mode": "live"})
        assert started["mode"] == "live"
        with pytest.raises(Refused) as refused:
            service.dictation_chunk({
                "dictation_id": started["dictation_id"], "seq": 0,
                "data": base64.b64encode(b"\0\0").decode(), "sample_rate": 24_000,
            })
        assert str(refused.value) == (
            "failed to send audio chunk on the live transcription connection"
        )
    finally:
        service.shutdown()


def test_openai_item_id_tracker_orders_out_of_order_completions():
    tracker = OpenAIItemOrderTracker()
    tracker.register("item_1", None)
    tracker.register("item_2", "item_1")
    tracker.add_delta("item_1", "hello")
    tracker.add_delta("item_2", "world")
    # item_2 finishes before item_1 -> must buffer until item_1 completes.
    assert tracker.complete("item_2", "world!") == []
    ready = tracker.complete("item_1", "hello")
    assert ready == [("item_1", "hello"), ("item_2", "world!")]


def test_openai_live_dictation_streams_ordered_segments_and_deltas():
    ws_ref = {}

    def fake_ws(url, **kwargs):
        ws = _ScriptedLiveWS(
            on_append_events=[[
                {
                    "type": "input_audio_buffer.committed",
                    "item_id": "i1",
                    "previous_item_id": None,
                },
                {
                    "type": "conversation.item.input_audio_transcription.delta",
                    "item_id": "i1",
                    "delta": "hel",
                },
            ]],
            on_commit_events=[
                {
                    "type": "input_audio_buffer.committed",
                    "item_id": "i2",
                    "previous_item_id": "i1",
                },
                {
                    "type": "conversation.item.input_audio_transcription.completed",
                    "item_id": "i2",
                    "transcript": "second",
                },
                {
                    "type": "conversation.item.input_audio_transcription.completed",
                    "item_id": "i1",
                    "transcript": "first",
                },
            ],
        )
        ws_ref["url"] = url
        ws_ref["ws"] = ws
        return ws

    svc = utility_service(
        "openai",
        "OpenAI",
        OpenAIAudio.endpoint("https://api.openai.com/v1"),
        OpenAIAudio,
        model="studio-transcribe",
        key="sk-live",
        live_model="studio-live-transcribe",
    )
    mgr = DictationManager(
        ws_connect=fake_ws, services_provider=lambda: {"openai": svc},
    )
    started = mgr.start(
        "local", model="openai/prism-small", stt_service="auto",
    )
    assert started["mode"] == "live"
    assert started["sample_rate"] == 24000
    assert "intent=transcription" in ws_ref["url"]
    # Assert GA Realtime transcription session.update schema (forbid Beta keys).
    first_msg = ws_ref["ws"].sent[0]
    assert first_msg["type"] == "session.update"
    assert first_msg["type"] != "transcription_session.update"
    sess_cfg = first_msg["session"]
    assert sess_cfg["type"] == "transcription"
    assert "input_audio_format" not in sess_cfg
    assert "input_audio_transcription" not in sess_cfg
    assert sess_cfg["audio"]["input"]["format"] == {
        "type": "audio/pcm",
        "rate": 24000,
    }
    assert sess_cfg["audio"]["input"]["transcription"] == {
        "model": "studio-live-transcribe",
    }
    did = started["dictation_id"]
    b64_zero = base64.b64encode(b"\x00\x00" * 16).decode()

    # Owner isolation: another owner cannot chunk or stop.
    with pytest.raises(DictationError, match="another caller"):
        mgr.chunk(did, "relayed", seq=0, data_b64=b64_zero)

    # Out-of-order seq rejected cleanly.
    with pytest.raises(DictationError, match="out-of-order"):
        mgr.chunk(did, "local", seq=2, data_b64=b64_zero)

    # 16 kHz input resamples cleanly to 24 kHz for OpenAI Realtime.
    pcm_16k = b"\x01\x00\x02\x00" * 40
    mgr.chunk(
        did, "local", seq=0,
        data_b64=base64.b64encode(pcm_16k).decode("ascii"),
        sample_rate=16000,
    )
    done = mgr.stop(did, "local")
    assert done["text"] == "first second"
    assert done["mode"] == "live"
    mgr.shutdown()


def test_google_live_dictation_emits_interim_and_final_without_turn_complete():
    ws_ref = {}

    def fake_ws(url, **kwargs):
        ws = _ScriptedLiveWS(
            on_append_events=[[
                {"serverContent": {"interimInputTranscription": {"text": "test"}}},
                {"serverContent": {"inputTranscription": {"text": "testing one"}}},
            ]],
            on_commit_events=[
                {"serverContent": {"inputTranscription": {"text": "two", "endOffset": "0.005s"}}},
            ],
        )
        ws_ref["url"] = url
        ws_ref["ws"] = ws
        return ws

    svc = utility_service(
        "google",
        "Google Gemini",
        GoogleAudio.endpoint("https://generativelanguage.googleapis.com/v1beta"),
        GoogleAudio,
        model="cloud-transcribe",
        key="g-live",
        live_model="cloud-transcribe-live",
    )
    mgr = DictationManager(
        ws_connect=fake_ws, services_provider=lambda: {"google": svc},
    )
    started = mgr.start(
        "local", model="google/aurora", stt_service="auto",
    )
    assert started["mode"] == "live"
    assert started["sample_rate"] == 16000
    assert "BidiGenerateContent" in ws_ref["url"]
    setup = ws_ref["ws"].sent[0]["setup"]
    assert setup["generationConfig"]["responseModalities"] == ["TEXT"]
    did = started["dictation_id"]
    mgr.chunk(did, "local", seq=0, data_b64=base64.b64encode(b"\x00\x00" * 80).decode())
    done = mgr.stop(did, "local")
    assert done["text"] == "testing one two"
    mgr.shutdown()


def test_pre_session_frozen_route_and_deepseek_batch_fallback():
    seen_urls = []

    def handler(request):
        seen_urls.append(str(request.url))
        return httpx2.Response(200, json={"text": "raw deepseek words"})

    ds_svc = utility_service(
        "deepseek", "DeepSeek", DeepSeekAudio.endpoint("https://api.deepseek.com"),
        DeepSeekAudio, None, "ds-key",
    )
    oai_svc = utility_service(
        "openai", "OpenAI", OpenAIAudio.endpoint("https://api.openai.com/v1"),
        OpenAIAudio, "studio-transcribe", "sk-key",
    )
    current_table = {"deepseek": ds_svc}

    mgr = DictationManager(
        transport=httpx2.MockTransport(handler),
        services_provider=lambda: dict(current_table),
    )
    # Pre-session start freezes deepseek batch route.
    started = mgr.start(
        "local", model="deepseek/swift", stt_service="auto",
    )
    assert started["service"] == "deepseek"
    assert started["mode"] == "batch"
    did = started["dictation_id"]

    # Mutate available services concurrently -> active dictation MUST NOT redirect!
    current_table.clear()
    current_table["openai"] = oai_svc

    chunk_b64 = base64.b64encode(b"\x01\x00" * 160).decode()
    mgr.chunk(did, "local", seq=0, data_b64=chunk_b64)
    done = mgr.stop(did, "local")
    assert done["service"] == "deepseek"
    assert done["text"] == "raw deepseek words"
    assert seen_urls == ["https://api.deepseek.com/v1/tools/asr"]
    mgr.shutdown()


def test_dictation_inactivity_reaper_cleans_up():
    ds_svc = utility_service(
        "deepseek", "DeepSeek", DeepSeekAudio.endpoint("https://api.deepseek.com"),
        DeepSeekAudio, None, "ds-key",
    )
    mgr = DictationManager(
        inactivity_seconds=0.05,
        services_provider=lambda: {"deepseek": ds_svc},
    )
    started = mgr.start(
        "local", model="deepseek/swift", stt_service="auto",
    )
    did = started["dictation_id"]
    # 128-bit opaque dictation_id; busy_with never exposes the raw ID.
    assert did.startswith("dict-") and len(did) == len("dict-") + 32
    busy_entries = mgr.busy_with().get("dictation", ())
    assert busy_entries == ["active-1"]
    assert did not in busy_entries
    time.sleep(0.12)
    mgr.reap_inactive()
    assert mgr.busy_with() == {}
    with pytest.raises(DictationError, match="already ended"):
        mgr.chunk(did, "local", seq=0, data_b64=base64.b64encode(b"\x00\x00").decode())
    mgr.shutdown()


def test_pcm16_resampler_scales_length():
    src = b"\x00\x00\x10\x00" * 100
    dst = resample_pcm16_mono(src, 16000, 24000)
    assert len(dst) == 300 * 2


@pytest.mark.parametrize("url", ["ssh://GPU-Box/9000/v1", "http://127.0.0.1:9000/v1"])
def test_batch_transcription_never_opens_a_live_connection(url):
    route = utility_service("local", "Local", url, OpenAIAudio, model="batch", keyless=True)
    manager = DictationManager(
        services_provider=lambda: {"local": route},
        ws_connect=lambda *args, **kw: pytest.fail("unexpected direct websocket"),
    )
    try:
        started = manager.start("local", stt_service="local")
        assert started["mode"] == "batch"
    finally:
        manager.shutdown()


def live_manager(socket):
    service = utility_service(
        "openai", "OpenAI", "https://speech.example/v1", OpenAIAudio,
        model="batch", key="fixture-key", live_model="streaming",
    )
    return DictationManager(
        ws_connect=lambda *args, **kw: socket, services_provider=lambda: {"openai": service},
    )


@pytest.mark.parametrize("failure", ["commit", "upstream", "timeout", "incomplete"])
def test_unfinished_dictation_never_succeeds_on_send(failure):
    class Socket(_ScriptedLiveWS):
        def send(self, payload):
            if json.loads(payload).get("type") == "input_audio_buffer.commit":
                if failure == "commit":
                    raise OSError("commit failed")
                if failure == "timeout":
                    return
            super().send(payload)

    socket = Socket(
        on_append_events=[[{
            "type": "conversation.item.input_audio_transcription.delta",
            "item_id": "a", "delta": "unfinished",
        }]],
        on_commit_events=[{"type": "error", "error": {"message": "upstream error"}}]
        if failure == "upstream" else [],
    )
    manager = live_manager(socket)
    try:
        did = manager.start("local", stt_service="openai")["dictation_id"]
        reader = manager.subscribe(did, "local")
        manager.chunk(did, "local", seq=0, data_b64="AAA=")
        assert reader.get(2)["text"] == "unfinished"
        with pytest.raises(DictationError):
            manager.stop(did, "local", drain_seconds=0.4)
        assert reader.get(2)["bye"] == "error"
        assert socket.closed
    finally:
        manager.shutdown()


@pytest.mark.parametrize("failed", [False, True])
def test_slow_subscriber_gets_every_final_and_terminal_event(failed):
    events = [
        {"type": "conversation.item.input_audio_transcription.completed",
         "item_id": str(i), "transcript": f"segment {i}"}
        for i in range(1000)
    ]
    events = [frame for item in events for frame in (
        {"type": "input_audio_buffer.committed", "item_id": item["item_id"]}, item,
    )]
    if failed:
        events.append({"type": "error", "error": {"message": "upstream error"}})
    manager = live_manager(_ScriptedLiveWS(on_commit_events=events))
    try:
        did = manager.start("local", stt_service="openai")["dictation_id"]
        reader = manager.subscribe(did, "local")
        if failed:
            with pytest.raises(DictationError):
                manager.stop(did, "local")
        else:
            assert manager.stop(did, "local")["text"].endswith("segment 999")
        for stream in (reader, manager.subscribe(did, "local")):
            for i in range(1000):
                event = stream.get(1)
                assert event["text"] == f"segment {i}"
                assert "full_text" not in event
            assert stream.get(1)["bye"] == ("error" if failed else "done")
        assert sum(len(str(v)) for v in reader.transcript.segments) < 100_000
    finally:
        manager.shutdown()


@pytest.mark.parametrize("ending", ["acknowledged", "before-final", "disconnected"])
def test_stop_waits_for_the_final_audio_boundary_after_a_delayed_commit(ending):
    # Both server commits arrive after Stop, with the first segment fully
    # drained before any indication that another one is coming.
    frames = [
        {"type": "input_audio_buffer.committed", "item_id": "a"},
        {"type": "conversation.item.input_audio_transcription.completed",
         "item_id": "a", "transcript": "send"},
    ]
    if ending != "disconnected":
        frames.append({"type": "input_audio_buffer.committed", "item_id": "b", "previous_item_id": "a"})
        last = {"type": "conversation.item.input_audio_transcription.completed",
                "item_id": "b", "transcript": "nothing"}
        if ending == "acknowledged":
            frames.append(last)

    class Socket(_ScriptedLiveWS):
        def send(self, payload):
            super().send(payload)
            kind = json.loads(payload)["type"]
            if kind == "input_audio_buffer.commit" and ending == "disconnected":
                self._incoming.put(None)
            if kind == "input_audio_buffer.clear" and ending == "before-final":
                self._incoming.put(json.dumps(last))

    socket = Socket(frames)
    manager = live_manager(socket)
    try:
        did = manager.start("local", stt_service="openai")["dictation_id"]
        reader = manager.subscribe(did, "local")
        manager.chunk(did, "local", seq=0, data_b64="AAA=")
        if ending == "disconnected":
            with pytest.raises(DictationError):
                manager.stop(did, "local")
            assert reader.get(1)["text"] == "send"
            assert reader.get(1)["bye"] == "error"
        else:
            assert manager.stop(did, "local")["text"] == "send nothing"
            assert [reader.get(1)["text"] for _ in range(3)] == ["send", "nothing", "send nothing"]
    finally:
        manager.shutdown()


@pytest.mark.parametrize("ending", ["closed", "old-turn", "late-text", "covered", "old-offset"])
def test_google_stop_requires_evidence_for_last_audio(ending):
    frames = [] if ending == "closed" else [{"serverContent": {"turnComplete": True}}]
    if ending in ("late-text", "covered", "old-offset"):
        final = {"text": "nothing"}
        if ending != "late-text":
            final["endOffset"] = "0.020s" if ending == "covered" else "0.010s"
        frames.append({"serverContent": {"inputTranscription": final}})
    socket = _ScriptedLiveWS(frames, [[{"serverContent": {"inputTranscription": {"text": "send"}}}]])
    svc = utility_service("google", "Google", GoogleAudio.endpoint("https://speech.example/v1beta"),
                          GoogleAudio, model="batch", key="fixture", live_model="live")
    manager = DictationManager(ws_connect=lambda *a, **kw: socket, services_provider=lambda: {"google": svc})
    try:
        did = manager.start("local", stt_service="google")["dictation_id"]
        reader = manager.subscribe(did, "local")
        pcm = base64.b64encode(b"\x00\x00" * 160).decode()
        manager.chunk(did, "local", seq=0, data_b64=pcm)
        assert reader.get(1)["text"] == "send"
        manager.chunk(did, "local", seq=1, data_b64=pcm)
        if ending == "covered":
            assert manager.stop(did, "local")["text"] == "send nothing"
            assert reader.get(1)["text"] == "nothing"
            assert reader.get(1)["bye"] == "done"
        else:
            with pytest.raises(DictationError, match="Review the draft"):
                manager.stop(did, "local")
            if ending in ("late-text", "old-offset"):
                assert reader.get(1)["text"] == "nothing"
            assert reader.get(1)["bye"] == "error"
    finally:
        manager.shutdown()


def test_live_only_route_does_not_imply_batch_fallback(monkeypatch):
    from components.media import transcribe
    from components.model.apis import discover_utility_services

    services = discover_utility_services("stt", {
        "google": {"url": "https://speech.example/v1beta", "stt_api": "google_audio",
                   "stt_live_model": "only-transcribe"},
    }, lambda *_: "environment", keyless_apis=())
    assert services["google"].live_model == "only-transcribe"
    assert not services["google"].supports_batch
    monkeypatch.setattr(transcribe, "dictation_services", lambda: services)
    assert transcribe.available_stt_services() == {}
    manager = DictationManager()
    try:
        with pytest.raises(DictationError, match="live transcription only"):
            manager.start("local", stt_service="google", mode="batch")
        def unavailable(*args, **kwargs):
            raise STTError("stream unavailable")
        monkeypatch.setattr(GoogleLiveSTT, "connect", unavailable)
        with pytest.raises(DictationError, match="stream unavailable"):
            manager.start("local", stt_service="google")
    finally:
        manager.shutdown()


def test_google_suspended_reader_returns_draft_without_authorizing_send():
    received = threading.Event()
    committed = threading.Event()

    class SuspendedReader(_ScriptedLiveWS):
        def recv(self, timeout=0.25):
            frame = super().recv(timeout)
            if frame is not None:
                received.set()
                assert committed.wait(3)
            return frame

        def send(self, payload):
            super().send(payload)
            if self.sent[-1].get("realtimeInput", {}).get("audioStreamEnd"):
                committed.set()

    early = {"serverContent": {"inputTranscription": {"text": "send"}}}
    socket = SuspendedReader([], [[early], []])
    route = utility_service("google", "Google", GoogleAudio.endpoint("https://speech.example/v1beta"),
                            GoogleAudio, model="batch", key="fixture", live_model="live")
    media = MediaService(ws_connect=lambda *a, **kw: socket, stt_services_provider=lambda: {"google": route})
    media.attach(SimpleNamespace(model="google/fixture", config=lambda: {}, paths=Paths()))
    try:
        did = media.dictation_start({"stt_service": "google"})["dictation_id"]
        pcm = base64.b64encode(b"\0\0" * 160).decode()
        media.dictation_chunk({"dictation_id": did, "seq": 0, "data": pcm})
        assert received.wait(3)
        media.dictation_chunk({"dictation_id": did, "seq": 1, "data": pcm})
        reply = media.dictation_stop({"dictation_id": did})
        assert committed.is_set()
        assert reply["ok"] is False and "Review the draft" in reply["error"]
        assert reply["draft"] == "send" and "text" not in reply
    finally:
        committed.set()
        media.shutdown()


@pytest.mark.parametrize("ending", ["offsetless", "silence", "covered", "interim", "error", "dropped"])
def test_google_manual_stop_only_accepts_a_clean_editable_draft(ending):
    final = {"text": "nothing"}
    if ending in ("silence", "covered"):
        final["endOffset"] = "0.010s" if ending == "silence" else "0.020s"
    frames = [{"serverContent": {"turnComplete": True}},
              {"serverContent": {"inputTranscription": final}}]
    if ending == "interim":
        frames.append({"serverContent": {"interimInputTranscription": {"text": "more"}}})
    if ending == "error":
        frames.append({"error": {"message": "upstream failed"}})

    class Socket(_ScriptedLiveWS):
        def recv(self, timeout=0.25):
            raw = super().recv(timeout)
            if raw is None and ending == "dropped":
                raise ConnectionResetError
            return raw

    socket = Socket(frames, [[{"serverContent": {"inputTranscription": {"text": "send"}}}]])
    service = utility_service("google", "Google", GoogleAudio.endpoint("https://speech.example/v1beta"),
                              GoogleAudio, model="batch", key="fixture", live_model="live")
    media = MediaService(ws_connect=lambda *a, **kw: socket,
                         stt_services_provider=lambda: {"google": service})
    media.attach(SimpleNamespace(model="google/fixture", config=lambda: {}, paths=Paths()))
    try:
        did = media.dictation_start({})["dictation_id"]
        reader = media.dictation.subscribe(did, Principal().owner_key)
        for seq in range(2):
            media.dictation_chunk({"dictation_id": did, "seq": seq,
                                   "data": base64.b64encode(b"\0\0" * 160).decode()})
        assert reader.get(2)["text"] == "send"
        with pytest.raises(Refused, match="boolean"):
            media.dictation_stop({"dictation_id": did, "allow_draft": "false"})
        reply = media.dictation_stop({"dictation_id": did, "allow_draft": True})
        assert socket.closed and reader.get(2)["text"] == "nothing"
        if ending == "covered":
            assert reply["ok"] and reply["text"] == "send nothing" and "draft" not in reply
            assert reader.get(2)["bye"] == "done"
        elif ending in ("offsetless", "silence"):
            assert reply["ok"] and reply["draft"] == "send nothing" and "text" not in reply
            end = reader.get(2)
            assert end["bye"] == "done" and end["draft"] == "send nothing" and "text" not in end
        else:
            assert not reply["ok"] and reply["error"] and "text" not in reply
            assert reply["draft"] == ("send nothing more" if ending == "interim" else "send nothing")
            # A slow reader gets the terminal error ahead of replaceable previews.
            end = reader.get(2)
            assert end["bye"] == end["event"] == "error" and end["error"] == reply["error"]
    finally:
        media.shutdown()


@pytest.mark.parametrize("ending", [
    "stop", "send", "silence", "late-final", "untimed", "unfinished", "stalled", "error",
])
def test_google_stop_drains_finalized_speech_on_an_open_socket(ending):
    # Gemini can end several utterances on one connection. audioStreamEnd
    # flushes the microphone without closing the socket or sending turnComplete.
    start = {"voiceActivity": {"type": "ACTIVITY_START", "audioOffset": "0s"}}
    first = {"serverContent": {"inputTranscription": {"text": "send"}}}
    complete = {"serverContent": {"generationComplete": True}}
    pause = {"voiceActivity": {"type": "ACTIVITY_END", "audioOffset": "0.010s"}}
    second = {"voiceActivity": {"type": "ACTIVITY_START", "audioOffset": "0.015s"}}
    preview = {"serverContent": {"interimInputTranscription": {"text": "no"}}}
    final = {"serverContent": {"inputTranscription": {"text": "nothing"}}}
    end = {"voiceActivity": {"type": "ACTIVITY_END", "audioOffset": "0.020s"}}
    before = [start, first, complete, pause]
    after = [second, preview, final, complete, end]
    if ending == "silence":
        after = []
    elif ending == "late-final":
        after = [second, complete, end, preview, final]
    elif ending == "untimed":
        after = [preview, final, complete]
    elif ending == "unfinished":
        after = [second, preview]
    elif ending == "stalled":
        after = [second]
    elif ending == "error":
        after.append({"error": {"message": "upstream failed"}})
    socket = _ScriptedLiveWS(after, [before], keep_open=True)
    route = utility_service("google", "Google", GoogleAudio.endpoint("https://speech.example/v1beta"),
                            GoogleAudio, model="batch", key="fixture", live_model="live")
    manager = DictationManager(ws_connect=lambda *a, **kw: socket, services_provider=lambda: {"google": route})
    try:
        did = manager.start("local", stt_service="google")["dictation_id"]
        reader = manager.subscribe(did, "local")
        pcm = base64.b64encode(b"\0\0" * 160).decode()
        manager.chunk(did, "local", seq=0, data_b64=pcm)
        assert reader.get(1)["text"] == "send"
        manager.chunk(did, "local", seq=1, data_b64=pcm)
        errors = {
            "send": "Final audio was not confirmed",
            "unfinished": "Timed out",
            "stalled": "Timed out",
            "error": "upstream failed",
        }
        if ending in errors:
            with pytest.raises(DictationError, match=errors[ending]) as caught:
                manager.stop(did, "local", allow_draft=ending != "send", drain_seconds=0.5)
            assert caught.value.draft == {
                "stalled": "send", "unfinished": "send no",
            }.get(ending, "send nothing")
        else:
            result = manager.stop(did, "local", allow_draft=True, drain_seconds=0.5)
            if ending != "silence":
                assert reader.get(1)["text"] == "nothing"
            expected = "send" if ending == "silence" else "send nothing"
            assert result["draft"] == expected and "text" not in result
            terminal = reader.get(1)
            assert terminal["event"] == "done" and terminal["draft"] == expected
        assert socket.closed
    finally:
        manager.shutdown()


def test_google_pause_before_last_audio_cannot_end_the_drain_early():
    def utterance(word, offset):
        return [
            {"voiceActivity": {"type": "ACTIVITY_START"}},
            {"serverContent": {"inputTranscription": {"text": word}}},
            {"voiceActivity": {"type": "ACTIVITY_END", "audioOffset": offset}},
        ]

    socket = _ScriptedLiveWS(utterance("send", "0.010s"), keep_open=True)
    route = utility_service("google", "Google", GoogleAudio.endpoint("https://speech.example/v1beta"),
                            GoogleAudio, model="batch", key="fixture", live_model="live")
    adapter = GoogleLiveSTT(route, ws_connect=lambda *a, **kw: socket)
    adapter.connect()
    try:
        adapter.send_pcm(b"\0\0" * 320)
        adapter.commit()
        for word in ("send", "nothing"):
            assert adapter.recv_events() == []
            assert adapter.recv_events()[0].text == word
            assert adapter.recv_events() == []
            if word == "send":
                assert adapter.recv_events(timeout=0) == []
                for frame in utterance("nothing", "0.020s"):
                    socket._incoming.put(json.dumps(frame))
        end, = adapter.recv_events(timeout=0)
        assert end.kind == "unconfirmed"
    finally:
        adapter.close()


@pytest.mark.parametrize("offset,samples,complete", [
    ("1.001s", 16016, True), ("1.003s", 16048, True),
    ("1.010s", 16160, True), ("1.020s", 16320, True),
    ("1s", 16000, True), ("1.000999999s", 16016, False),
    ("1.0010000000s", 16016, False),
])
def test_google_boundary_uses_integer_nanoseconds(offset, samples, complete):
    frame = {"serverContent": {"inputTranscription": {"text": "complete", "endOffset": offset}}}
    socket = _ScriptedLiveWS([frame])
    route = utility_service("google", "Google", GoogleAudio.endpoint("https://speech.example/v1beta"),
                            GoogleAudio, model="batch", key="fixture", live_model="live")
    adapter = GoogleLiveSTT(route, ws_connect=lambda *a, **kw: socket)
    adapter.connect()
    try:
        adapter.send_pcm(b"\0\0" * samples)
        adapter.commit()
        events = adapter.recv_events()
        assert events[0].kind == "final" and events[0].text == "complete"
        if complete:
            assert events[-1].kind == "done"
        else:
            assert len(events) == 1
            end, = adapter.recv_events()
            assert end.kind == "unconfirmed" and not end.text
    finally:
        adapter.close()
