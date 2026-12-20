"""Live WebSocket streaming STT adapters: OpenAI Realtime & Google Gemini Live.

Both adapters accept raw 16-bit little-endian mono PCM chunks, emit
replaceable interim text and finalized segments, and support clean cancel and
bounded same-route batch fallback helpers.
"""

from array import array
import base64
from dataclasses import dataclass
import json
import re
import struct
import sys
import threading
from urllib.parse import urlsplit, urlunsplit

from websockets.exceptions import ConnectionClosedOK, InvalidMessage, InvalidStatus

from components.model.apis.credentials import utility_api_key
from components.model.apis.http_errors import error_detail, status_error_text
from components.model.apis.stt import STTError
from components.model.apis.websocket import WebSocketRedirect, pinned_connect


@dataclass(frozen=True)
class TranscriptEvent:
    """One live transcription event emitted toward a dictation subscriber."""

    kind: str
    text: str = ""
    item_id: str | None = None
    error: str | None = None


def pcm16_to_wav(pcm_bytes, *, sample_rate=16000, channels=1, sample_width=2):
    """Wrap raw PCM16 LE samples into a RIFF WAV byte buffer."""
    data_size = len(pcm_bytes)
    byte_rate = sample_rate * channels * sample_width
    block_align = channels * sample_width
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + data_size,
        b"WAVE",
        b"fmt ",
        16,
        1,
        channels,
        sample_rate,
        byte_rate,
        block_align,
        sample_width * 8,
        b"data",
        data_size,
    )
    return header + pcm_bytes


MIN_SAMPLE_RATE = 8000
MAX_SAMPLE_RATE = 192000


def resampled_pcm16_bytes(pcm_len, src_rate, dst_rate):
    """Compute resampled PCM16 mono output byte length without allocating."""
    if pcm_len <= 0 or src_rate <= 0 or dst_rate <= 0:
        return 0
    if src_rate == dst_rate:
        return pcm_len
    usable = pcm_len - (pcm_len % 2)
    src_len = usable // 2
    if src_len <= 0:
        return 0
    dst_len = max(1, int(round(src_len * dst_rate / src_rate)))
    return dst_len * 2


def resample_pcm16_mono(
    pcm_bytes, src_rate, dst_rate, *, max_output_bytes=None,
):
    """Linear-interpolation resampler for mono 16-bit little-endian PCM."""
    if not pcm_bytes or src_rate == dst_rate or src_rate <= 0 or dst_rate <= 0:
        return pcm_bytes
    usable = len(pcm_bytes) - (len(pcm_bytes) % 2)
    if usable <= 0:
        return b""
    src_len = usable // 2
    dst_len = max(1, int(round(src_len * dst_rate / src_rate)))
    if max_output_bytes is not None and dst_len * 2 > max_output_bytes:
        raise ValueError(
            f"resampled audio ({dst_len * 2} bytes) exceeds "
            f"{max_output_bytes} byte limit"
        )
    samples = array("h")
    samples.frombytes(pcm_bytes[:usable])
    if sys.byteorder != "little":
        samples.byteswap()
    ratio = src_len / dst_len
    out = array("h", [0] * dst_len)
    last_idx = src_len - 1
    for i in range(dst_len):
        pos = i * ratio
        idx = int(pos)
        if idx >= last_idx:
            out[i] = samples[last_idx]
        else:
            frac = pos - idx
            val = samples[idx] + (samples[idx + 1] - samples[idx]) * frac
            out[i] = max(-32768, min(32767, int(round(val))))
    if sys.byteorder != "little":
        out.byteswap()
    return out.tobytes()


def _http_to_ws_base(base_url):
    parts = urlsplit(base_url.rstrip("/"))
    scheme = "wss" if parts.scheme == "https" else "ws"
    return scheme, parts.netloc, parts.path.rstrip("/")


def _connection_error(error):
    if isinstance(error, STTError):
        return error
    if isinstance(error, WebSocketRedirect):
        return STTError(
            f"Could not start live transcription. HTTP {error.status}. The service redirected the request."
        )
    if isinstance(error, InvalidMessage):
        return STTError(
            "Could not start live transcription. The service did not return a valid HTTP/1.1 handshake."
        )
    if isinstance(error, InvalidStatus):
        response = getattr(error, "response", None)
        status = getattr(response, "status_code", None)
        body = getattr(response, "body", None)
        if isinstance(body, (str, bytes, bytearray)):
            try:
                body = json.loads(body)
            except (ValueError, RecursionError):
                body = None
        if type(status) is int:
            detail = status_error_text(
                status, "The service redirected the request.", body=body,
            )
        else:
            detail = error_detail(body)
        if detail:
            return STTError(f"Could not start live transcription. {detail}")
    return STTError(
        f"Could not start live transcription ({type(error).__name__})."
    )


class OpenAIItemOrderTracker:
    """Track OpenAI Realtime transcription `item_id`s so completions emit in order."""

    def __init__(self):
        self._order = {}
        self._interim = {}
        self._completed = {}
        self._emitted = set()

    def register(self, item_id, previous_item_id=None):
        if not item_id or item_id in self._order:
            return
        if item_id in self._emitted:
            return
        if previous_item_id in self._order and previous_item_id != next(reversed(self._order)):
            keys = list(self._order)
            keys.insert(keys.index(previous_item_id) + 1, item_id)
            self._order = dict.fromkeys(keys)
        else:
            self._order[item_id] = None

    def add_delta(self, item_id, delta):
        if not item_id:
            return ""
        self.register(item_id)
        self._interim[item_id] = self._interim.get(item_id, "") + delta
        return self._interim[item_id]

    def complete(self, item_id, transcript):
        """Record completion for `item_id`; return ready finalized `(id, text)` list."""
        if not item_id:
            clean = (transcript or "").strip()
            return [(None, clean)] if clean else []
        self.register(item_id)
        self._completed[item_id] = (transcript or "").strip()
        self._interim.pop(item_id, None)
        return self._drain_ready()

    def _drain_ready(self):
        ready = []
        while self._order:
            item_id = next(iter(self._order))
            if item_id not in self._completed:
                break
            self._emitted.add(item_id)
            del self._order[item_id]
            text = self._completed.pop(item_id)
            if text:
                ready.append((item_id, text))
        return ready

    def pending(self):
        return bool(self._order)

    def current_interim(self):
        pieces = [
            self._interim[item_id]
            for item_id in self._order
            if item_id not in self._emitted and item_id in self._interim
        ]
        return " ".join(p.strip() for p in pieces if p.strip())


class OpenAILiveSTT:
    """OpenAI Realtime transcription (24 kHz PCM16 LE)."""

    NAME = "openai_audio"
    SAMPLE_RATE = 24000
    # A pending Realtime commit always needs its acknowledgement.
    can_finish_draft = False

    @staticmethod
    def ws_url(base_url):
        scheme, netloc, path = _http_to_ws_base(base_url)
        if path.endswith("/audio/transcriptions"):
            path = path.removesuffix("/audio/transcriptions")
        if not path.endswith("/v1"):
            path = f"{path}/v1"
        return urlunsplit((
            scheme, netloc, f"{path}/realtime", "intent=transcription", "",
        ))

    def __init__(
        self,
        service,
        *,
        language=None,
        ws_connect=None,
        open_timeout=15,
    ):
        self.service = service
        self.language = language
        self.live_model = service.live_model
        self._ws_connect = ws_connect or pinned_connect
        self._open_timeout = open_timeout
        self._finishing = threading.Event()
        self._sock = None
        self._tracker = OpenAIItemOrderTracker()
        self._last_commit = None
        self._boundary_received = False

    def connect(self):
        url = self.ws_url(self.service.url)
        try:
            key = utility_api_key(self.service, STTError)
            headers = {"Authorization": f"Bearer {key}"}
            self._sock = self._ws_connect(
                url,
                additional_headers=headers,
                open_timeout=self._open_timeout,
                close_timeout=5,
                max_size=8 * 1024 * 1024,
            )
            transcription = {"model": self.live_model}
            if self.language:
                transcription["languages"] = [self.language]
            self._sock.send(json.dumps({
                "type": "session.update",
                "session": {
                    "type": "transcription",
                    "audio": {
                        "input": {
                            "format": {
                                "type": "audio/pcm",
                                "rate": self.SAMPLE_RATE,
                            },
                            "transcription": transcription,
                            "turn_detection": None,
                        },
                    },
                },
            }))
        except Exception as exc:
            self.close()
            raise _connection_error(exc) from None

    def send_pcm(self, pcm_bytes):
        if self._sock is None or not pcm_bytes:
            return
        self._sock.send(json.dumps({
            "type": "input_audio_buffer.append",
            "audio": base64.b64encode(pcm_bytes).decode("ascii"),
        }))

    def commit(self):
        self._finishing.set()
        if self._sock is None:
            raise STTError("Live transcription is disconnected.")
        self._sock.send(json.dumps({"type": "input_audio_buffer.commit"}))
        # Commit empties the input buffer. Its acknowledgement has a
        # server-generated item ID, so a delayed previous commit looks the
        # same. Acknowledge the empty buffer after the last append/commit
        # on this socket, then drain all identified items in order.
        self._sock.send(json.dumps({"type": "input_audio_buffer.clear"}))

    def recv_events(self, timeout=0.25):
        """Read one WebSocket frame and return zero or more TranscriptEvents."""
        if self._sock is None:
            return [TranscriptEvent("error", error="Live transcription is disconnected.")]
        try:
            raw = self._sock.recv(timeout=timeout)
        except TimeoutError:
            return []
        except ConnectionClosedOK:
            raw = None
        except Exception as exc:
            return [TranscriptEvent(
                "error", error=f"Live transcription failed ({type(exc).__name__}).",
            )]
        if raw is None:
            return [TranscriptEvent("error", error="Live transcription ended before final confirmation.")]
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", errors="replace")
        try:
            msg = json.loads(raw)
        except ValueError:
            return []
        if not isinstance(msg, dict):
            return []
        kind = msg.get("type")
        if kind == "input_audio_buffer.committed":
            item_id = msg.get("item_id")
            if not item_id or self._boundary_received:
                return [TranscriptEvent("error", error="Unexpected transcription commit.")]
            if self._finishing.is_set():
                self._last_commit = item_id
            self._tracker.register(item_id, msg.get("previous_item_id"))
            return []
        if kind == "input_audio_buffer.cleared":
            if not self._last_commit:
                return [TranscriptEvent("error", error="The last audio commit was unconfirmed.")]
            self._boundary_received = True
            return [] if self._tracker.pending() else [TranscriptEvent("done")]
        if kind == "conversation.item.input_audio_transcription.delta":
            item_id = msg.get("item_id")
            delta = msg.get("delta") or ""
            if isinstance(delta, str) and delta:
                self._tracker.add_delta(item_id, delta)
                return [TranscriptEvent(
                    "interim",
                    text=self._tracker.current_interim(),
                    item_id=item_id,
                )]
            return []
        if kind == "conversation.item.input_audio_transcription.completed":
            item_id = msg.get("item_id")
            transcript = msg.get("transcript") or ""
            ready = self._tracker.complete(item_id, transcript)
            events = [
                TranscriptEvent("final", text=text, item_id=iid)
                for iid, text in ready
            ]
            interim = self._tracker.current_interim()
            if ready and interim:
                events.append(TranscriptEvent("interim", text=interim))
            if self._boundary_received and not self._tracker.pending():
                events.append(TranscriptEvent("done"))
            return events
        if kind == "conversation.item.input_audio_transcription.failed":
            detail = error_detail(msg)
            return [TranscriptEvent(
                "error", error=detail or "transcription item failed",
            )]
        if kind == "error":
            detail = error_detail(msg)
            return [TranscriptEvent(
                "error", error=detail or "realtime transcription error",
            )]
        return []

    def close(self):
        sock, self._sock = self._sock, None
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass


class GoogleLiveSTT:
    """Google Gemini Live transcription (16 kHz)."""

    NAME = "google_audio"
    SAMPLE_RATE = 16000
    WS_PATH = (
        "/ws/google.ai.generativelanguage.v1beta."
        "GenerativeService.BidiGenerateContent"
    )

    @classmethod
    def ws_url(cls, base_url):
        scheme, netloc, _ = _http_to_ws_base(base_url)
        return urlunsplit((scheme, netloc, cls.WS_PATH, "", ""))

    def __init__(
        self,
        service,
        *,
        language=None,
        ws_connect=None,
        open_timeout=15,
    ):
        self.service = service
        self.language = language
        self.live_model = service.live_model
        self._ws_connect = ws_connect or pinned_connect
        self._open_timeout = open_timeout
        self._finishing = threading.Event()
        self._sock = None
        self._seq = 0
        self._samples = 0
        self._begin_utterance()

    def _begin_utterance(self):
        self._transcript_end_ns = 0
        self._has_final_text = False
        self._utterance_end_ns = None

    def connect(self):
        url = self.ws_url(self.service.url)
        try:
            headers = {"x-goog-api-key": utility_api_key(self.service, STTError)}
            self._sock = self._ws_connect(
                url,
                additional_headers=headers,
                open_timeout=self._open_timeout,
                close_timeout=5,
                max_size=8 * 1024 * 1024,
            )
            setup = {
                "model": f"models/{self.live_model}",
                "generationConfig": {"responseModalities": ["TEXT"]},
                "inputAudioTranscription": {},
            }
            if self.language:
                setup["inputAudioTranscription"]["languageCodes"] = [
                    self.language,
                ]
            self._sock.send(json.dumps({"setup": setup}))
        except Exception as exc:
            self.close()
            raise _connection_error(exc) from None

    def send_pcm(self, pcm_bytes):
        if self._sock is None or not pcm_bytes:
            return
        self._samples += len(pcm_bytes) // 2
        self._sock.send(json.dumps({
            "realtimeInput": {
                "audio": {
                    "mimeType": f"audio/pcm;rate={self.SAMPLE_RATE}",
                    "data": base64.b64encode(pcm_bytes).decode("ascii"),
                },
            },
        }))

    def commit(self):
        if self._sock is None:
            raise STTError("Live transcription is disconnected.")
        self._finishing.set()
        self._sock.send(json.dumps({"realtimeInput": {"audioStreamEnd": True}}))

    @staticmethod
    def _duration_nanoseconds(offset):
        if not isinstance(offset, str):
            return 0
        match = re.fullmatch(r"([0-9]{1,12})(?:\.([0-9]{1,9}))?s", offset)
        if not match:
            return 0
        seconds, fraction = match.groups("")
        return int(seconds) * 1_000_000_000 + int(fraction.ljust(9, "0"))

    def _covers_recording(self, nanoseconds):
        return (self._finishing.is_set() and self._samples > 0
                and nanoseconds * self.SAMPLE_RATE >= self._samples * 1_000_000_000)

    @property
    def can_finish_draft(self):
        # Gemini can end an utterance and leave the connection open for more
        # audio. A sentence boundary alone never authorizes submission.
        return self._has_final_text and self._utterance_end_ns is not None

    def _closed(self):
        if self._covers_recording(self._transcript_end_ns):
            return [TranscriptEvent("done")]
        # Google can finish an utterance without an endOffset, or before
        # trailing silence. A clean close yields words, not proof of coverage.
        if self._finishing.is_set() and self._seq:
            return [TranscriptEvent("unconfirmed")]
        return [TranscriptEvent(
            "error", error="Final audio was not confirmed. Review the draft.",
        )]

    def recv_events(self, timeout=0.25):
        """Read one WebSocket frame; emits interim & finalized without turnComplete."""
        if self._covers_recording(self._transcript_end_ns):
            return [TranscriptEvent("done")]
        if self._sock is None:
            return self._closed()
        # Drain queued frames, including errors, before retiring a still-open
        # stream. An earlier pause cannot cut short the wait for the last words.
        at_end = self.can_finish_draft and self._covers_recording(self._utterance_end_ns)
        try:
            raw = self._sock.recv(timeout=timeout)
        except TimeoutError:
            if at_end:
                return [TranscriptEvent("unconfirmed")]
            return []
        except ConnectionClosedOK:
            return self._closed()
        except Exception as exc:
            return [TranscriptEvent(
                "error", error=f"Live transcription failed ({type(exc).__name__}).",
            )]
        if raw is None:
            return self._closed()
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", errors="replace")
        try:
            msg = json.loads(raw)
        except ValueError:
            return []
        if not isinstance(msg, dict):
            return []
        if isinstance(msg.get("error"), (dict, str)):
            detail = error_detail(msg)
            return [TranscriptEvent(
                "error", error=detail or "live transcription error",
            )]
        activity = msg.get("voiceActivity")
        if isinstance(activity, dict):
            if activity.get("type") == "ACTIVITY_START":
                self._begin_utterance()
            elif activity.get("type") == "ACTIVITY_END":
                self._utterance_end_ns = self._duration_nanoseconds(activity.get("audioOffset"))
        sc = msg.get("serverContent")
        if not isinstance(sc, dict):
            return []
        events = []
        interim = sc.get("interimInputTranscription")
        if isinstance(interim, dict):
            text = interim.get("text")
            if isinstance(text, str) and text.strip():
                if self._has_final_text:
                    self._begin_utterance()
                events.append(TranscriptEvent("interim", text=text.strip()))
        final = sc.get("inputTranscription")
        if isinstance(final, dict):
            text = final.get("text")
            if isinstance(text, str) and text.strip():
                self._seq += 1
                self._has_final_text = True
                events.append(TranscriptEvent(
                    "final", text=text.strip(), item_id=f"seg-{self._seq}",
                ))
                # A delayed segment can arrive after audioStreamEnd. Only its
                # audio offset establishes how much of the recording it covers.
                self._transcript_end_ns = self._duration_nanoseconds(final.get("endOffset"))
                if self._covers_recording(self._transcript_end_ns):
                    events.append(TranscriptEvent("done"))
        # An untimed boundary can yield a draft after the full drain window.
        if sc.get("generationComplete") and self._utterance_end_ns is None:
            self._utterance_end_ns = 0
        return events

    def close(self):
        sock, self._sock = self._sock, None
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass


LIVE_STT_APIS = {
    OpenAILiveSTT.NAME: OpenAILiveSTT,
    GoogleLiveSTT.NAME: GoogleLiveSTT,
}


def live_stt_class(service):
    """A batch endpoint alone does not advertise a routed WebSocket."""
    if not service.live_model or service.url.lower().startswith("ssh://"):
        return None
    return LIVE_STT_APIS.get(service.api.NAME)
