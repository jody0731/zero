"""Playwright browser E2E test for 7.9.5 Wave 2 model configuration UX:
Settings live effort labeling for the tool route, Settings -> Models api_title /
Context window / Check features +
cache invalidation, Session details Context window edit & conditional Reset to
automatic, cancel-rollback race recovery, and native Google Interactions."""

import json
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlencode

from apps.http_door.door import Door
from apps.http_door.guard import sign_in_code
from browser_env import node_env
from client.connection import Connection, NotRunning, read_token
from credential_fixtures import seed_model_key
from fake_server import FakeServer
from first_party import chat_metadata
import components.model.servers as servers
import paths as home_paths

HERE = Path(__file__).parent
LAUNCH_SERVER = """
import sys
sys.path.insert(0, sys.argv[1])
from components.model import servers
from paths import Paths
from server.main import run

catalog = servers.catalog()
catalog["google"] = {**catalog["google"], "url": sys.argv[2]}
catalog["openai"] = {**catalog["openai"], "url": sys.argv[3]}
run(Paths())
"""


class _GoogleLoopback:
    """Loopback server speaking Google /v1beta/models and /v1beta/interactions."""

    def __init__(self, key="synthetic-google-browser-key"):
        self.key = key
        self.requests = []
        self._server = None
        self._thread = None

    def __enter__(self):
        parent = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                return

            def _send_json(self, status, payload):
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _send_sse(self, events):
                body = "".join(
                    f"event: {name}\ndata: {json.dumps(data)}\n\n"
                    for name, data in events
                ) + "event: done\ndata: [DONE]\n\n"
                raw = body.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                if self.headers.get("x-goog-api-key") != parent.key:
                    self._send_json(401, {"error": {"message": "bad key"}})
                    return
                parent.requests.append(("GET", self.path, None))
                if self.path.startswith("/v1beta/models"):
                    self._send_json(200, {
                        "models": [{
                            "name": "models/aurora",
                            "supportedGenerationMethods": ["generateContent"],
                            "thinking": True,
                            "supportedThinkingLevels": ["low", "medium", "high", "xhigh"],
                            "inputTokenLimit": 1_048_576,
                            "outputTokenLimit": 65_536,
                        }],
                    })
                    return
                self._send_json(404, {"error": {"message": "not found"}})

            def do_POST(self):
                if self.headers.get("x-goog-api-key") != parent.key:
                    self._send_json(401, {"error": {"message": "bad key"}})
                    return
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length)) if length else {}
                parent.requests.append(("POST", self.path, body))
                if self.path == "/v1beta/interactions":
                    text = '{"colour": "blue"}' if body.get("response_format") else "ok"
                    self._send_sse([
                        ("step.start", {
                            "event_type": "step.start",
                            "index": 0,
                            "step": {"type": "model_output"},
                        }),
                        ("step.delta", {
                            "event_type": "step.delta",
                            "index": 0,
                            "delta": {"type": "text", "text": text},
                        }),
                        ("step.stop", {"event_type": "step.stop", "index": 0}),
                        ("interaction.completed", {
                            "event_type": "interaction.completed",
                            "interaction": {
                                "id": "int_1",
                                "status": "completed",
                                "usage": {
                                    "total_input_tokens": 12,
                                    "total_cached_tokens": 0,
                                    "total_output_tokens": 4,
                                    "total_thought_tokens": 0,
                                },
                            },
                        }),
                    ])
                    return
                self._send_json(404, {"error": {"message": "not found"}})

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(
            target=self._server.serve_forever, daemon=True,
        )
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._server.shutdown()
        self._server.server_close()

    @property
    def url(self):
        host, port = self._server.server_address
        return f"http://{host}:{port}/v1beta"


def test_browser_model_config_ux_and_google_interactions(
    paths, tmp_path, monkeypatch,
):
    for name in servers.key_envs():
        monkeypatch.delenv(name, raising=False)
    workspace = tmp_path / "work"
    workspace.mkdir()

    with (
        _GoogleLoopback() as google,
        FakeServer(models=["prism-standard"], model_metadata=chat_metadata, key="synthetic-openai-key") as openai,
        FakeServer(models=["unknown"]) as local,
    ):
        home_paths.models_file().write_text(
            '[openai]\napi = "chat_completions"\nchat_tool_efforts = ["default"]\n'
            f'[mine]\nurl = "{local.url}"\n'
        )
        seed_model_key("google", google.key, google.url)
        seed_model_key("openai", "synthetic-openai-key", openai.url)
        home_paths.config_file().write_text(
            'model = "google/aurora"\nthinking_effort = "high"\n'
        )

        command = [
            sys.executable, "-c", LAUNCH_SERVER,
            str(HERE.parents[2]), google.url, openai.url,
        ]
        server = subprocess.Popen(
            command, cwd=tmp_path, stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE, text=True,
        )
        try:
            connection = Connection(paths)
            deadline = time.monotonic() + 15
            while True:
                try:
                    connection.hello()
                    break
                except NotRunning:
                    assert server.poll() is None and time.monotonic() < deadline
                    time.sleep(0.05)
            # Prime directories so pickers list google, openai, and mine models.
            connection.models()
            door = Door(paths, 0, ensure=lambda: None)
            door_thread = threading.Thread(target=door.serve, daemon=True)
            door_thread.start()
            try:
                code = sign_in_code(read_token(paths.app_token))
                query = urlencode({
                    "sign_in": code,
                    "view": "new",
                    "workspace": str(workspace),
                })
                entry = tmp_path / "model-config-entry.json"
                entry.write_text(json.dumps({
                    "url": f"http://zero.localhost:{door.port}/?{query}",
                    "googleUrl": google.url,
                }))
                entry.chmod(0o600)
                result = subprocess.run(
                    ["node", str(HERE / "browser_model_config.mjs"), str(entry)],
                    cwd=tmp_path, env=node_env(),
                    capture_output=True, text=True, timeout=90,
                )
                assert result.returncode == 0, result.stdout + result.stderr
            finally:
                door.stop()
                door_thread.join(10)
        finally:
            server.terminate()
            server.wait(timeout=15)
        assert any(path == "/v1beta/interactions" for _, path, _ in google.requests)
