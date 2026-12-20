"""Offline tests for TUI voice helpers and live ZeroApp /dictate, /speak,
and Auto-speak streaming playback flows."""

import base64
import sys
import threading
import time

import pytest

from apps.tui import controller, settings_view
from operating_system import audio
from apps.tui.app import ZeroApp
from apps.tui.widgets import MessageBox, Transcript
from client.connection import ProtocolError
from components.model.apis.tts import pcm16_to_wav
from test_tui import FakeZeroServer, MODES, drive, row, shown, until


class VoiceFakeServer(FakeZeroServer):
    def __init__(self, sessions, logs, *, wav_bytes):
        super().__init__(sessions, logs)
        self.wav_bytes = wav_bytes
        self.transcribe_calls = []
        self.speak_calls = []
        self.stops = []
        self.attachment_reads = []

    def transcribe_audio(self, *, path=None, attachment_id=None, session=None,
                         model=None, service=None, language=None):
        self.transcribe_calls.append({
            "path": path, "session": session, "model": model,
        })
        return {"ok": True, "text": "transcribed from file", "service": "deepseek"}

    def synthesize_speech(self, *, session=None, reply_entry_id=None, text=None,
                          voice=None, service=None, model=None):
        self.speak_calls.append({"session": session, "text": text})
        if text:
            return {
                "ok": True,
                "media_type": "audio/wav",
                "audio_base64": base64.b64encode(self.wav_bytes).decode("ascii"),
            }
        return {
            "ok": True,
            "attachment_id": "att_tts_1",
            "media_type": "audio/wav",
            "cached": False,
        }

    def stop_auto_speak(self, session, reply):
        self.stops.append((session, reply))

    def read_attachment(self, attachment_id, *, session=None):
        self.attachment_reads.append((attachment_id, session))
        return self.wav_bytes


def test_tui_audio_capture_and_playback_detection_and_headless_fallback():
    assert audio.capture_binary(lambda name: None) == (None, None)
    assert audio.playback_binary(lambda name: None) == (None, None)
    assert audio.capture_binary(
        lambda name: "/usr/bin/pw-record" if name == "pw-record" else None,
    ) == ("pw-record", "/usr/bin/pw-record")
    assert audio.playback_binary(
        lambda name: "/usr/bin/paplay" if name == "paplay" else None,
    ) == ("paplay", "/usr/bin/paplay")
    assert audio.play_audio_bytes(b"RIFF", which=lambda _: None) is None


def test_auto_speak_can_stop_a_running_audio_player_or_prevent_a_late_start():
    playback = audio.Playback()
    results = []
    command = [sys.executable, "-IB", "-c", "import time; time.sleep(12)"]
    worker = threading.Thread(target=lambda: results.append(playback.run(command, timeout=4)))
    worker.start()
    end = time.monotonic() + 2
    while time.monotonic() < end:
        with playback.lock:
            if playback.process is not None:
                break
        time.sleep(0.01)
    else:
        pytest.fail("player did not start")
    playback.stop()
    worker.join(2)
    assert not worker.is_alive()
    assert results[0].returncode != 0
    assert playback.run(["never-launch-this-player"], timeout=1).returncode != 0


def test_tui_commands_and_settings_expose_dictate_speak_and_auto_speak():
    assert controller.command("/dictate") == ("/dictate", "")
    assert controller.command("/dictate clip.wav") == ("/dictate", "clip.wav")
    assert controller.command("/speak") == ("/speak", "")
    assert controller.command("/speak hello") == ("/speak", "hello")
    assert "auto_speak" in settings_view.VIEW_ROWS["main"][0]
    assert "auto_speak" in controller.SWITCHED


def test_tui_zero_app_dictate_speak_and_auto_speak_cache(tmp_path, monkeypatch):
    wav = pcm16_to_wav(b"\x01\x00\x02\x00" * 80, sample_rate=24000)
    clip = tmp_path / "voice.wav"
    clip.write_bytes(wav)

    played = []

    def fake_play(raw, suffix=".wav", **kw):
        played.append((len(raw), suffix))
        return "pw-play"

    monkeypatch.setattr(audio, "play_audio_bytes", fake_play)

    zero = VoiceFakeServer(
        [row("a", "here", workspace=str(tmp_path))],
        {"a": []},
        wav_bytes=wav,
    )
    app = ZeroApp(zero, str(tmp_path), session="a", defaults={"modes": MODES})

    async def steps(pilot):
        await until(pilot, lambda: app.lists.sessions and app.opening is None)
        field = app.view.query_one("#message", MessageBox)
        field.focus()

        # 1. /dictate <file> transcribes and fills editable composer box.
        field.value = f"/dictate {clip}"
        await pilot.press("enter")
        await until(pilot, lambda: field.value == "transcribed from file")
        assert len(zero.transcribe_calls) == 1
        assert zero.transcribe_calls[0]["path"] == str(clip.resolve())

        # 2. /speak synthesizes latest reply and plays via OS playback lane.
        field.value = "/speak"
        await pilot.press("enter")
        await until(pilot, lambda: len(played) == 1)
        assert zero.speak_calls[0]["session"] == "a"
        assert zero.attachment_reads[0] == ("att_tts_1", "a")
        assert played[0] == (len(wav), ".wav")

        # 3. Only an active live reply can trigger playback. Even an automatic
        # cache entry stays silent when re-read on a reconnect.
        app.followed({
            "record": {
                "seq": 5,
                "entry": {
                    "type": "media/speech_cache",
                    "id": "cache-1",
                    "origin": "system",
                    "fields": {
                        "reply_entry_id": "rep-1",
                        "text_sha256": "a" * 64,
                        "server": "deepseek",
                        "model": "",
                        "voice": "stella",
                        "attachment_id": "att_auto_2",
                        "media_type": "audio/wav",
                        "size_bytes": len(wav),
                        "auto_speak": True,
                    },
                },
            },
        })
        await pilot.pause()
        assert len(played) == 1

        def event(phase, **more):
            app.followed({"auto_speak": {"phase": phase, "reply_entry_id": "rep-1", "turn_seq": 2, **more}})

        event("preparing")
        assert app.auto_speak.progress.startswith("Synthesizing")
        event("audio", attachment_id="att_auto_2", media_type="audio/wav")
        await until(pilot, lambda: len(played) == 2)
        event("audio", attachment_id="att_auto_3", media_type="audio/wav")
        await until(pilot, lambda: len(played) == 3)
        field.value = "not part of the answer"
        await pilot.press("ctrl+c")
        await until(pilot, lambda: zero.stops == [("a", "rep-1")])
        assert field.value == "not part of the answer"
        assert not app.auto_speak.progress
        event("audio", attachment_id="att_stale", media_type="audio/wav")
        await pilot.pause()
        assert len(played) == 3
        assert ("att_auto_2", "a") in zero.attachment_reads
        # Transcript stays clean (cache entry is non-displayed).
        transcript = app.view.query_one("#transcript", Transcript)
        assert "speech_cache" not in shown(transcript)

    drive(app, steps)


@pytest.mark.parametrize("stage", ["file", "starting", "listening", "unconfirmed", "draft"])
def test_a_session_switch_during_dictation_preserves_both_composers(stage, monkeypatch):
    pending = threading.Event()
    release = threading.Event()
    closed = threading.Event()
    ui = threading.get_ident()
    log = []

    class Watch:
        def __iter__(self):
            yield {"event": "interim", "text": "Partial"}
            closed.wait(5)

        def close(self):
            closed.set()

    class Microphone:
        def __init__(self, sample_rate):
            assert sample_rate == 16000

        def start(self, send, on_error):
            assert threading.get_ident() != ui
            send(b"test")
            return True

        def stop(self):
            assert threading.get_ident() != ui
            log.append("mic stopped")

    class Voice(FakeZeroServer):
        def transcribe_audio(self, **options):
            assert options["session"] == "a"
            pending.set()
            assert release.wait(5)
            return {"text": "Transcribed"}

        def start_dictation(self, **options):
            assert options == {"session": "a"}
            if stage == "starting":
                pending.set()
                assert release.wait(5)
            return {"dictation_id": "voice"}

        def send_dictation_chunk(self, did, seq, data, **options):
            log.append((did, seq, data))

        def watch_dictation(self, did):
            return Watch()

        def stop_dictation(self, did, *, allow_draft):
            assert allow_draft
            assert closed.is_set()
            log.append("stop")
            pending.set()
            assert release.wait(5)
            if stage == "unconfirmed":
                raise ProtocolError("Review the draft.", draft="Unconfirmed words")
            if stage == "draft":
                return {"draft": "Editable words"}
            return {"text": "Transcribed"}

        def cancel_dictation(self, did):
            log.append("cancel")

    monkeypatch.setattr(audio, "capture_binary", lambda: ("capture", "fake"))
    monkeypatch.setattr(audio, "MicCapture", Microphone)
    app = ZeroApp(Voice([row("a"), row("b")], {}), "/w", session="a")

    async def steps(pilot):
        field = app.view.query_one("#message")
        field.value = "Review"
        app.handle_dictate("clip.wav" if stage == "file" else "")
        try:
            if stage in ("listening", "unconfirmed", "draft"):
                await until(pilot, lambda: field.value == "Review Partial")
                field.value += " later"
            else:
                await until(pilot, pending.is_set)
            if stage == "file":
                field.value = "Review this"
            app.open("b")
            await until(pilot, lambda: app.client.session == "b")
            assert not field.value and app.dictation_state is None
            field.value = "Separate conversation"
            await until(pilot, pending.is_set)
        finally:
            release.set()
        await until(pilot, lambda: not app.requests.open)
        await pilot.pause()
        assert field.value == "Separate conversation"
        app.open("a")
        await until(pilot, lambda: app.client.session == "a")
        if stage == "file":
            assert field.value == "Review this Transcribed"
        elif stage == "starting":
            assert field.value == "Review" and log == ["cancel"]
        elif stage == "unconfirmed":
            assert field.value == "Review Unconfirmed words later"
        elif stage == "draft":
            assert field.value == "Review Editable words later"
        else:
            assert field.value == "Review Transcribed later"
            assert log == [("voice", 0, b"test"), "mic stopped", "stop"]
        assert not app.connection.sent

    drive(app, steps)


@pytest.mark.parametrize("ending", ["confirmed", "manual", "draft", "edited", "switch"])
def test_enter_during_dictation_waits_for_the_original_confirmed_message(ending, monkeypatch):
    from apps.tui.dictation import Dictation
    finishing = threading.Event()
    release = threading.Event()

    def record(capture, options, started, preview):
        started()
        preview("send")
        assert capture.stopped.wait(5)
        finishing.set()
        assert release.wait(5)
        return {"draft" if ending in ("manual", "draft") else "text": "send nothing"}

    monkeypatch.setattr(audio, "capture_binary", lambda: ("capture", "fake"))
    monkeypatch.setattr(Dictation, "record", record)
    app = ZeroApp(FakeZeroServer([row("a"), row("b")], {}), "/w", session="a")

    async def steps(pilot):
        field = app.view.query_one("#message")
        await until(pilot, lambda: app.client.session == "a")
        app.handle_dictate("")
        try:
            await until(pilot, lambda: field.value == "send")
            if ending == "manual":
                app.handle_dictate("stop")
            else:
                app.submit(field)
            await until(pilot, finishing.is_set)
            assert not app.connection.sent
            if ending == "edited":
                field.value += " later"
            if ending == "switch":
                app.open("b")
                await until(pilot, lambda: app.client.session == "b")
        finally:
            release.set()
        await until(pilot, lambda: not app.requests.open)
        await pilot.pause()
        if ending == "confirmed":
            assert [text for text, _ in app.connection.sent] == ["send nothing"]
            assert not field.value
        else:
            assert not app.connection.sent
            if ending == "switch":
                assert not field.value
            else:
                assert field.value == ("send nothing later" if ending == "edited" else "send nothing")
    drive(app, steps)
