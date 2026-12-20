"""Offline tests for all 4 STT_APIS and Auto isolation."""

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
import wave

import httpx2
import pytest
from credential_fixtures import fixture_key, utility_service

from components.attachments.service import AttachmentsService, SessionAttachments
from components.attachments.store import SCHEMA as ATT_SCHEMA
from components.media.service import MediaService
from components.media import transcribe as media_transcribe
from components.model.apis import stt
from components.sandbox.sandbox import Sandbox
from server.store import Store


def _make_wav(path, seconds=1.0, sample_rate=8000):
    frames = b"\x00\x00" * int(seconds * sample_rate)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(frames)
    return path


def _make_session_attachments(tmp_path):
    home = tmp_path / "home"
    state = home / "state"
    db = Store(state / "state.sqlite", schemas=(ATT_SCHEMA,))
    runtime = SimpleNamespace(
        store=db,
        paths=SimpleNamespace(state=state, sessions=state / "sessions"),
        config=lambda: {
            "max_attachment_megabytes": 100,
            "max_attachment_store_megabytes": 4096,
        },
    )
    svc = AttachmentsService()
    svc.attach(runtime)
    svc.begin()
    return SessionAttachments(svc, "sess1"), svc


def _fake_services(include_local=False):
    services = {
        "openai": utility_service(
            "openai", "OpenAI", "https://api.openai.com/v1/audio/transcriptions",
            stt.OpenAIAudio, model="studio-transcribe", key="sk-openai-secret",
        ),
        "google": utility_service(
            "google", "Google Gemini",
            "https://generativelanguage.googleapis.com/v1beta/interactions",
            stt.GoogleAudio, model="cloud-transcribe", key="sk-google-secret",
        ),
        "deepseek": utility_service(
            "deepseek", "DeepSeek", "https://api.deepseek.com/v1/tools/asr",
            stt.DeepSeekAudio, model=None, key="sk-deepseek-secret",
        ),
    }
    if include_local:
        services["local_whisper"] = utility_service(
            "local_whisper", "Local Whisper", "", stt.LocalWhisper, keyless=True,
        )
    return services


@pytest.mark.parametrize("name", ["openai", "deepseek", "google"])
def test_batch_stt_http_errors_keep_named_fields_and_ignore_headers(tmp_path, name):
    audio = _make_wav(tmp_path / "clip.wav")
    service = _fake_services()[name]

    def handler(request):
        if name == "google":
            assert json.loads(request.content)["store"] is False
        detail = {"code": fixture_key(service), "message": f"denied\t{fixture_key(service)}"}
        return httpx2.Response(
            401,
            json=[{"error": detail}],
            headers={"X-Credential": "unrelated-secret"},
        )

    with pytest.raises(stt.STTError) as error:
        service.api.transcribe(
            service, audio, media_type="audio/wav",
            transport=httpx2.MockTransport(handler),
        )
    assert str(error.value) == f"HTTP 401 (Unauthorized). {fixture_key(service)} · denied {fixture_key(service)}"


def test_keyless_media_transcribe_preserves_the_word_none(tmp_path):
    audio = _make_wav(tmp_path / "clip.wav")
    route = utility_service(
        "deepseek", "DeepSeek", "https://speech.example/asr", stt.DeepSeekAudio,
        key="none",
    )
    service = MediaService(
        stt_services_provider=lambda: {"deepseek": route},
        transport=httpx2.MockTransport(lambda request: httpx2.Response(
            200, json={"text": "none of the above"},
        )),
    )
    from paths import Paths
    service.attach(SimpleNamespace(model="deepseek/swift", config=lambda: {}, paths=Paths(tmp_path)))
    result = service.media_transcribe({"path": str(audio)})
    assert result["text"] == "none of the above"


def test_openai_audio_multipart_and_raw_transcript(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    wav = _make_wav(ws / "clip.wav")
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = request.read()
        return httpx2.Response(
            200,
            json={
                "text": "um hello world exact raw",
                "language": "en",
                "duration": 1.0,
            },
        )

    monkeypatch.setattr(
        media_transcribe, "available_stt_services", lambda: _fake_services(),
    )
    media = media_transcribe.Media(
        transport=httpx2.MockTransport(handler), model_server="openai",
    )
    res = media_transcribe.transcribe_audio(
        path="clip.wav", language="en", sandbox=Sandbox(ws), media=media,
    )
    assert not res.failed
    assert seen["url"] == "https://api.openai.com/v1/audio/transcriptions"
    assert seen["auth"] == "Bearer sk-openai-secret"
    assert b"studio-transcribe" in seen["body"]
    assert "um hello world exact raw" in res.text
    assert res.fields["service"] == "openai"
    assert res.fields["model"] == "studio-transcribe"
    assert res.fields["path"] == str(wav.resolve())


def test_google_audio_interactions_store_false_and_attachment_provenance(
    tmp_path, monkeypatch,
):
    ws = tmp_path / "ws"
    ws.mkdir()
    wav = _make_wav(ws / "note.wav")
    sess_att, _ = _make_session_attachments(tmp_path)
    meta, _ = sess_att.add_file(wav, name="note.wav")
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["key"] = request.headers.get("x-goog-api-key")
        seen["json"] = json.loads(request.read().decode("utf-8"))
        return httpx2.Response(
            200,
            json={
                "outputs": [{
                    "type": "model_output",
                    "content": [{"type": "text", "text": "raw google transcript"}],
                }],
            },
        )

    monkeypatch.setattr(
        media_transcribe, "available_stt_services", lambda: _fake_services(),
    )
    media = media_transcribe.Media(
        transport=httpx2.MockTransport(handler), model_server="google",
    )
    res = media_transcribe.transcribe_audio(
        attachment_id=meta["attachment_id"],
        sandbox=Sandbox(ws),
        media=media,
        session_attachments=sess_att,
    )
    assert not res.failed
    expected_url = (
        "https://generativelanguage.googleapis.com/v1beta/interactions"
    )
    assert seen["url"] == expected_url
    assert seen["key"] == "sk-google-secret"
    assert seen["json"]["model"] == "cloud-transcribe"
    assert seen["json"]["store"] is False
    assert seen["json"]["input"][0]["content"][0]["type"] == "audio"
    assert "raw google transcript" in res.text
    assert res.fields["attachment_id"] == meta["attachment_id"]
    assert res.fields["service"] == "google"


def test_deepseek_audio_no_model_param_and_format_size_duration_guards(
    tmp_path, monkeypatch,
):
    ws = tmp_path / "ws"
    ws.mkdir()
    wav = _make_wav(ws / "speech.wav", seconds=1.0)
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["body"] = request.read()
        return httpx2.Response(200, json={"text": "deepseek verbatim"})

    monkeypatch.setattr(
        media_transcribe, "available_stt_services", lambda: _fake_services(),
    )
    media = media_transcribe.Media(
        transport=httpx2.MockTransport(handler), model_server="deepseek",
    )
    res = media_transcribe.transcribe_audio(
        path="speech.wav", sandbox=Sandbox(ws), media=media,
    )
    assert not res.failed
    assert seen["url"] == "https://api.deepseek.com/v1/tools/asr"
    assert b'name="model"' not in seen["body"]
    assert "deepseek verbatim" in res.text
    assert "model" not in res.fields

    # Rejects MP3 (only WAV/Opus accepted).
    mp3 = ws / "song.mp3"
    mp3.write_bytes(
        b"ID3\x03\x00\x00\x00\x00\x00\x00" + b"\xff\xfb\x90\x00" + b"\x00" * 64
    )
    bad_fmt = media_transcribe.transcribe_audio(
        path="song.mp3", sandbox=Sandbox(ws), media=media,
    )
    assert bad_fmt.failed and "WAV or Opus" in bad_fmt.text

    # Rejects > 120s audio before sending.
    with pytest.raises(stt.STTError, match="120s"):
        stt.DeepSeekAudio.transcribe(
            _fake_services()["deepseek"],
            wav,
            media_type="audio/wav",
            duration_seconds=125.0,
        )

    # Rejects > 8 MiB before sending.
    huge = ws / "huge.wav"
    huge.write_bytes(b"RIFF" + b"\x00" * (8 * 1024 * 1024 + 16))
    with pytest.raises(stt.STTError, match="8 MiB"):
        stt.DeepSeekAudio.transcribe(
            _fake_services()["deepseek"],
            huge,
            media_type="audio/wav",
        )


def test_local_whisper_cli_invocation_and_keyless_fallback(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    wav = _make_wav(ws / "local.wav")
    ran = {}

    from operating_system.linux import sandbox as native
    from operating_system import offline

    def fake_run(spec, timeout):
        ran["cmd"] = cmd = native.command(spec)
        ran["env"] = dict(spec.environment)
        bind_idx = cmd.index("--bind")
        host_out = Path(cmd[bind_idx + 1])
        assert str(host_out) == cmd[bind_idx + 2] == ran["env"]["TMPDIR"]
        (host_out / "transcript.txt").write_text("local whisper text\n")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(
        stt.LocalWhisper,
        "binary",
        classmethod(lambda cls, which=None: ("whisper-cli", "/usr/bin/whisper-cli")),
    )
    monkeypatch.setattr(
        offline, "run", fake_run,
    )
    # Use LocalWhisper directly and verify bwrap isolation & key stripping.
    monkeypatch.setenv("OPENAI_API_KEY", "sk-leak-check")
    monkeypatch.setattr(
        media_transcribe, "available_stt_services",
        lambda: _fake_services(include_local=True),
    )
    # Active server "qwen" has no stt_api -> falls back ONLY to keyless local_whisper!
    media = media_transcribe.Media(model_server="qwen")
    res = media_transcribe.transcribe_audio(
        path="local.wav", sandbox=Sandbox(ws), media=media,
    )
    assert not res.failed
    assert "local whisper text" in res.text
    assert res.fields["service"] == "local_whisper"
    assert "OPENAI_API_KEY" not in ran["env"]
    assert Path(ran["cmd"][0]).name == "bwrap"
    assert "--unshare-net" in ran["cmd"]
    assert "--ro-bind" in ran["cmd"]


def test_auto_skips_other_unsaved_keys_for_transcription(
    tmp_path, monkeypatch,
):
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_wav(ws / "voice.wav")
    called = []

    def fail_if_called(request):
        called.append(str(request.url))
        return httpx2.Response(500)

    monkeypatch.setattr(
        media_transcribe, "available_stt_services",
        lambda: _fake_services(include_local=False),
    )
    # Active session model is on "qwen" (no stt_api), no local_whisper installed.
    session = SimpleNamespace(
        model=SimpleNamespace(server=SimpleNamespace(name="qwen")),
        settings={"stt_service": "auto"},
    )
    media = media_transcribe.Media(transport=httpx2.MockTransport(fail_if_called))
    media.bind_session(session)

    res = media_transcribe.transcribe_audio(
        path="voice.wav", sandbox=Sandbox(ws), media=media, media_session=session,
    )
    assert res.failed
    assert called == []

    # Explicitly naming another paid provider while on auto is refused.
    cross = media_transcribe.transcribe_audio(
        path="voice.wav",
        service="openai",
        sandbox=Sandbox(ws),
        media=media,
        media_session=session,
    )
    assert cross.failed
    assert "another paid server" in cross.text
    assert called == []

    # Switching session.settings["stt_service"] = "off" refuses transcription.
    session.settings["stt_service"] = "off"
    off = media_transcribe.transcribe_audio(
        path="voice.wav", sandbox=Sandbox(ws), media=media, media_session=session,
    )
    assert off.failed and "is off" in off.text

    # Switching live session.model to deepseek under auto picks deepseek!
    session.settings["stt_service"] = "auto"
    session.model = SimpleNamespace(server=SimpleNamespace(name="deepseek"))

    def ds_handler(request):
        called.append(str(request.url))
        return httpx2.Response(200, json={"text": "switched to deepseek"})

    media.transport = httpx2.MockTransport(ds_handler)
    switched = media_transcribe.transcribe_audio(
        path="voice.wav", sandbox=Sandbox(ws), media=media, media_session=session,
    )
    assert not switched.failed
    assert switched.fields["service"] == "deepseek"
    assert "switched to deepseek" in switched.text


def test_audio_staging_uses_the_read_only_offline_mount_plan(
    tmp_path, monkeypatch,
):
    workspace = tmp_path / "workspace"
    stage = tmp_path / "stage"
    cover = workspace / "custody"
    monkeypatch.setenv("ZERO_CUSTODY_DIR", str(cover))
    for folder in (workspace, stage, cover):
        folder.mkdir()
    voice = _make_wav(workspace / "voice.wav")
    staged = stage / voice.name
    commands = []

    from operating_system.linux import sandbox as linux
    build = linux.command

    def observe(spec):
        command = build(spec)
        commands.append(command)
        assert "--unshare-net" in command
        return command

    monkeypatch.setattr(linux, "command", observe)
    assert media_transcribe._stage_sandbox_audio_path(
        Sandbox(workspace), voice.name, stage,
    ) == (str(voice), str(staged), None)
    command, = commands
    assert command[command.index(str(workspace)) - 1] == "--ro-bind"
    assert command.index(str(workspace)) < command.index(str(cover)) < command.index(str(stage))
    assert staged.read_bytes() == voice.read_bytes()


def test_google_audio_failed_or_cancelled_status_raises_stt_error(tmp_path):
    wav = _make_wav(tmp_path / "bad.wav")
    svc = _fake_services()["google"]
    for status, extra, diagnostic in (
        (
            "failed",
            {"error": {"code": fixture_key(svc), "message": f"audio corrupt {fixture_key(svc)}"}},
            f" {fixture_key(svc)} · audio corrupt {fixture_key(svc)}",
        ),
        ("cancelled", {}, ""),
    ):
        transport = httpx2.MockTransport(
            lambda _req, st=status, ex=extra: httpx2.Response(
                200, json={"status": st, **ex},
            )
        )
        with pytest.raises(stt.STTError) as error:
            stt.GoogleAudio.transcribe(
                svc, wav, media_type="audio/wav", transport=transport,
            )
        assert str(error.value) == (
            f"The transcription interaction did not complete ({status}).{diagnostic}"
        )


def test_transcribe_sandbox_staging_refuses_hidden_private_file(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    secret_dir = tmp_path / "hidden-audio"
    secret_dir.mkdir()
    secret_wav = _make_wav(secret_dir / "secret.wav")
    box = Sandbox(ws, private=[secret_dir])
    monkeypatch.setattr(
        media_transcribe, "available_stt_services", lambda: _fake_services(),
    )
    media = media_transcribe.Media(
        transport=httpx2.MockTransport(lambda _req: httpx2.Response(500)),
        model_server="openai",
    )
    res = media_transcribe.transcribe_audio(
        path=str(secret_wav), sandbox=box, media=media,
    )
    assert res.failed
    assert "doesn't exist" in res.text.lower()
