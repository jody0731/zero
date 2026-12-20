"""Offline tests for CLI `zero transcribe`, `zero speak`, `auto_speak`, and doctor."""

import base64
import json

from apps.cli import commands, main as zero
from components.media import manifest as media_manifest
from components.model.apis.tts import pcm16_to_wav


class _FakeConn:
    def __init__(self):
        self.calls = []
        self.wav = pcm16_to_wav(b"\x01\x00" * 100, sample_rate=24000)

    def sessions(self):
        return [{"id": "s1-abc", "state": "idle", "mode": "workspace",
                 "model": "deepseek/swift", "workspace": "/w",
                 "title": "Demo", "updated_at": 0, "ask": None}]

    def transcribe_audio(self, **kwargs):
        self.calls.append(("media/transcribe", kwargs))
        return {
            "ok": True,
            "text": "hello from clip",
            "service": "deepseek",
            "media_type": "audio/wav",
        }

    def synthesize_speech(self, **kwargs):
        self.calls.append(("speech/synthesize", kwargs))
        if kwargs.get("session"):
            return {
                "ok": True,
                "attachment_id": "att_tts_1",
                "media_type": "audio/wav",
                "size_bytes": len(self.wav),
                "service": "deepseek",
                "cached": False,
            }
        return {
            "ok": True,
            "audio_base64": base64.b64encode(self.wav).decode("ascii"),
            "media_type": "audio/wav",
            "size_bytes": len(self.wav),
            "service": "deepseek",
            "cached": False,
        }

    def read_attachment(self, aid, session=None):
        self.calls.append(("attachment/read", aid, session))
        return self.wav

    def set(self, sid, **kwargs):
        self.calls.append(("session/set", sid, kwargs))
        return {"ok": True, "set": {k: v for k, v in kwargs.items() if v is not None}}


def test_cli_transcribe_and_speak_and_auto_speak(tmp_path):
    clip = tmp_path / "note.wav"
    clip.write_bytes(pcm16_to_wav(b"\x00\x00" * 100, sample_rate=16000))
    conn = _FakeConn()
    lines = []

    rc = commands.run(["transcribe", str(clip)], conn, out=lines.append)
    assert rc == 0
    assert lines[-1] == "hello from clip"
    assert conn.calls[-1][0] == "media/transcribe"

    out_wav = tmp_path / "spoken.wav"
    lines.clear()
    rc = commands.run(
        ["speak", "Hello world", "--output", str(out_wav)], conn, out=lines.append,
    )
    assert rc == 0
    assert out_wav.read_bytes().startswith(b"RIFF")

    lines.clear()
    rc = commands.run(
        ["speak", "--session", "s1", "--json"], conn, out=lines.append,
    )
    assert rc == 0
    payload = json.loads(lines[-1])
    assert payload["attachment_id"] == "att_tts_1"

    lines.clear()
    rc = commands.run(
        ["session", "set", "s1", "--auto-speak", "on"], conn, out=lines.append,
    )
    assert rc == 0
    assert conn.calls[-1] == ("session/set", "s1-abc", {"auto_speak": "on"})

    _, args = zero.parser_for(["transcribe", str(clip)])
    assert args.command == "family"
    _, args = zero.parser_for(["speak", "hello"])
    assert args.command == "family"


def test_doctor_reports_opportunistic_audio_binaries():
    missing = media_manifest.audio_binary_notes(which=lambda _: None)
    assert len(missing) == 2
    assert all(row.status == "note" for row in missing)

    present = media_manifest.audio_binary_notes(
        which=lambda name: (
            f"/usr/bin/{name}" if name in ("pw-record", "pw-play") else None
        ),
    )
    assert len(present) == 2
    assert all(row.status == "ok" for row in present)
