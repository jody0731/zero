"""Speech-to-text (STT) utility API adapters: OpenAI, Google, DeepSeek, local.

Every adapter returns raw verbatim transcript text directly with no extra LLM
rewrite pass, enforces explicit provider size/format/duration caps before
upload, and raises `STTError` without leaking keys or raw auth headers.
"""

import base64
from dataclasses import dataclass
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
import time

import httpx2

import paths
from operating_system import files, offline
from operating_system.contracts import SandboxError
from components.model.apis.transport import client as http_client
from components.model.apis.credentials import utility_api_key
from components.model.apis.http_errors import error_detail, response_error_text


class STTError(Exception):
    """A transcription error safe to show without keys or raw headers."""


@dataclass(frozen=True)
class TranscriptionResponse:
    """Raw verbatim speech-to-text output from one STT service."""

    text: str
    language: str | None = None
    duration_seconds: float | None = None
    model: str | None = None
    billed: bool | None = None


def _http_error(reply):
    return STTError(response_error_text(
        reply, "The service redirected the request.",
    ))


def _read_audio_bytes(audio_path, *, max_bytes, label):
    path = Path(audio_path)
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise STTError(f"Could not read audio file: {exc}.") from None
    if size <= 0:
        raise STTError("Audio file is empty.")
    if max_bytes is not None and size > max_bytes:
        limit_mb = max_bytes / (1024 * 1024)
        actual_mb = size / (1024 * 1024)
        raise STTError(
            f"{label} accepts audio up to {limit_mb:g} MiB; "
            f"this file is {actual_mb:.1f} MiB."
        )
    return path.read_bytes()


def _normalize_mime(media_type):
    if not isinstance(media_type, str) or not media_type.strip():
        return "application/octet-stream"
    return media_type.split(";", 1)[0].strip().lower()


def _extract_interactions_text(payload):
    """Extract verbatim text from Google Interactions `steps[].content` or `outputs`.

    Distinguishes an explicit empty transcript (`""`) from a missing model output
    (which raises `STTError` so a billed/malformed response never looks like an
    empty success).
    """
    if not isinstance(payload, dict):
        raise STTError("The transcription response was not a JSON object.")
    if isinstance(payload.get("text"), str):
        return payload["text"].strip()
    pieces = []
    found = False
    steps = payload.get("steps")
    if isinstance(steps, list):
        for step in steps:
            if not isinstance(step, dict) or step.get("type") != "model_output":
                continue
            if isinstance(step.get("text"), str):
                found = True
                pieces.append(step["text"])
                continue
            content = step.get("content")
            if isinstance(content, str):
                found = True
                pieces.append(content)
            elif isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and isinstance(part.get("text"), str):
                        found = True
                        pieces.append(part["text"])
    if not found:
        outputs = payload.get("outputs")
        if isinstance(outputs, list):
            for item in outputs:
                if not isinstance(item, dict):
                    continue
                if isinstance(item.get("text"), str):
                    found = True
                    pieces.append(item["text"])
                    continue
                content = item.get("content")
                if isinstance(content, str):
                    found = True
                    pieces.append(content)
                elif isinstance(content, list):
                    for part in content:
                        if isinstance(part, dict) and isinstance(
                            part.get("text"), str,
                        ):
                            found = True
                            pieces.append(part["text"])
    if not found:
        raise STTError("The transcription interaction returned no model output.")
    return "".join(pieces).strip()


class OpenAIAudio:
    """OpenAI batch transcription (`POST /v1/audio/transcriptions`, multipart)."""

    NAME = "openai_audio"
    REQUIRES_MODEL = True
    MAX_BYTES = 25 * 1024 * 1024

    @staticmethod
    def endpoint(base_url):
        base = base_url.rstrip("/")
        if base.endswith("/v1"):
            return f"{base}/audio/transcriptions"
        return f"{base}/v1/audio/transcriptions"

    @classmethod
    def transcribe(
        cls,
        service,
        audio_path,
        *,
        media_type,
        language=None,
        prompt=None,
        duration_seconds=None,
        seconds=120,
        transport=None,
        check=None,
    ):
        raw = _read_audio_bytes(
            audio_path, max_bytes=cls.MAX_BYTES, label="OpenAI Audio API",
        )
        mime = _normalize_mime(media_type)
        filename = Path(audio_path).name or "audio.wav"
        data = {"model": service.model}
        if language:
            data["language"] = language
        if prompt:
            data["prompt"] = prompt
        headers = {"Authorization": f"Bearer {utility_api_key(service, STTError)}"}
        try:
            with http_client(service.url, timeout=seconds, transport=transport) as client:
                if check is not None:
                    check()
                reply = client.post(
                    service.url,
                    data=data,
                    files={"file": (filename, raw, mime)},
                    headers=headers,
                )
                if not reply.is_success:
                    raise _http_error(reply)
                ctype = reply.headers.get("content-type", "").lower()
                if "json" in ctype or reply.text.lstrip().startswith("{"):
                    payload = reply.json()
                    if not isinstance(payload, dict) or not isinstance(
                        payload.get("text"), str,
                    ):
                        raise STTError(
                            "The transcription response did not include text."
                        )
                    dur = payload.get("duration")
                    out_dur = (
                        float(dur)
                        if isinstance(dur, (int, float)) and not isinstance(dur, bool)
                        else duration_seconds
                    )
                    lang = payload.get("language")
                    return TranscriptionResponse(
                        text=payload["text"].strip(),
                        language=lang if isinstance(lang, str) and lang else language,
                        duration_seconds=out_dur,
                        model=service.model,
                        billed=True,
                    )
                return TranscriptionResponse(
                    text=reply.text.strip(),
                    language=language,
                    duration_seconds=duration_seconds,
                    model=service.model,
                    billed=True,
                )
        except STTError:
            raise
        except httpx2.TimeoutException:
            raise STTError(
                f"The transcription service gave no response within {seconds:g} s."
            ) from None
        except httpx2.HTTPError:
            raise STTError(
                "The connection to the transcription service failed."
            ) from None
        except ValueError:
            raise STTError(
                "The transcription service returned invalid JSON."
            ) from None


class GoogleAudio:
    """Google batch transcription via Interactions."""

    NAME = "google_audio"
    REQUIRES_MODEL = True
    MAX_BYTES = 20 * 1024 * 1024

    @staticmethod
    def endpoint(base_url):
        return base_url.rstrip("/") + "/interactions"

    @classmethod
    def transcribe(
        cls,
        service,
        audio_path,
        *,
        media_type,
        language=None,
        prompt=None,
        duration_seconds=None,
        seconds=120,
        transport=None,
        check=None,
    ):
        raw = _read_audio_bytes(
            audio_path, max_bytes=cls.MAX_BYTES, label="Google Audio Interactions API",
        )
        mime = _normalize_mime(media_type)
        instruction = "Transcribe the audio verbatim. Output only the transcript text."
        if language:
            instruction += f" Language hint: {language}."
        if prompt:
            instruction += f" Context: {prompt}"
        body = {
            "model": service.model,
            "store": False,
            "input": [{
                "type": "user_input",
                "content": [
                    {
                        "type": "audio",
                        "data": base64.b64encode(raw).decode("ascii"),
                        "mime_type": mime,
                    },
                    {"type": "text", "text": instruction},
                ],
            }],
        }
        headers = {"x-goog-api-key": utility_api_key(service, STTError)}
        try:
            with http_client(service.url, timeout=seconds, transport=transport) as client:
                if check is not None:
                    check()
                reply = client.post(service.url, json=body, headers=headers)
                if not reply.is_success:
                    raise _http_error(reply)
                payload = reply.json()
        except STTError:
            raise
        except httpx2.TimeoutException:
            raise STTError(
                f"The transcription service gave no response within {seconds:g} s."
            ) from None
        except httpx2.HTTPError:
            raise STTError(
                "The connection to the transcription service failed."
            ) from None
        except ValueError:
            raise STTError(
                "The transcription service returned invalid JSON."
            ) from None
        if isinstance(payload, dict) and payload.get("status") in (
            "failed", "cancelled",
        ):
            status = payload.get("status")
            detail = error_detail({"error": payload.get("error")})
            raise STTError(
                f"The transcription interaction did not complete ({status})."
                + (f" {detail}" if detail else "")
            )
        text = _extract_interactions_text(payload)
        return TranscriptionResponse(
            text=text,
            language=language,
            duration_seconds=duration_seconds,
            model=service.model,
            billed=True,
        )


class DeepSeekAudio:
    """DeepSeek direct ASR (`POST /v1/tools/asr`, no model param, WAV/Opus)."""

    NAME = "deepseek_audio"
    REQUIRES_MODEL = False
    MAX_BYTES = 8 * 1024 * 1024
    MAX_DURATION_SECONDS = 120.0
    ACCEPTED_MEDIA_TYPES = frozenset({
        "audio/wav",
        "audio/x-wav",
        "audio/wave",
        "audio/ogg",
        "audio/opus",
    })

    @staticmethod
    def endpoint(base_url):
        return base_url.rstrip("/").removesuffix("/v1") + "/v1/tools/asr"

    @classmethod
    def transcribe(
        cls,
        service,
        audio_path,
        *,
        media_type,
        language=None,
        prompt=None,
        duration_seconds=None,
        seconds=120,
        transport=None,
        check=None,
    ):
        mime = _normalize_mime(media_type)
        if mime not in cls.ACCEPTED_MEDIA_TYPES:
            raise STTError(
                f"DeepSeek ASR accepts WAV or Opus audio (got {mime}); "
                "convert the file or select another STT service."
            )
        if (
            isinstance(duration_seconds, (int, float))
            and duration_seconds > cls.MAX_DURATION_SECONDS
        ):
            raise STTError(
                f"DeepSeek ASR accepts audio up to {cls.MAX_DURATION_SECONDS:g}s; "
                f"this file is {duration_seconds:g}s."
            )
        raw = _read_audio_bytes(
            audio_path, max_bytes=cls.MAX_BYTES, label="DeepSeek ASR",
        )
        filename = Path(audio_path).name or "audio.wav"
        headers = {"Authorization": f"Bearer {utility_api_key(service, STTError)}"}
        try:
            with http_client(service.url, timeout=seconds, transport=transport) as client:
                if check is not None:
                    check()
                reply = client.post(
                    service.url,
                    files={"file": (filename, raw, mime)},
                    headers=headers,
                )
                if not reply.is_success:
                    raise _http_error(reply)
                payload = reply.json()
        except STTError:
            raise
        except httpx2.TimeoutException:
            raise STTError(
                f"The transcription service gave no response within {seconds:g} s."
            ) from None
        except httpx2.HTTPError:
            raise STTError(
                "The connection to the transcription service failed."
            ) from None
        except ValueError:
            raise STTError(
                "The transcription service returned invalid JSON."
            ) from None
        if not isinstance(payload, dict):
            raise STTError("The transcription response was not a JSON object.")
        raw_text = (
            payload.get("text")
            if isinstance(payload.get("text"), str)
            else payload.get("transcript")
            if isinstance(payload.get("transcript"), str)
            else payload.get("result")
            if isinstance(payload.get("result"), str)
            else None
        )
        if raw_text is None:
            raise STTError("The transcription response did not include text.")
        lang = payload.get("language")
        dur_ms = payload.get("duration_ms")
        if isinstance(dur_ms, (int, float)) and not isinstance(dur_ms, bool):
            out_dur = float(dur_ms) / 1000.0
        else:
            out_dur = duration_seconds
        return TranscriptionResponse(
            text=raw_text.strip(),
            language=lang if isinstance(lang, str) and lang else None,
            duration_seconds=out_dur,
            model=None,
            billed=True,
        )


class LocalWhisper:
    """Opportunistic local offline transcription (`whisper-cli` or `whisper`)."""

    NAME = "local_whisper"
    TITLE = "Local Whisper"
    URL = ""
    REQUIRES_MODEL = False
    _BIN_CACHE = None

    @classmethod
    def binary(cls, which=None):
        if which is None:
            now = time.monotonic()
            key = (os.environ.get("PATH", ""), id(shutil.which))
            cached = cls._BIN_CACHE
            if cached is not None and cached[0] == key and now - cached[1] < 5.0:
                return cached[2]
            found_pair = (None, None)
            for name in ("whisper-cli", "whisper"):
                found = shutil.which(name)
                if found:
                    found_pair = (name, found)
                    break
            cls._BIN_CACHE = (key, now, found_pair)
            return found_pair
        for name in ("whisper-cli", "whisper"):
            found = which(name)
            if found:
                return name, found
        return None, None

    @classmethod
    def available(cls, which=None):
        return cls.binary(which)[0] is not None

    MAX_TRANSCRIPT_BYTES = 4 * 1024 * 1024

    @staticmethod
    def _safe_name(path, fallback):
        raw = Path(path).name or fallback
        cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", raw).lstrip(".")
        return cleaned[:120] or fallback

    @classmethod
    def _read_output_text(cls, out_dir, filename, *, max_bytes=None):
        """Read a regular output file under `out_dir` without following symlinks."""
        limit = cls.MAX_TRANSCRIPT_BYTES if max_bytes is None else max_bytes
        if (
            not filename
            or "/" in filename
            or "\\" in filename
            or filename in (".", "..")
        ):
            raise STTError(f"Local Whisper output {filename!r} is invalid.")
        dir_flags = os.O_RDONLY | files.O_DIRECTORY | files.O_NOFOLLOW
        try:
            dir_fd = files.open(str(out_dir), dir_flags)
        except OSError as exc:
            raise STTError(
                f"Local Whisper output directory unavailable: {exc}."
            ) from None
        try:
            file_flags = os.O_RDONLY | files.O_NOFOLLOW | files.O_NONBLOCK
            try:
                fd = files.open(filename, file_flags, dir_fd=dir_fd)
            except FileNotFoundError:
                return None
            except OSError as exc:
                raise STTError(
                    f"Local Whisper output {filename!r} is not a regular file: {exc}."
                ) from None
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode):
                    raise STTError(
                        f"Local Whisper output {filename!r} is not a regular file."
                    )
                if st.st_size > limit:
                    raise STTError(
                        f"Local Whisper output {filename!r} exceeded {limit:,} bytes."
                    )
                chunks = []
                total = 0
                with os.fdopen(fd, "rb") as fh:
                    fd = -1
                    while True:
                        chunk = fh.read(min(65536, limit - total + 1))
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > limit:
                            raise STTError(
                                f"Local Whisper output {filename!r} exceeded "
                                f"{limit:,} bytes."
                            )
                        chunks.append(chunk)
            finally:
                if fd >= 0:
                    files.close(fd)
        finally:
            files.close(dir_fd)
        return b"".join(chunks).decode("utf-8", errors="replace").strip()

    @classmethod
    def _command(cls, *, kind, exe, audio_path, out_dir, model_path=None, language=None,
                 env=None, control_paths=None):
        audio = Path(audio_path).resolve()
        if not audio.is_file():
            raise STTError(f"Audio file does not exist: {audio_path}.")
        out_dir = out_dir.resolve()
        guest_audio = out_dir / ("input-" + cls._safe_name(audio, "audio.wav"))
        inputs = [(audio, guest_audio)]
        if kind == "whisper-cli":
            argv = [exe, "-f", guest_audio, "-nt", "-otxt", "-of", out_dir / "transcript"]
            if model_path:
                model = Path(model_path).expanduser().resolve()
                if not model.is_file():
                    raise STTError(f"Local Whisper model file does not exist: {model_path}.")
                guest_model = out_dir / ("model-" + cls._safe_name(model, "model.bin"))
                inputs.append((model, guest_model))
                argv += ["-m", guest_model]
            if language:
                argv += ["-l", language]
            expected = out_dir / "transcript.txt"
        else:
            argv = [exe, guest_audio, "--output_format", "txt", "--output_dir", out_dir]
            if language:
                argv += ["--language", language]
            expected = guest_audio.with_suffix(".txt")
        spec = offline.prepare(
            argv, out_dir, inputs=inputs, control=control_paths or paths.Paths().control, env=env,
        )
        return spec, expected

    @classmethod
    def transcribe(
        cls,
        service,
        audio_path,
        *,
        media_type,
        language=None,
        prompt=None,
        duration_seconds=None,
        seconds=120,
        transport=None,
        check=None,
        which=None,
        env=None,
        control_paths=None,
    ):
        kind, exe = cls.binary(which)
        if not exe:
            raise STTError(
                "Neither `whisper-cli` nor `whisper` is installed on PATH."
            )
        if check is not None:
            check()
        model_path = (
            os.environ.get("ZERO_WHISPER_MODEL")
            or os.environ.get("WHISPER_MODEL")
        )
        with tempfile.TemporaryDirectory(prefix="zero-whisper-") as tmp_dir:
            out_dir = Path(tmp_dir) / "out"
            out_dir.mkdir(parents=True, exist_ok=True)
            spec, expected_txt = cls._command(
                env=env,
                control_paths=control_paths,
                kind=kind,
                exe=exe,
                audio_path=audio_path,
                out_dir=out_dir,
                model_path=model_path if kind == "whisper-cli" else None,
                language=language,
            )
            try:
                done = offline.run(spec, seconds)
            except subprocess.TimeoutExpired:
                raise STTError(
                    f"Local {kind} did not finish within {seconds:g} s."
                ) from None
            except (OSError, SandboxError) as exc:
                raise STTError(f"Local {kind} could not run: {exc}.") from None
            if done.returncode != 0:
                err = (
                    (done.stderr or "").strip()[-240:]
                    or f"exit code {done.returncode}"
                )
                raise STTError(f"Local {kind} failed: {err}")
            file_text = cls._read_output_text(out_dir, expected_txt.name)
            if file_text is not None:
                text = file_text
            else:
                text = (done.stdout or "").strip()
        return TranscriptionResponse(
            text=text,
            language=language,
            duration_seconds=duration_seconds,
            model=kind,
            billed=False,
        )
