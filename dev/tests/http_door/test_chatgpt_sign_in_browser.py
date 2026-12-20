"""The browser manages a real loopback sign-in with an offline OAuth provider."""

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlencode

import httpx2
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from apps.http_door.door import Door
from apps.http_door.guard import sign_in_code
from client.connection import Connection, NotRunning, read_token
from components.model import auth_providers, connect, servers
from components.model.auth_providers import OPENAI_SIWC, ModelAuthAdapter
from custody import AuthProvider
from dev.tests.http_door.browser_env import node_env
from dev.tests.model.test_siwc import CLIENT_ID, GRANT_SCOPES, PROVIDER, REVOKE, identity, provider_keys
from paths import Paths
from server.main import build_runtime
from server.server import Server
from settings import Config

HERE = Path(__file__).resolve().parent


def serve_zero():
    paths = Paths()
    runtime = build_runtime(paths, config=Config())
    logins = runtime.services["models"].login_manager(OPENAI_SIWC)
    signing_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def chatgpt_response(request):
        url = str(request.url)
        if url == PROVIDER.discovery_url:
            return httpx2.Response(200, json={"issuer": PROVIDER.issuer, "revocation_endpoint": REVOKE})
        if url == REVOKE:
            return httpx2.Response(503)
        if url == PROVIDER.default_endpoints["jwks_uri"]:
            return httpx2.Response(200, json=provider_keys(signing_key, "current"))
        if request.url.host == "chatgpt.com" and request.url.path.endswith("/models"):
            return httpx2.Response(200, json={"models": [
                {"slug": "prism-pro", "visibility": "list", "context_window": 65536},
            ]})
        if url == PROVIDER.resource + "/models":
            return httpx2.Response(200, json={"data": [{"id": "prism-pro"}]})
        assert url == PROVIDER.default_endpoints["token_endpoint"]
        fields = parse_qs(request.content.decode())
        attempt = logins.find(logins.pending_login()["login_id"])
        assert fields["redirect_uri"] == [attempt.redirect_uri]
        assert fields["client_id"] == [CLIENT_ID]
        assert fields["code"] == ["fixture-code"]
        return httpx2.Response(200, json={
            "id_token": identity(signing_key, nonce=attempt.nonce),
            "access_token": "fixture-bearer", "scope": GRANT_SCOPES, "expires_in": 3600,
        })

    logins.kernel.transport = httpx2.MockTransport(chatgpt_response)
    issuer = "https://device.example.test"
    device = AuthProvider(
        "fixture_device", "Fixture Device", "device_code", issuer, "https://device-models.example.test/v1",
        issuer + "/discovery", ("invoke",), client_id="public-fixture", identity_mode="userinfo",
    )
    adapter = ModelAuthAdapter(device, "fixture_device_server")
    auth_providers.PROVIDERS[adapter.auth_id] = adapter
    connect.save_server(adapter.server_name, {"url": device.resource, "auth": adapter.auth_id,
                                              "reply_api": "responses", "billing": "subscription"})

    def device_response(request):
        if request.url.path == "/discovery":
            return httpx2.Response(200, json={"issuer": issuer, "device_authorization_endpoint": issuer + "/device",
                                             "token_endpoint": issuer + "/token"})
        if request.url.path == "/device":
            assert parse_qs(request.content.decode())["client_id"] == ["public-fixture"]
            return httpx2.Response(200, json={"device_code": "private-fixture-code", "user_code": "PUBLIC-20",
                                             "verification_uri": issuer + "/verify", "expires_in": 180})
        assert request.url.path == "/token"
        return httpx2.Response(400, json={"error": "authorization_pending"})

    runtime.services["models"].login_manager(adapter).kernel.transport = httpx2.MockTransport(device_response)
    Server(runtime, paths).serve()


@pytest.fixture
def zero_server(paths, tmp_path, monkeypatch):
    """Run ZERO in its own process so the browser connects as a user client."""
    for name in servers.key_envs():
        monkeypatch.delenv(name, raising=False)
    command = [sys.executable, "-B", str(Path(__file__).resolve())]
    env = {**os.environ, "PYTHONPATH": str(HERE.parents[2]), "ZERO_HOME": str(paths.home)}
    server_log = tmp_path / "chatgpt-server.log"
    with server_log.open("wb") as log, subprocess.Popen(
        command, cwd=tmp_path, env=env, stdin=subprocess.DEVNULL,
        stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
    ) as server:
        try:
            connection = Connection(paths)
            deadline = time.monotonic() + 15
            while True:
                try:
                    hello = connection.hello()
                    break
                except NotRunning:
                    assert (
                        server.poll() is None and time.monotonic() < deadline
                    ), server_log.read_text()
                    time.sleep(0.05)
            assert hello["pid"] == server.pid
            yield
        finally:
            server.terminate()
            try:
                server.wait(timeout=15)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait()


def test_browser_resumes_replaces_and_completes_chatgpt_sign_in(zero_server, paths, tmp_path):
    door = Door(paths, 0, ensure=lambda: None)
    worker = threading.Thread(target=door.serve, daemon=True)
    worker.start()
    try:
        entry = tmp_path / "chatgpt-sign-in.json"
        query = urlencode({"sign_in": sign_in_code(read_token(paths.app_token)),
                           "view": "new", "workspace": str(tmp_path)})
        entry.write_text(json.dumps({
            "url": f"http://zero.localhost:{door.port}/?{query}", "clientId": CLIENT_ID,
        }))
        entry.chmod(0o600)
        script = HERE / "browser_chatgpt_sign_in.mjs"
        result = subprocess.run(
            ["node", str(script), str(entry)], cwd=tmp_path, env=node_env(),
            capture_output=True, text=True, timeout=60,
        )
        assert result.returncode == 0, result.stdout + result.stderr
    finally:
        door.stop()
        worker.join(10)


if __name__ == "__main__":
    serve_zero()
