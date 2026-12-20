"""HTTP door dictation/speech relay tests and unconditional Playwright browser test."""

import base64
import json
import os
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlencode

import httpx2

HERE = Path(__file__).resolve().parent
if __name__ == "__main__":
    sys.path[:0] = [str(HERE.parents[2]), str(HERE)]

import assembly
from operating_system import process_identity
import settings
from apps.http_door.door import Door
from apps.http_door.guard import sign_in_code
from browser_env import node_env
from client import launcher
from client.connection import NoAnswer, read_token
from components.media.transcribe import Media as MediaCarrier
from components.model import connect
from components.model.apis.tts import pcm16_to_wav
from dev.evalkit.scripted import ScriptedModel
from dev.tests.http_door.test_attachments_http import http_call, pair_cookie, tiny_png
from paths import Paths
from server.main import build_runtime
from server.server import Server, take_lock


MEDIA_ORIGIN = httpx2.URL("https://media.example.test")
MEDIA_KEY = "synthetic-media-key"


def serve_voice(paths, work, script):
    model = ScriptedModel(script)
    wav = pcm16_to_wav(b"\x01\x00\x02\x00" * 160, sample_rate=24000)
    png = tiny_png()

    def media_handler(request):
        assert (request.url.scheme, request.url.netloc) == (
            MEDIA_ORIGIN.scheme, MEDIA_ORIGIN.netloc,
        )
        assert request.headers["authorization"] == f"Bearer {MEDIA_KEY}"
        if request.url.path == "/v1/tools/asr":
            return httpx2.Response(
                200, json={"text": "Create a minimal monochrome badge"},
            )
        if request.url.path == "/v1/tools/tts":
            if json.loads(request.content)["text"] == "Hold this section.":
                until = time.monotonic() + 10
                while not (work / "continue").exists():
                    if time.monotonic() > until:
                        raise AssertionError("Stop did not interrupt synthesis")
                    time.sleep(0.02)
            return httpx2.Response(
                200, content=wav, headers={"content-type": "audio/wav"},
            )
        if request.url.path == "/v1/images/generations":
            return httpx2.Response(200, json={
                "output_format": "png",
                "data": [{"b64_json": base64.b64encode(png).decode("ascii")}],
            })
        return httpx2.Response(404)

    transport = httpx2.MockTransport(media_handler)

    def make_session(sid, info, log=None, ask=None):
        kwargs = {} if ask is None else {"ask": ask}
        carrier = MediaCarrier(transport=transport, model_server="deepseek")
        return assembly.server_session(
            paths,
            sid,
            info,
            log=log,
            client=model,
            config=cfg,
            instructions=None,
            workspace=work,
            workspace_writes=True,
            media=carrier,
            **kwargs,
        )

    with take_lock(paths) as lease:
        paths.make()
        (paths.home / "models.toml").write_text(
            f'[deepseek]\nurl = "{MEDIA_ORIGIN}"\n'
            'context_window = 65536\nstt_api = "deepseek_audio"\ntts_api = "deepseek_speech"\n'
            'image_api = "openai_images"\nimage_model = "img-1"\n'
        )
        connect.set_key("deepseek", MEDIA_KEY)
        cfg_path = paths.home / "config.toml"
        cfg_path.write_text(
            f"file_format = {settings.FILE_FORMAT}\n"
            'model = "deepseek/swift"\n'
            'mode = "full"\n'
        )
        cfg = settings.Config(cfg_path)
        runtime = build_runtime(
            paths,
            make_session,
            config=cfg,
            model="deepseek/swift",
            mode="full",
            default_model="deepseek/swift",
            media_transport=transport,
        )
        Server(runtime, paths, lock=lease).serve()


@contextmanager
def voice_server(paths, tmp_path, script):
    """Serve the real control socket from a process outside the clients' ancestry."""
    work = tmp_path / "work"
    work.mkdir()
    script_file = tmp_path / "model.json"
    script_file.write_text(json.dumps(script))
    server_log = tmp_path / "voice-server.log"
    env = {**os.environ, **paths.environment()}
    env.pop(process_identity.UNIT_ENV, None)
    env.pop("DEEPSEEK_API_KEY", None)
    with server_log.open("wb") as output:
        server = subprocess.Popen(
            [sys.executable, "-IB", str(Path(__file__).resolve()), str(work), str(script_file)],
            env=env, cwd=tmp_path, stdin=subprocess.DEVNULL,
            stdout=output, stderr=subprocess.STDOUT,
        )
    try:
        deadline = time.monotonic() + 15
        while True:
            try:
                hello = launcher.hello(paths, timeout=0.5)
            except NoAnswer:
                hello = None
            if hello is not None:
                assert hello["pid"] == server.pid
                break
            assert server.poll() is None and time.monotonic() < deadline, server_log.read_text()
            time.sleep(0.05)

        door = Door(paths, 0, ensure=lambda: None)
        thread = threading.Thread(target=door.serve, daemon=True)
        thread.start()
        try:
            yield door, work
        finally:
            door.stop()
            thread.join(10)
            assert not thread.is_alive()
    finally:
        if server.poll() is None:
            server.terminate()
            try:
                server.wait(timeout=15)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait(timeout=5)


def test_http_door_dictation_and_speech_endpoints(paths, tmp_path):
    with voice_server(paths, tmp_path, [{"content": "Hello spoken world."}]) as (door, _):
        cookie = pair_cookie(door.port, paths)

        # Verify AudioWorklet is served under /ui/components/media/mic_worklet.js.
        st, hdrs, body = http_call(
            door.port, "GET", "/ui/components/media/mic_worklet.js", cookie=cookie,
        )
        assert st == 200
        assert b'registerProcessor("zero-mic-pcm"' in body

        # Pre-session dictation start -> chunk -> stop.
        st, _, raw = http_call(
            door.port, "POST", "/api/dictation",
            cookie=cookie,
            body=json.dumps({"model": "deepseek/swift"}).encode(),
            headers={"Content-Type": "application/json"},
        )
        assert st == 200, raw
        started = json.loads(raw)
        assert started["ok"] is True
        did = started["dictation_id"]

        st, _, raw = http_call(
            door.port, "POST", f"/api/dictation/{did}/chunk",
            cookie=cookie,
            body=json.dumps({
                "seq": 0,
                "data": base64.b64encode(b"\x01\x00" * 160).decode("ascii"),
                "sample_rate": 16000,
            }).encode(),
            headers={"Content-Type": "application/json"},
        )
        assert st == 200, raw

        st, _, raw = http_call(
            door.port, "POST", f"/api/dictation/{did}/stop", cookie=cookie,
            body=b'{"allow_draft":"false"}', headers={"Content-Type": "application/json"},
        )
        assert st == 400 and "allow_draft" in json.loads(raw)["error"], raw
        st, _, raw = http_call(
            door.port, "POST", f"/api/dictation/{did}/stop",
            cookie=cookie,
            body=b"",
        )
        assert st == 200, raw
        stopped = json.loads(raw)
        assert stopped["text"] == "Create a minimal monochrome badge"

        # Standalone /api/speech synthesis works over HTTP door.
        st, _, raw = http_call(
            door.port, "POST", "/api/speech",
            cookie=cookie,
            body=json.dumps({"text": "Test speech"}).encode(),
            headers={"Content-Type": "application/json"},
        )
        assert st == 200, raw
        spoken = json.loads(raw)
        assert spoken["ok"] is True
        assert base64.b64decode(spoken["audio_base64"]).startswith(b"RIFF")


def test_browser_voice_dictation_listen_autospeak_and_media_cards(paths, tmp_path):
    script = [
        {"tools": [("generate_image", {"prompt": "monochrome badge"})]},
        {"content": "Created your badge."},
        {"content": "Goodbye from ZERO."},
        {"content": "First sentence. And the next."},
        {"content": "Hold this section. This should not play."},
        {"content": "Before toggle."},
        {"content": "Before send."},
        {"content": "Before dictation."},
        {"content": "Before switch."},
        {"content": "New draft reply."},
    ]
    with voice_server(paths, tmp_path, script) as (door, work):
        code = sign_in_code(read_token(paths.app_token))
        qs = urlencode({"sign_in": code, "workspace": str(work)})
        url = f"http://127.0.0.1:{door.port}/?{qs}"
        entry_file = tmp_path / "entry.json"
        entry_file.write_text(json.dumps({"url": url, "resume": str(work / "continue")}))
        done = subprocess.run(
            ["node", str(HERE / "browser_voice_media.mjs"), str(entry_file)],
            env=node_env(),
            capture_output=True,
            text=True,
            timeout=90,
        )
        assert done.returncode == 0, done.stdout + "\n" + done.stderr


if __name__ == "__main__":
    work, script = map(Path, sys.argv[1:])
    serve_voice(Paths(), work, json.loads(script.read_text()))
