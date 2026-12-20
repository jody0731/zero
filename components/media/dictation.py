"""Pre-session live dictation manager with frozen routing and batch fallback.

Works before a session exists (draft model + stt_service) as well as inside an
existing session. On `start()`, resolves and freezes the effective STT service,
endpoint, and mode under the authenticated principal before any audio leaves so
concurrent setting edits cannot redirect an active stream or fallback.
"""

import base64
import binascii
from dataclasses import dataclass, field
from pathlib import Path
import queue
import secrets
import shutil
import sys
import tempfile
import threading
import time

from components.media import transcribe
from components.model import SERVICE_AUTO, SERVICE_OFF, servers
from components.model.apis.stt import LocalWhisper, STTError
from components.model.apis.stt_live import (
    MAX_SAMPLE_RATE,
    MIN_SAMPLE_RATE,
    live_stt_class,
    pcm16_to_wav,
    resample_pcm16_mono,
    resampled_pcm16_bytes,
)
from components.model.servers import ModelServerError
from components.sandbox.sandbox import harness_free_env
from core.llm import clean_error_text

DEFAULT_INACTIVITY_SECONDS = 60.0
# Bound in-memory buffered PCM for batch fallback (8 MiB raw PCM ~ 256s @ 16kHz).
MAX_DICTATION_BYTES = 8 * 1024 * 1024
MAX_CHUNK_PCM_BYTES = 512 * 1024


class DictationError(Exception):
    """A dictation error with optional text for review by the owning caller."""

    def __init__(self, message, *, draft=None):
        super().__init__(message)
        self.draft = draft


@dataclass
class _DictationSession:
    dictation_id: str
    owner_key: str
    service: object
    mode: str
    target_rate: int
    language: str | None
    created_at: float = field(default_factory=time.monotonic)
    last_activity: float = field(default_factory=time.monotonic)
    next_seq: int = 0
    closed: bool = False
    cancelled: bool = False
    unconfirmed: bool = False
    live_adapter: object = None
    reader_thread: threading.Thread | None = None
    pcm_buffer: bytearray = field(default_factory=bytearray)
    transcript: "Transcript" = field(default_factory=lambda: Transcript())
    done_event: threading.Event = field(default_factory=threading.Event)
    lock: threading.Lock = field(default_factory=threading.Lock)
    outbound_lock: threading.Lock = field(default_factory=threading.Lock)


class Transcript:
    """Store finalized segments once and replace the provisional tail in place."""

    def __init__(self):
        self.changed = threading.Condition()
        self.segments = []
        self.interim = None
        self.end = None

    def update(self, kind, text, item_id=None):
        with self.changed:
            if self.end:
                return
            event = {"event": kind, "text": text, "item_id": item_id}
            if kind == "final":
                self.segments.append(event)
                self.interim = None
            else:
                self.interim = event
            self.changed.notify_all()

    def finish(self, **fields):
        with self.changed:
            if not self.end:
                self.end = fields
                self.changed.notify_all()
            return self.end

    def draft(self):
        """Include any provisional tail when returning unfinished speech for review."""
        with self.changed:
            words = [segment["text"].strip() for segment in self.segments]
            if self.interim:
                words.append(self.interim["text"].strip())
            return " ".join(word for word in words if word)

    def result(self, *, live=False):
        with self.changed:
            if self.end and "error" in self.end:
                raise DictationError(self.end["error"])
            if self.interim and self.interim["text"]:
                raise DictationError("The last dictation segment was unfinished. Review the draft.")
            text = self.draft()
            if live and not text:
                raise DictationError("No final transcription received. Review the draft.")
            return text


class TranscriptReader:
    """A slow subscriber holds a cursor, never a queue that can drop completion."""

    def __init__(self, session):
        self.transcript = session.transcript
        self.dictation_id = session.dictation_id
        self.index = 0
        self.interim = None

    def get(self, timeout):
        t = self.transcript
        with t.changed:
            if not t.changed.wait_for(
                lambda: self.index < len(t.segments) or t.end or t.interim is not self.interim,
                timeout,
            ):
                raise queue.Empty
            if self.index < len(t.segments):
                event = t.segments[self.index]
                self.index += 1
                self.interim = None
            elif t.end:
                event = t.end
            else:
                event = self.interim = t.interim
            return {"dictation_id": self.dictation_id, **event}


class DictationManager:
    """Owner-scoped live and batch-fallback dictation manager."""

    def __init__(
        self,
        *,
        inactivity_seconds=DEFAULT_INACTIVITY_SECONDS,
        transport=None,
        ws_connect=None,
        services_provider=None,
    ):
        self.control_paths = None
        self.inactivity_seconds = float(inactivity_seconds)
        self.transport = transport
        self.ws_connect = ws_connect
        self._services_provider = services_provider or transcribe.dictation_services
        self._lock = threading.Lock()
        self._sessions: dict[str, _DictationSession] = {}
        self._stop_reaper = threading.Event()
        self._reaper = None

    def begin(self):
        if self._reaper is not None and self._reaper.is_alive():
            return
        self._stop_reaper.clear()
        self._reaper = threading.Thread(
            target=self._reap_loop, name="dictation-reaper", daemon=True,
        )
        self._reaper.start()

    def shutdown(self):
        self._stop_reaper.set()
        with self._lock:
            items = list(self._sessions.values())
            self._sessions.clear()
        for item in items:
            self._abort_session(item, reason="server stopping")

    def busy_with(self):
        with self._lock:
            count = sum(1 for item in self._sessions.values() if not item.closed)
        if not count:
            return {}
        return {"dictation": [f"active-{i}" for i in range(1, count + 1)]}

    def _reap_loop(self):
        interval = max(0.05, min(2.0, self.inactivity_seconds / 4.0))
        while not self._stop_reaper.wait(interval):
            self.reap_inactive()

    def reap_inactive(self):
        now = time.monotonic()
        expired = []
        with self._lock:
            for did, item in list(self._sessions.items()):
                idle = now - item.last_activity
                if not item.closed and idle >= self.inactivity_seconds:
                    expired.append(item)
                elif item.closed and idle >= max(10.0, self.inactivity_seconds):
                    self._sessions.pop(did, None)
        for item in expired:
            self._abort_session(item, reason="dictation expired after inactivity")

    def _resolve_frozen_service(self, *, model, stt_service):
        saved = SERVICE_AUTO if stt_service is None else stt_service
        if saved == SERVICE_OFF:
            raise DictationError("Speech-to-text is off in settings.")
        model_server = None
        if isinstance(model, str) and model.strip():
            try:
                model_server, _ = servers.model_address(
                    model.strip(), servers.table(),
                )
            except ModelServerError:
                model_server = None
        try:
            available = self._services_provider()
        except ModelServerError as exc:
            raise DictationError(str(exc)) from None
        chosen, reason = transcribe.select_stt_service(
            available, model_server, saved,
        )
        if chosen is None:
            raise DictationError(reason)
        return chosen

    def start(
        self,
        owner_key,
        *,
        model=None,
        stt_service=None,
        language=None,
        mode=None,
    ):
        """Resolve and freeze the dictation route before any audio leaves."""
        frozen = self._resolve_frozen_service(model=model, stt_service=stt_service)
        live_cls = live_stt_class(frozen) if mode != "batch" else None
        want_live = live_cls is not None
        if not want_live and not frozen.supports_batch:
            raise DictationError(f"{frozen.name} offers live transcription only.")
        target_rate = live_cls.SAMPLE_RATE if want_live else 16000
        did = f"dict-{secrets.token_hex(16)}"
        clean_lang = (
            language if isinstance(language, str) and language.strip() else None
        )
        sess = _DictationSession(
            dictation_id=did,
            owner_key=owner_key,
            service=frozen,
            mode="live" if want_live else "batch",
            target_rate=target_rate,
            language=clean_lang,
        )
        if want_live:
            adapter = live_cls(
                frozen, language=sess.language, ws_connect=self.ws_connect,
            )
            try:
                adapter.connect()
            except STTError as error:
                if not frozen.supports_batch:
                    raise DictationError(str(error)) from None
                # Automatic bounded same-route batch fallback on the frozen service.
                sess.mode = "batch"
                sess.target_rate = 16000
                sess.live_adapter = None
                warning = clean_error_text(
                    f"Dictation warning for {frozen.name}: using batch mode. {error}",
                )
                print(warning, file=sys.stderr)
            else:
                sess.live_adapter = adapter
                sess.reader_thread = threading.Thread(
                    target=self._read_live,
                    args=(sess,),
                    name=f"dictation-{did}",
                    daemon=True,
                )
                sess.reader_thread.start()

        with self._lock:
            self._sessions[did] = sess
        self.begin()
        return {
            "dictation_id": did,
            "service": frozen.name,
            "model": (
                frozen.live_model
                if sess.mode == "live" and frozen.live_model
                else frozen.model
            ),
            "mode": sess.mode,
            "sample_rate": sess.target_rate,
        }

    def _get_owned(self, dictation_id, owner_key, *, allow_closed=False):
        if not isinstance(dictation_id, str) or not dictation_id:
            raise DictationError("dictation_id must be a nonempty string")
        with self._lock:
            sess = self._sessions.get(dictation_id)
        if sess is None:
            raise DictationError(f"unknown dictation {dictation_id!r}")
        if sess.owner_key != owner_key:
            raise DictationError("dictation belongs to another caller")
        if sess.closed and not allow_closed:
            raise DictationError("dictation has already ended")
        return sess

    def _read_live(self, sess):
        transcript = sess.transcript
        try:
            while not sess.done_event.is_set():
                for ev in sess.live_adapter.recv_events(timeout=0.2):
                    if ev.kind in ("interim", "final"):
                        transcript.update(ev.kind, ev.text, ev.item_id)
                    elif ev.kind == "error":
                        transcript.finish(event="error", error=ev.error or "Live transcription failed.", bye="error")
                        return
                    elif ev.kind in ("done", "unconfirmed"):
                        with sess.lock:
                            closing = sess.closed
                            sess.unconfirmed = ev.kind == "unconfirmed"
                        if not closing:
                            transcript.finish(event="error", error="Live transcription ended early.", bye="error")
                        return
        except Exception as exc:
            transcript.finish(event="error", error=f"Live transcription failed ({type(exc).__name__}).", bye="error")
        finally:
            sess.done_event.set()

    def chunk(self, dictation_id, owner_key, *, seq, data_b64, sample_rate=None):
        """Accept one ordered PCM16 mono chunk for an active dictation."""
        sess = self._get_owned(dictation_id, owner_key)
        if type(seq) is not int or seq < 0:
            raise DictationError("seq must be a nonnegative integer")
        if not isinstance(data_b64, str):
            raise DictationError("data must be a base64 string")
        try:
            pcm = base64.b64decode(data_b64, validate=True)
        except (binascii.Error, ValueError):
            raise DictationError("data must be valid base64") from None
        if len(pcm) > MAX_CHUNK_PCM_BYTES:
            raise DictationError(
                f"chunk exceeds {MAX_CHUNK_PCM_BYTES} bytes limit"
            )
        if sample_rate is None:
            src_rate = sess.target_rate
        elif (
            type(sample_rate) is not int
            or sample_rate < MIN_SAMPLE_RATE
            or sample_rate > MAX_SAMPLE_RATE
        ):
            raise DictationError(
                f"sample_rate must be an integer between {MIN_SAMPLE_RATE} "
                f"and {MAX_SAMPLE_RATE}"
            )
        else:
            src_rate = sample_rate

        expected_bytes = (
            resampled_pcm16_bytes(len(pcm), src_rate, sess.target_rate)
            if pcm and src_rate != sess.target_rate
            else len(pcm)
        )
        if expected_bytes > MAX_DICTATION_BYTES:
            raise DictationError(
                "dictation audio buffer exceeded its 8 MiB limit"
            )

        with sess.outbound_lock:
            with sess.lock:
                if sess.closed:
                    raise DictationError("dictation has already ended")
                if seq != sess.next_seq:
                    raise DictationError(
                        f"out-of-order chunk seq {seq}; expected {sess.next_seq}"
                    )
                if (
                    sess.mode == "batch"
                    and len(sess.pcm_buffer) + expected_bytes > MAX_DICTATION_BYTES
                ):
                    raise DictationError(
                        "dictation audio buffer exceeded its 8 MiB limit"
                    )
                adapter = sess.live_adapter
                mode = sess.mode
            if pcm and src_rate != sess.target_rate:
                try:
                    pcm = resample_pcm16_mono(
                        pcm,
                        src_rate,
                        sess.target_rate,
                        max_output_bytes=MAX_DICTATION_BYTES,
                    )
                except ValueError:
                    raise DictationError(
                        "dictation audio buffer exceeded its 8 MiB limit"
                    ) from None
            if mode == "live" and adapter is not None and pcm:
                try:
                    adapter.send_pcm(pcm)
                except Exception:
                    raise DictationError(
                        "failed to send audio chunk on the live "
                        "transcription connection"
                    ) from None
            with sess.lock:
                if sess.closed:
                    raise DictationError("dictation has already ended")
                if mode == "batch":
                    if len(sess.pcm_buffer) + len(pcm) > MAX_DICTATION_BYTES:
                        raise DictationError(
                            "dictation audio buffer exceeded its 8 MiB limit"
                        )
                    sess.pcm_buffer.extend(pcm)
                sess.next_seq += 1
                sess.last_activity = time.monotonic()
        return {"dictation_id": dictation_id, "seq": seq, "bytes": len(pcm)}

    def _run_batch_transcription(self, sess):
        pcm = bytes(sess.pcm_buffer)
        if not pcm:
            return ""
        wav = pcm16_to_wav(pcm, sample_rate=sess.target_rate)
        duration = len(pcm) / float(sess.target_rate * 2)
        tmp_dir = tempfile.mkdtemp(prefix="zero-dictation-wav-")
        try:
            wav_path = Path(tmp_dir) / "dictation.wav"
            wav_path.write_bytes(wav)
            kwargs = {
                "media_type": "audio/wav",
                "language": sess.language,
                "duration_seconds": duration,
                "seconds": transcribe.DEFAULT_STT_TIMEOUT_SECONDS,
                "transport": self.transport,
            }
            if sess.service.api is LocalWhisper:
                kwargs["env"] = harness_free_env()
                kwargs["control_paths"] = self.control_paths
            answer = sess.service.api.transcribe(
                sess.service, str(wav_path), **kwargs,
            )
        except STTError as exc:
            raise DictationError(str(exc)) from None
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        return answer.text

    def stop(self, dictation_id, owner_key, *, allow_draft=False, drain_seconds=3.0):
        """Only confirmed speech is returned as text suitable for submission."""
        sess = self._get_owned(dictation_id, owner_key)
        with sess.outbound_lock:
            with sess.lock:
                if sess.closed:
                    raise DictationError("dictation has already ended")
                sess.closed = True
                sess.last_activity = time.monotonic()
                adapter = sess.live_adapter
                reader = sess.reader_thread
                mode = sess.mode
        transcript = sess.transcript
        try:
            if mode == "live":
                try:
                    adapter.commit()
                    drained = sess.done_event.wait(timeout=drain_seconds)
                except DictationError:
                    raise
                except Exception as exc:
                    raise DictationError(f"Could not finish dictation ({type(exc).__name__}).") from None
                finally:
                    sess.done_event.set()
                    adapter.close()
                    reader.join(timeout=1.0)
                if not drained:
                    # Silence after the last finalized utterance may produce
                    # no further frames. Only inspect it once the reader exits.
                    if reader.is_alive() or not adapter.can_finish_draft:
                        raise DictationError("Timed out finishing dictation. Review the draft.")
                    sess.unconfirmed = True
            else:
                text = self._run_batch_transcription(sess)
                if text:
                    transcript.update("final", text)
            words = transcript.result(live=mode == "live")
            if sess.unconfirmed and not allow_draft:
                raise DictationError("Final audio was not confirmed. Review the draft.")
        except DictationError as exc:
            end = transcript.finish(event="error", error=str(exc), bye="error")
            raise DictationError(end["error"], draft=transcript.draft()) from None
        result = {"draft": words} if sess.unconfirmed else {"text": words}
        transcript.finish(event="done", bye="done", **result)
        return {
            "dictation_id": dictation_id,
            **result,
            "service": sess.service.name,
            "mode": mode,
        }

    def _abort_session(self, sess, *, reason):
        with sess.lock:
            if sess.closed:
                return
            sess.closed = True
            sess.cancelled = True
            sess.last_activity = time.monotonic()
            adapter = sess.live_adapter
        sess.transcript.finish(event="done", text="", cancelled=True, reason=reason, bye="cancelled")
        sess.done_event.set()
        if adapter is not None:
            adapter.close()

    def cancel(self, dictation_id, owner_key):
        """Abort an active dictation and discard any buffered audio."""
        sess = self._get_owned(dictation_id, owner_key, allow_closed=True)
        self._abort_session(sess, reason="cancelled by caller")
        return {"dictation_id": dictation_id, "cancelled": True}

    def subscribe(self, dictation_id, owner_key):
        sess = self._get_owned(dictation_id, owner_key, allow_closed=True)
        return TranscriptReader(sess)
