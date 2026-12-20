"""Exercise first use through the real app protocol on disposable local endpoints."""

import json
import os
from pathlib import Path
import subprocess
import sys
import threading
from time import monotonic, sleep

import pytest

from apps.http_door.door import Door
from apps.http_door.guard import sign_in_code
from browser_env import node_env
from client.connection import Connection, NotRunning, read_token
from components.model import servers
from fake_server import FakeServer
import paths as where

HERE = Path(__file__).parent
START = """
import sys
sys.path.insert(0, sys.argv[1])
from components.model import discovery, servers
from urllib.parse import urlsplit
from paths import Paths
from server.main import run

catalog = servers.catalog()
for name in ("llama_cpp", "openai"):
    catalog[name] = {**catalog[name], "url": sys.argv[2]}
discovery.endpoints = lambda: (
    {"llama_cpp": (sys.argv[2], urlsplit(sys.argv[2]).port)} if sys.argv[3] == "local" else {}
)
run(Paths())
"""


@pytest.mark.parametrize("route", ["local", "remote", "api_key", "connected", "unlisted"])
def test_browser_first_model_from_a_cold_start(paths, tmp_path, monkeypatch, route):
    for key in servers.key_envs():
        monkeypatch.delenv(key, raising=False)
    where.models_file().unlink(missing_ok=True)
    where.config_file().unlink(missing_ok=True)
    if route == "unlisted":
        where.config_file().write_text("[model_picker]\nopenai = []\n", encoding="utf-8")
    if route in ("connected", "unlisted"):
        monkeypatch.setenv("OPENAI_API_KEY", "synthetic-welcome")
    models = ["available", "prism"]
    key = None if route in ("local", "remote") else "synthetic-welcome"
    with FakeServer(models=models, windows=dict.fromkeys(models, 65536), key=key,
                    model_metadata=lambda model, _: {"thinking": bool(key and model == "prism")}) as server:
        start = monotonic()
        with subprocess.Popen([sys.executable, "-c", START, str(HERE.parents[2]), server.url, route],
                              cwd=tmp_path) as worker:
            try:
                connection = Connection(paths)
                while True:
                    try:
                        connection.hello()
                        break
                    except NotRunning:
                        assert worker.poll() is None and monotonic() - start < 10
                        sleep(0.05)
                if route != "local":
                    assert connection.servers()["default"] is None
                door = Door(paths, 0, ensure=lambda: None)
                thread = threading.Thread(target=door.serve, daemon=True)
                thread.start()
                try:
                    code = sign_in_code(read_token(paths.app_token))
                    entry = tmp_path / "visit.json"
                    entry.write_text(json.dumps({
                        "url": f"http://zero.localhost:{door.port}/?sign_in={code}",
                        "route": route, "target": server.url, "shots": os.environ.get("ZERO_WELCOME_SHOTS"),
                    }), encoding="utf-8")
                    result = subprocess.run(["node", str(HERE / "browser_welcome.mjs"), str(entry)],
                                            cwd=tmp_path, env=node_env(), capture_output=True,
                                            text=True, timeout=35)
                    assert result.returncode == 0, result.stdout + result.stderr
                    elapsed = monotonic() - start
                    print(f"{route} cold setup through reload {elapsed:.2f}s")
                    assert elapsed < 15
                    status = connection.servers()
                    expected = {"local": "llama_cpp/available", "remote": "rig/available"}.get(
                        route, "openai/prism",
                    )
                    assert status["readiness"] == "ready" and status["default"] == expected
                    calls = [body["model"] for path, _, body in server.seen if not path.endswith("/models")]
                    if route == "local":
                        assert calls == []
                        assert not where.config_file().exists() and not where.models_file().exists()
                    else:
                        assert calls == [expected.split("/")[1]]
                finally:
                    door.stop()
                    thread.join(10)
            finally:
                worker.terminate()
                worker.wait(timeout=10)
