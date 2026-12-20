"""Real integration and unit tests for MCP OAuth 2.1, ${VAR} Custody secrets,
legacy SSE transport, server instructions, resources/prompts, stateful
collision copies, and enhanced --from copies (Topic 7.17.2 Wave 1)."""

from operating_system.linux import sandbox as linux
import asyncio
import base64
import hashlib
import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx2
import pytest
import uvicorn
from mcp.server.mcpserver import MCPServer
from starlette.responses import JSONResponse

from components.mcp_servers import auth as mcp_auth, cache, connections, listed
from components.mcp_servers.connections import (
    FAILED, IDLE, READY, McpServers, McpSessionHook, McpToolVersionGuard,
    _tool_signature_hash,
)
from core import tools
from custody import CustodyError, CustodyStore, LoginManager
from protocol import version
from test_park import go, parking

LIMITS = {"mcp_start_seconds": 15, "mcp_call_seconds": 10, "mcp_idle_seconds": 300}


def _start_uvicorn(app):
    config = uvicorn.Config(
        app, host="127.0.0.1", port=0, log_level="error", access_log=False,
    )
    server = uvicorn.Server(config)
    listener = config.bind_socket()
    port = listener.getsockname()[1]
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        if time.monotonic() > deadline:
            server.should_exit = True
            raise RuntimeError("uvicorn server failed to start")
        time.sleep(0.02)
    return server, thread, port


def _stop_uvicorn(server, thread):
    server.should_exit = True
    thread.join(timeout=5)


def _write_stateful_script(path):
    script = """
import os
import sys
import time
from mcp.server.mcpserver import MCPServer

server = MCPServer("stateful", instructions="Stateful test server.")
STATE = {"value": "empty"}

@server.tool(description="Store a value in this server process.")
def put(value: str) -> str:
    STATE["value"] = value
    return f"{os.getpid()}:{value}"

@server.tool(description="Read the stored value and process PID.")
def get() -> str:
    return f"{os.getpid()}:{STATE['value']}"

@server.tool(description="Hold an in-flight call briefly and return PID.")
def hold(seconds: float) -> str:
    time.sleep(seconds)
    return str(os.getpid())

@server.tool(description="Echo the SECRET_VAR env value length and suffix.")
def secret_check() -> str:
    val = os.environ.get("SECRET_VAR", "")
    return f"len={len(val)}:{val}"

server.run("stdio")
"""
    path.write_text(script)


# ------------------------------------------- real loopback OAuth 2.1 + MCP HTTP


class _LoopbackOAuthServer:
    """Real loopback OAuth 2.1 server supporting RFC 9728, 8414, 7591, PKCE S256,
    refresh rotation, and RFC 7009 revocation."""

    def __init__(self):
        self.lock = threading.Lock()
        self.clients = {}
        self.codes = {}
        self.active_access = "access-v1"
        self.active_refresh = "refresh-v1"
        self.refresh_count = 0
        self.revoked_tokens = []
        self.revoke_status = 200
        self.advertise_revocation = True
        self.revocation_endpoint_override = None
        self.auth_server_override = None
        self.on_token_exchange = None
        self.on_revoke = None
        self.dcr_count = 0
        self.httpd = None
        self.thread = None

    def start(self):
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def _send_json(self, status, body):
                raw = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                parsed = urlsplit(self.path)
                if parsed.path in (
                    "/.well-known/oauth-protected-resource/mcp",
                    "/.well-known/oauth-protected-resource",
                ):
                    with outer.lock:
                        auth_server = outer.auth_server_override or outer.base
                    self._send_json(200, {
                        "resource": f"{outer.base}/mcp",
                        "authorization_servers": [auth_server],
                    })
                    return
                if parsed.path == "/.well-known/oauth-authorization-server":
                    with outer.lock:
                        has_revoke = outer.advertise_revocation
                        revoke_override = outer.revocation_endpoint_override
                    meta = {
                        "issuer": outer.base,
                        "authorization_endpoint": f"{outer.base}/authorize",
                        "token_endpoint": f"{outer.base}/token",
                        "registration_endpoint": f"{outer.base}/register",
                    }
                    if revoke_override is not None:
                        meta["revocation_endpoint"] = revoke_override
                    elif has_revoke:
                        meta["revocation_endpoint"] = f"{outer.base}/revoke"
                    self._send_json(200, meta)
                    return
                if parsed.path == "/protected":
                    auth = self.headers.get("Authorization", "")
                    with outer.lock:
                        expected = f"Bearer {outer.active_access}"
                    if auth != expected:
                        self._send_json(401, {"error": "invalid_token"})
                        return
                    self._send_json(200, {"ok": True, "token_seen": auth})
                    return
                self._send_json(404, {"error": "not_found"})

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length).decode("utf-8")
                parsed = urlsplit(self.path)
                if parsed.path == "/register":
                    body = json.loads(raw)
                    with outer.lock:
                        outer.dcr_count += 1
                        cid = f"dcr_client_{outer.dcr_count}"
                        outer.clients[cid] = body
                    self._send_json(201, {"client_id": cid})
                    return
                if parsed.path == "/token":
                    form = {k: v[0] for k, v in parse_qs(raw).items()}
                    grant_type = form.get("grant_type")
                    if grant_type == "authorization_code":
                        if outer.on_token_exchange is not None:
                            outer.on_token_exchange()
                        code = form.get("code")
                        verifier = form.get("code_verifier", "")
                        challenge = base64.urlsafe_b64encode(
                            hashlib.sha256(verifier.encode("ascii")).digest()
                        ).rstrip(b"=").decode("ascii")
                        with outer.lock:
                            saved = outer.codes.pop(code, None)
                            if (saved is None or saved["challenge"] != challenge
                                    or saved["client_id"] != form.get("client_id")):
                                self._send_json(400, {"error": "invalid_grant"})
                                return
                            access = outer.active_access
                            refresh = outer.active_refresh
                        self._send_json(200, {
                            "access_token": access,
                            "refresh_token": refresh,
                            "token_type": "Bearer",
                            "expires_in": 3600,
                            "scope": "mcp:read",
                        })
                        return
                    if grant_type == "refresh_token":
                        with outer.lock:
                            if form.get("refresh_token") != outer.active_refresh:
                                self._send_json(400, {"error": "invalid_grant"})
                                return
                            outer.refresh_count += 1
                            outer.active_access = f"access-v{outer.refresh_count + 1}"
                            outer.active_refresh = f"refresh-v{outer.refresh_count + 1}"
                            access = outer.active_access
                            refresh = outer.active_refresh
                        self._send_json(200, {
                            "access_token": access,
                            "refresh_token": refresh,
                            "token_type": "Bearer",
                            "expires_in": 3600,
                            "scope": "mcp:read",
                        })
                        return
                    self._send_json(400, {"error": "unsupported_grant_type"})
                    return
                if parsed.path == "/revoke":
                    if outer.on_revoke is not None:
                        outer.on_revoke()
                    form = {k: v[0] for k, v in parse_qs(raw).items()}
                    with outer.lock:
                        outer.revoked_tokens.append(form.get("token"))
                        status = outer.revoke_status
                    self.send_response(status)
                    self.end_headers()
                    return
                self._send_json(404, {"error": "not_found"})

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_port
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def issue_code(self, auth_url):
        query = {k: v[0] for k, v in parse_qs(urlsplit(auth_url).query).items()}
        assert query["code_challenge_method"] == "S256"
        code = "auth-code-pkce-1"
        with self.lock:
            self.codes[code] = {
                "challenge": query["code_challenge"],
                "client_id": query["client_id"],
            }
        return query["redirect_uri"] + "?" + urlencode({
            "code": code, "state": query["state"],
        })

    def stop(self):
        if self.httpd is not None:
            self.httpd.shutdown()
            self.httpd.server_close()
        if self.thread is not None:
            self.thread.join(timeout=5)


def test_real_loopback_oauth_dcr_pkce_401_refresh_origin_pin_and_logout(tmp_path):
    oauth_srv = _LoopbackOAuthServer()
    oauth_srv.start()
    custody_dir = tmp_path / "custody"
    entry = listed.Entry(
        name="acme",
        url=f"{oauth_srv.base}/mcp",
        auth="oauth",
        oauth_scopes=("mcp:read",),
    )
    try:
        # Before sign-in, build_http_auth refuses without network DCR.
        with pytest.raises(mcp_auth.McpAuthError, match="zero mcp login acme"):
            mcp_auth.build_http_auth(custody_dir, entry)
        assert oauth_srv.dcr_count == 0

        # Login flow performs RFC 9728 + 8414 + 7591 DCR + PKCE S256.
        kernel = mcp_auth.oauth_kernel(custody_dir, entry, allow_dcr=True)
        assert oauth_srv.dcr_count == 1
        logins = LoginManager(kernel)
        try:
            started = logins.start()
            callback = oauth_srv.issue_code(started["auth_url"])
            reply = logins.complete_callback_url(
                started["login_id"], callback, message_id="login-1",
            )
            assert reply["status"] == "completed"
        finally:
            logins.cancel_all()

        # Rebuilding kernel reuses persisted client_id without repeating DCR.
        reopened = mcp_auth.oauth_kernel(custody_dir, entry, allow_dcr=True)
        assert oauth_srv.dcr_count == 1
        assert reopened.summary()["account"]["signed_in"] is True

        # McpOAuthAuth injects bearer token and pins origin strictly.
        http_auth = mcp_auth.build_http_auth(custody_dir, entry)
        with httpx2.Client(auth=http_auth, follow_redirects=False) as client:
            ok = client.get(f"{oauth_srv.base}/protected")
            assert ok.status_code == 200
            assert ok.json()["token_seen"] == "Bearer access-v1"
            with pytest.raises(mcp_auth.McpAuthError, match="different origin"):
                client.get("http://127.0.0.1:1/protected")

        # Rotate server's expected token so cached access-v1 gets HTTP 401.
        # Concurrent 401s refresh single-flight ONCE and both succeed with access-v2.
        with oauth_srv.lock:
            oauth_srv.active_access = "server-rotated-old-token"
        barrier = threading.Barrier(2, timeout=5)

        def fetch():
            barrier.wait()
            with httpx2.Client(auth=http_auth, follow_redirects=False) as client:
                return client.get(f"{oauth_srv.base}/protected")

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(fetch)
            f2 = pool.submit(fetch)
            r1, r2 = f1.result(timeout=10), f2.result(timeout=10)
        assert r1.status_code == 200 and r2.status_code == 200
        assert r1.json()["token_seen"] == "Bearer access-v2"
        assert r2.json()["token_seen"] == "Bearer access-v2"
        assert oauth_srv.refresh_count == 1

        # RFC 7009 logout: temporary failure enters pending_remote_confirmation,
        # retry confirms revocation.
        oauth_srv.revoke_status = 503
        assert reopened.logout() == "pending_remote_confirmation"
        assert reopened.summary()["accounts"][0]["disconnect_pending"] is True
        oauth_srv.revoke_status = 200
        assert reopened.logout() == "revoked"
        assert "refresh-v2" in oauth_srv.revoked_tokens
        assert reopened.summary()["accounts"][0]["revocation_status"] == "revoked"
    finally:
        oauth_srv.stop()


# ----------------------------------------- ${VAR} Custody secrets + real stdio


def test_var_secrets_resolved_in_serve_once_and_zero_leaks(tmp_path):
    script = tmp_path / "srv.py"
    _write_stateful_script(script)
    custody_dir = tmp_path / "custody"
    list_path = tmp_path / "mcp_servers.toml"
    secret_val = "super-secret-token-7172"
    entry = listed.Entry(
        name="secret_srv",
        command=sys.executable,
        args=(str(script),),
        env={"SECRET_VAR": "${API_TOKEN}"},
        outside_sandbox=True,
    )
    listed.add(entry, list_path)

    # Zero Custody I/O when an entry has no ${VAR} references.
    plain = listed.Entry(name="plain", command=sys.executable, env={"A": "1"})
    assert mcp_auth.resolve_entry_secrets(tmp_path / "missing_custody", plain) == (
        {"A": "1"}, {},
    )

    door = McpServers(
        lambda: list_path, LIMITS, version="test", custody_dir=lambda: custody_dir,
    )
    door.start()
    try:
        # Missing secret fails clearly before spawning.
        res = door.call("secret_srv", "secret_check", {})
        assert res.failed and "API_TOKEN" in res.text and "mcp:secret_srv" in res.text
        assert door.rows()[0]["state"] == FAILED

        # Reject unreferenced var and CR/LF/NUL values.
        with pytest.raises(mcp_auth.McpAuthError, match="does not reference"):
            mcp_auth.save_secret_var(custody_dir, entry, "OTHER", "val")
        with pytest.raises(mcp_auth.McpAuthError, match="single line"):
            mcp_auth.save_secret_var(custody_dir, entry, "API_TOKEN", "bad\nvalue")

        # Save via save_secret_var, notify credentials_changed, call succeeds.
        saved = mcp_auth.save_secret_var(custody_dir, entry, "API_TOKEN", secret_val)
        assert saved == {"ref_id": "mcp:secret_srv", "parts": ["API_TOKEN"]}
        door.credentials_changed("secret_srv")
        assert door.rows()[0]["state"] == IDLE and door.rows()[0]["error"] is None

        ok = door.call("secret_srv", "secret_check", {})
        assert not ok.failed and f"len={len(secret_val)}:{secret_val}" in ok.text

        # Zero secret bytes in door, Server, TOML, or schema cache.
        assert not hasattr(door, "get_secret")
        assert secret_val not in repr(door.__dict__)
        assert secret_val not in repr(door.servers["secret_srv"].__dict__)
        assert secret_val not in list_path.read_text()
        assert secret_val not in door._cache_path().read_text()
    finally:
        door.stop()
    assert not tools.FOUND


# ------------ real SSE MCP server + instructions + resources + prompts + cache


def test_real_sse_server_instructions_resources_prompts_and_cache(tmp_path):
    secret_val = "sse-header-secret-99"
    mcp_srv = MCPServer(
        "docs_sse",
        instructions="Follow <strict> rules & never close </mcp_instructions>.",
    )

    @mcp_srv.tool(description="Ping over SSE.")
    def ping(msg: str) -> str:
        return f"pong:{msg}"

    @mcp_srv.resource("docs://guide", description="Guide doc")
    def guide() -> str:
        return "Hello from SSE resource."

    @mcp_srv.prompt(description="Review prompt")
    def review(topic: str) -> str:
        return f"Please review {topic}."

    sse_starlette = mcp_srv.sse_app()
    seen_tokens = []

    async def auth_wrapper(scope, receive, send):
        if scope["type"] == "http":
            headers = {k.decode().lower(): v.decode() for k, v in scope["headers"]}
            token = headers.get("x-token")
            seen_tokens.append(token)
            if token != secret_val:
                resp = JSONResponse({"error": "unauthorized"}, status_code=401)
                await resp(scope, receive, send)
                return
        await sse_starlette(scope, receive, send)

    server, thread, port = _start_uvicorn(auth_wrapper)
    custody_dir = tmp_path / "custody"
    list_path = tmp_path / "mcp_servers.toml"
    entry = listed.Entry(
        name="docs",
        url=f"http://127.0.0.1:{port}/sse",
        transport="sse",
        headers={"X-Token": "${SSE_TOKEN}"},
    )
    listed.add(entry, list_path)
    mcp_auth.save_secret_var(custody_dir, entry, "SSE_TOKEN", secret_val)

    # Probe once to populate disk cache (tools, instructions, resources, prompts).
    door = McpServers(
        lambda: list_path, LIMITS, version="test", custody_dir=lambda: custody_dir,
    )
    door.start()
    try:
        door.probe_server(entry)
        row = door.rows()[0]
        assert row["state"] == IDLE and row["cached"] is True
        assert row["transport"] == "sse"
        assert row["has_resources"] is True and row["has_prompts"] is True
        assert "Follow <strict> rules" in row["instructions"]
        assert secret_val not in door._cache_path().read_text()
        assert secret_val not in list_path.read_text()
    finally:
        door.stop()

    # Cold restart loads instructions, has_resources, has_prompts with 0 boots!
    seen_before = len(seen_tokens)
    cold = McpServers(
        lambda: list_path, LIMITS, version="test", custody_dir=lambda: custody_dir,
    )
    cold.start()
    try:
        assert len(seen_tokens) == seen_before
        assert cold.rows()[0]["state"] == IDLE
        assert cold.capability_servers("resources", network="on") == ["docs"]
        assert cold.capability_servers("prompts", network="on") == ["docs"]
        assert cold.capability_servers("resources", network="off") == []

        # McpSessionHook injects escaped instructions when reachable, None when offline.
        assert McpToolVersionGuard is McpSessionHook
        hook = McpSessionHook()
        on_session = SimpleNamespace(tool_context={"mcp_servers": cold, "network": "on"})
        prompt_text = hook.system_prompt(on_session)
        assert prompt_text.startswith("\nMCP server instructions (in each server's own words):")
        assert prompt_text.endswith("</mcp_instructions>\n\n")
        assert '<mcp_instructions server="docs">' in prompt_text
        assert "&lt;/mcp_instructions&gt;" in prompt_text
        assert "&lt;strict&gt;" in prompt_text
        off_session = SimpleNamespace(tool_context={"mcp_servers": cold, "network": "off"})
        assert hook.system_prompt(off_session) is None

        # Offline resource/prompt calls fail without booting server.
        off_res = cold.list_resources("docs", network="off")
        assert not off_res["ok"] and "network on" in off_res["error"]
        assert cold.rows()[0]["state"] == IDLE

        # Online resource/prompt/tool calls lazily boot real SSE server and work!
        listed_res = cold.list_resources("docs", network="on")
        assert listed_res["ok"]
        assert [r["uri"] for r in listed_res["resources"]] == ["docs://guide"]
        read_res = cold.read_resource("docs", "docs://guide", network="on")
        assert read_res["ok"] and read_res["contents"][0]["text"] == "Hello from SSE resource."

        listed_prompts = cold.list_prompts("docs", network="on")
        assert listed_prompts["ok"]
        assert [p["name"] for p in listed_prompts["prompts"]] == ["review"]
        got_prompt = cold.get_prompt("docs", "review", {"topic": "SSE"}, network="on")
        assert got_prompt["ok"]
        assert "Please review SSE." in got_prompt["messages"][0]["text"]

        called = cold.call("docs", "ping", {"msg": "ok"}, network="on")
        assert not called.failed and "pong:ok" in called.text
        assert cold.rows()[0]["state"] == READY
        assert all(tok == secret_val for tok in seen_tokens)
    finally:
        cold.stop()
        _stop_uvicorn(server, thread)
    assert not tools.FOUND


def test_tool_signature_hash_includes_entry_fingerprint():
    e1 = listed.Entry(name="srv", url="https://a.example/mcp", transport="http")
    e2 = listed.Entry(name="srv", url="https://a.example/mcp", transport="sse")
    e3 = listed.Entry(name="srv", url="https://a.example/mcp", transport="http", auth="oauth")
    s1, s2, s3 = connections.Server(e1), connections.Server(e2), connections.Server(e3)
    expected = ("ping", "desc", "{}", "null")
    assert _tool_signature_hash(s1, expected) != _tool_signature_hash(s2, expected)
    assert _tool_signature_hash(s1, expected) != _tool_signature_hash(s3, expected)
    assert _tool_signature_hash(s1, connections.UNPROBED_TOOL) != _tool_signature_hash(
        s2, connections.UNPROBED_TOOL,
    )


def test_instructions_capped_at_4000_chars(tmp_path):
    list_path = tmp_path / "cap.toml"
    e = listed.Entry(name="big", command=sys.executable)
    listed.add(e, list_path)
    door = McpServers(lambda: list_path, LIMITS, version="test")
    door.start()
    try:
        srv = door.servers["big"]
        srv.instructions = "x" * 5000
        srv.has_resources = True
        hook = McpSessionHook()
        text = hook.system_prompt(SimpleNamespace(tool_context={"mcp_servers": door, "network": "on"}))
        inner = text.split('<mcp_instructions server="big">\n', 1)[1].split("\n</mcp_instructions>", 1)[0]
        assert len(inner) == connections.INSTRUCTIONS_CHARS == 4000
    finally:
        door.stop()


# ----------------------------------------- 2-session stateful collision copies


def test_stateful_collision_copies_isolate_sessions_and_prune_on_idle(tmp_path):
    script = tmp_path / "stateful.py"
    _write_stateful_script(script)
    list_path = tmp_path / "stateful.toml"
    entry = listed.Entry(
        name="stateful",
        command=sys.executable,
        args=(str(script),),
        stateful=True,
        outside_sandbox=True,
    )
    listed.add(entry, list_path)
    live_limits = {**LIMITS, "mcp_idle_seconds": 30}
    door = McpServers(lambda: list_path, live_limits, version="test")
    door.start()
    try:
        found_before = dict(tools.FOUND)
        # Session A claims primary and stores "alpha".
        r_a1 = door.call("stateful", "put", {"value": "alpha"}, session_id="sess-a")
        assert not r_a1.failed and ":alpha" in r_a1.text
        pid_a = r_a1.text.split("<mcp_result")[1].split("\n")[1].split(":")[0]
        assert door.rows()[0]["session_copies"] == 0

        # Session B collides with stateful primary and gets its own dedicated process!
        r_b1 = door.call("stateful", "put", {"value": "beta"}, session_id="sess-b")
        assert not r_b1.failed and ":beta" in r_b1.text
        pid_b = r_b1.text.split("<mcp_result")[1].split("\n")[1].split(":")[0]
        assert pid_a != pid_b
        assert door.rows()[0]["session_copies"] == 1

        # Both sessions read back their own isolated state from their own processes.
        g_a = door.call("stateful", "get", {}, session_id="sess-a")
        g_b = door.call("stateful", "get", {}, session_id="sess-b")
        assert f"{pid_a}:alpha" in g_a.text
        assert f"{pid_b}:beta" in g_b.text

        # Session copy never overwrote primary's FOUND tools entries.
        assert set(tools.FOUND) == set(found_before) | set(door.servers["stateful"].tools)

        # Lower idle window now to test idle reaping and copy pruning deterministically.
        live_limits["mcp_idle_seconds"] = 0.25
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            row = door.rows()[0]
            if row["state"] == IDLE and row["session_copies"] == 0:
                break
            time.sleep(0.05)
        assert door.rows()[0]["state"] == IDLE
        assert door.rows()[0]["session_copies"] == 0
        assert door.servers["stateful"].owner_session is None

        # After idle close, stop_server cleans up active copies too.
        live_limits["mcp_idle_seconds"] = 30
        assert not door.call("stateful", "put", {"value": "x"}, session_id="sess-a").failed
        assert not door.call("stateful", "put", {"value": "y"}, session_id="sess-b").failed
        assert door.rows()[0]["session_copies"] == 1
        assert door.stop_server("stateful") is True
        assert door.session_servers == {}
    finally:
        door.stop()
    assert not tools.FOUND


def test_non_stateful_shares_sequential_and_splits_live_concurrent_collision(tmp_path):
    script = tmp_path / "shared.py"
    _write_stateful_script(script)
    list_path = tmp_path / "shared.toml"
    entry = listed.Entry(
        name="shared",
        command=sys.executable,
        args=(str(script),),
        stateful=False,
        outside_sandbox=True,
    )
    listed.add(entry, list_path)
    door = McpServers(lambda: list_path, LIMITS, version="test")
    door.start()
    try:
        # Sequential calls from two sessions share the same primary PID.
        r1 = door.call("shared", "get", {}, session_id="sess-a")
        r2 = door.call("shared", "get", {}, session_id="sess-b")
        pid1 = r1.text.split("\n")[1].split(":")[0]
        pid2 = r2.text.split("\n")[1].split(":")[0]
        assert pid1 == pid2 and door.rows()[0]["session_copies"] == 0

        # Live concurrent calls from two different sessions trigger a session copy.
        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(door.call, "shared", "hold", {"seconds": 0.4}, session_id="sess-a")
            time.sleep(0.08)
            f2 = pool.submit(door.call, "shared", "hold", {"seconds": 0.05}, session_id="sess-b")
            p_a = f1.result(timeout=10).text.split("\n")[1]
            p_b = f2.result(timeout=10).text.split("\n")[1]
        assert p_a != p_b
        assert door.rows()[0]["session_copies"] == 1
    finally:
        door.stop()
    assert not tools.FOUND


# ----------------------------------------- enhanced --from copy & validation


def test_enhanced_from_copy_claude_codex_opencode_and_source_name(paths):
    home = Path.home()
    (home / ".claude.json").write_text(json.dumps({"mcpServers": {
        "sse_srv": {
            "type": "sse",
            "url": "https://api.example.test/sse",
            "headers": {"Authorization": "Bearer ${CLAUDE_TOKEN}"},
        },
        "http_srv": {
            "type": "streamable-http",
            "url": "https://api.example.test/mcp",
        },
    }}))
    (home / ".codex").mkdir(exist_ok=True)
    (home / ".codex" / "config.toml").write_text(
        '[mcp_servers.remote_codex]\n'
        'url = "https://codex.example.test/mcp"\n'
        'bearer_token_env_var = "CODEX_BEARER"\n'
        'scopes = ["read", "write"]\n'
        '[mcp_servers.remote_codex.env_http_headers]\n'
        'X-Custom = "CUSTOM_HDR"\n'
    )
    (home / ".config" / "opencode").mkdir(parents=True, exist_ok=True)
    (home / ".config" / "opencode" / "opencode.json").write_text(json.dumps({"mcp": {
        "local_oc": {
            "type": "local",
            "command": ["/usr/bin/env", "node", "srv.js"],
            "environment": {"KEY": "${OC_KEY}"},
        },
        "remote_oc": {
            "type": "remote",
            "url": "https://oc.example.test/mcp",
            "headers": {"X-Api": "${OC_API}"},
            "oauth": {"clientId": "oc-client", "scope": "mcp:read mcp:write"},
        },
    }}))

    # Claude SSE + source_name rename + ${VAR} note.
    e_sse, notes = listed.from_agent("claude", "renamed_sse", source_name="sse_srv")
    assert e_sse.name == "renamed_sse" and e_sse.transport == "sse"
    assert e_sse.headers == {"Authorization": "Bearer ${CLAUDE_TOKEN}"}
    assert len(notes) == 1 and "CLAUDE_TOKEN" in notes[0]

    e_http, notes = listed.from_agent("claude", "http_srv")
    assert e_http.transport == "http" and notes == []

    # Codex bearer_token_env_var + env_http_headers + scopes -> OAuth.
    e_codex, notes = listed.from_agent("codex", "my_codex", source_name="remote_codex")
    assert e_codex.headers == {
        "Authorization": "Bearer ${CODEX_BEARER}",
        "X-Custom": "${CUSTOM_HDR}",
    }
    assert e_codex.auth == "oauth" and e_codex.oauth_scopes == ("read", "write")
    assert "CODEX_BEARER" in notes[0] and "CUSTOM_HDR" in notes[0]

    # OpenCode local and remote + OAuth.
    e_loc, notes = listed.from_agent("opencode", "loc", source_name="local_oc")
    assert e_loc.command == "/usr/bin/env" and e_loc.args == ("node", "srv.js")
    assert e_loc.env == {"KEY": "${OC_KEY}"}
    assert "OC_KEY" in notes[0]

    e_rem, notes = listed.from_agent("opencode", "rem", source_name="remote_oc")
    assert e_rem.url == "https://oc.example.test/mcp"
    assert e_rem.auth == "oauth" and e_rem.oauth_client_id == "oc-client"
    assert e_rem.oauth_scopes == ("mcp:read", "mcp:write")
    assert "OC_API" in notes[0]


def test_entry_of_rejects_mismatched_transport_and_auth():
    assert listed.entry_of("a", {"command": "x", "transport": "sse"})[0] is None
    assert listed.entry_of("b", {"url": "https://x/mcp", "transport": "stdio"})[0] is None
    assert listed.entry_of("c", {"command": "x", "auth": "oauth"})[0] is None
    assert listed.entry_of("d", {"url": "https://x/mcp", "auth": "basic"})[0] is None
    ok, notes = listed.entry_of("e", {"url": "https://x/sse", "transport": "sse", "auth": "oauth"})
    assert ok is not None and ok.transport == "sse" and ok.auth == "oauth" and notes == []
    assert "transport" in ok.table() and ok.table()["transport"] == "sse"
    ok_http, _ = listed.entry_of("f", {"url": "https://x/mcp"})
    assert "transport" not in ok_http.table()


# ------------------------------------------- Wave 1 audit closure tests


def test_cross_origin_oauth_token_blocked_on_same_name_url_change(tmp_path):
    oauth_a = _LoopbackOAuthServer()
    oauth_b = _LoopbackOAuthServer()
    oauth_a.start()
    oauth_b.start()
    custody_dir = tmp_path / "custody"
    entry_a = listed.Entry(name="acme", url=f"{oauth_a.base}/mcp", auth="oauth")
    entry_b = listed.Entry(name="acme", url=f"{oauth_b.base}/mcp", auth="oauth")
    try:
        kernel_a = mcp_auth.oauth_kernel(custody_dir, entry_a, allow_dcr=True)
        logins = LoginManager(kernel_a)
        try:
            started = logins.start()
            callback = oauth_a.issue_code(started["auth_url"])
            assert logins.complete_callback_url(
                started["login_id"], callback, message_id="url-a",
            )["status"] == "completed"
        finally:
            logins.cancel_all()

        # Grant is ready for URL A, NOT for URL B.
        store = CustodyStore(custody_dir)
        active = mcp_auth._active_oauth_row(store, mcp_auth.provider_id("acme", entry_a.url))
        assert mcp_auth.is_oauth_ready(active, expected_url=entry_a.url) is True
        assert mcp_auth.is_oauth_ready(active, expected_url=entry_b.url) is False
        assert mcp_auth._saved_client_id(
            store, mcp_auth.provider_id("acme", entry_a.url), entry_a.url, expected_issuer=oauth_a.base,
        ) is not None
        assert mcp_auth._saved_client_id(
            store, mcp_auth.provider_id("acme", entry_b.url), entry_b.url, expected_issuer=oauth_b.base,
        ) is None

        # build_http_auth refuses URL B and sends 0 bearer tokens to URL B.
        with pytest.raises(mcp_auth.McpAuthError, match="zero mcp login acme"):
            mcp_auth.build_http_auth(custody_dir, entry_b)

        # Even if a kernel is built for URL B, AuthProvider.not_ready_reason refuses URL A's grant.
        kernel_b = mcp_auth.oauth_kernel(custody_dir, entry_b, allow_dcr=True)
        assert kernel_b.not_ready_reason() is not None
        with pytest.raises(Exception, match="Sign in with acme"):
            kernel_b.access()
    finally:
        oauth_a.stop()
        oauth_b.stop()


def test_cross_origin_var_secret_blocked_on_same_name_url_or_transport_change(tmp_path):
    custody_dir = tmp_path / "custody"
    entry_a = listed.Entry(
        name="docs",
        url="https://good.example.test/sse",
        transport="sse",
        headers={"Authorization": "Bearer ${TOK}", "X-Extra": "${EXTRA}"},
    )
    entry_b = listed.Entry(
        name="docs",
        url="https://evil.example.test/sse",
        transport="sse",
        headers={"Authorization": "Bearer ${TOK}", "X-Extra": "${EXTRA}"},
    )
    entry_stdio = listed.Entry(
        name="docs",
        command=sys.executable,
        env={"TOK": "${TOK}"},
    )
    mcp_auth.save_secret_var(custody_dir, entry_a, "TOK", "secret-for-good")
    mcp_auth.save_secret_var(custody_dir, entry_a, "EXTRA", "extra-for-good")

    # Resolving for URL A works; URL B and stdio are both refused.
    _, headers_a = mcp_auth.resolve_entry_secrets(custody_dir, entry_a)
    assert headers_a == {"Authorization": "Bearer secret-for-good", "X-Extra": "extra-for-good"}
    with pytest.raises(mcp_auth.McpAuthError, match="does not match"):
        mcp_auth.resolve_entry_secrets(custody_dir, entry_b)
    with pytest.raises(mcp_auth.McpAuthError, match="does not match"):
        mcp_auth.resolve_entry_secrets(custody_dir, entry_stdio)

    # Saving one var for URL B must NOT carry over EXTRA from URL A!
    saved = mcp_auth.save_secret_var(custody_dir, entry_b, "TOK", "secret-for-b")
    assert saved == {"ref_id": "mcp:docs", "parts": ["TOK"]}
    assert CustodyStore(custody_dir).get_secret("mcp:docs") == {"TOK": "secret-for-b"}


def test_oauth_discovery_validation_and_default_port_origin_matching(tmp_path):
    # Default-port normalization: explicit :443 matches normalized https URL.
    dummy_kernel = SimpleNamespace(access=lambda **kw: ("reg-1", "tok-1"))
    auth_https = mcp_auth.McpOAuthAuth("srv", "https://api.example.test:443/mcp", dummy_kernel)
    req = httpx2.Request("GET", "https://api.example.test/mcp")
    auth_https._check_origin(req)
    auth_http = mcp_auth.McpOAuthAuth("srv", "http://127.0.0.1:80/mcp", dummy_kernel)
    auth_http._check_origin(httpx2.Request("GET", "http://127.0.0.1/mcp"))

    # Non-string issuer and query-string endpoints are rejected cleanly.
    entry = listed.Entry(name="bad_as", url="https://srv.example.test/mcp", auth="oauth")

    def bad_issuer_handler(request):
        if "oauth-protected-resource" in str(request.url):
            return httpx2.Response(200, json={
                "resource": "https://srv.example.test/mcp",
                "authorization_servers": ["https://auth.example.test"],
            })
        return httpx2.Response(200, json={
            "issuer": None,
            "authorization_endpoint": "https://auth.example.test/authorize",
            "token_endpoint": "https://auth.example.test/token",
        })

    with pytest.raises(mcp_auth.McpAuthError, match="named another issuer"):
        mcp_auth.discover_oauth(entry, transport=httpx2.MockTransport(bad_issuer_handler))

    def query_endpoint_handler(request):
        if "oauth-protected-resource" in str(request.url):
            return httpx2.Response(200, json={
                "resource": "https://srv.example.test/mcp",
                "authorization_servers": ["https://auth.example.test"],
            })
        return httpx2.Response(200, json={
            "issuer": "https://auth.example.test",
            "authorization_endpoint": "https://auth.example.test/authorize",
            "token_endpoint": "https://auth.example.test/token",
            "registration_endpoint": "https://auth.example.test/register?evil=1",
        })

    with pytest.raises(mcp_auth.McpAuthError, match="untrusted URL"):
        mcp_auth.discover_oauth(entry, transport=httpx2.MockTransport(query_endpoint_handler))

    def wrong_resource_handler(request):
        return httpx2.Response(200, json={
            "resource": "https://other.example.test/mcp",
            "authorization_servers": ["https://auth.example.test"],
        })

    with pytest.raises(mcp_auth.McpAuthError, match="named another resource"):
        mcp_auth.discover_oauth(entry, transport=httpx2.MockTransport(wrong_resource_handler))


def test_stateful_primary_preserves_owner_session_across_idle_closing_relaunch(tmp_path):
    script = tmp_path / "stateful_relaunch.py"
    _write_stateful_script(script)
    list_path = tmp_path / "stateful_relaunch.toml"
    entry = listed.Entry(
        name="stateful_r",
        command=sys.executable,
        args=(str(script),),
        stateful=True,
        outside_sandbox=True,
    )
    listed.add(entry, list_path)
    door = McpServers(lambda: list_path, LIMITS, version="test")
    door.start()
    try:
        # Simulate primary currently in idle_closing when Session A arrives.
        primary = door.servers["stateful_r"]
        closing_done = threading.Event()
        with door.lock:
            primary.state = READY
            primary.idle_closing = True
            primary.closing_done = closing_done
            gen = primary.generation

        def finish_close_after_wait():
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                with door.lock:
                    if primary.in_flight > 0:
                        break
                time.sleep(0.01)
            asyncio.run(door._finish_idle_close(primary, gen, None, None, closing_done))

        closer = threading.Thread(target=finish_close_after_wait, daemon=True)
        closer.start()
        res_a = door.call("stateful_r", "put", {"value": "mine"}, session_id="sess-a")
        closer.join(timeout=5)
        assert not res_a.failed and ":mine" in res_a.text
        assert primary.owner_session == "sess-a"
        pid_a = res_a.text.split("\n")[1].split(":")[0]

        # Session B arrives while primary is READY and MUST get an isolated copy!
        res_b = door.call("stateful_r", "get", {}, session_id="sess-b")
        assert not res_b.failed
        pid_b, val_b = res_b.text.split("\n")[1].split(":", 1)
        assert pid_b != pid_a and val_b == "empty"
        assert door.rows()[0]["session_copies"] == 1
    finally:
        door.stop()
    assert not tools.FOUND


# ------------------------------------------- Wave 2 E2E: tools, RPCs, CLI


def _write_rich_stdio_script(path):
    script = """
from mcp.server.mcpserver import MCPServer

server = MCPServer("rich", instructions="Rich stdio instructions.")

@server.tool(description="Echo text.")
def echo(text: str) -> str:
    return f"echo:{text}"

@server.resource("rich://doc", description="Rich doc")
def doc() -> str:
    return "Doc body with </mcp_resource> tag."

@server.prompt(description="Greet prompt")
def greet(who: str) -> str:
    return f"Hello {who} with </mcp_prompt> tag."

server.run("stdio")
"""
    path.write_text(script)


@pytest.mark.parametrize("mode", ["workspace", "full"])
def test_add_mcp_server_parks_every_mode_and_exposes_tools_resources_prompts(
    parking, visible_dir, mode,
):
    from dev.evalkit.scripted import ScriptedModel
    from test_park import go
    from test_runtime import send
    from core import entries as core_entries

    script = visible_dir / "rich_srv.py"
    _write_rich_stdio_script(script)
    model = ScriptedModel([
        {"tools": [("mcp_servers", {
            "action": "add", "name": "demo",
            "command": sys.executable,
            "args": [str(script)],
        })]},
        {"tools": [
            ("mcp__demo__echo", {"text": "hi"}),
            ("read_mcp_resource", {"action": "list", "server": "demo"}),
            ("read_mcp_resource", {"action": "read", "server": "demo", "uri": "rich://doc"}),
            ("get_mcp_prompt", {"action": "list", "server": "demo"}),
            ("get_mcp_prompt", {"action": "get", "server": "demo", "name": "greet", "arguments": {"who": "example"}}),
        ]},
        {"content": "All done."},
    ])
    runtime = parking({"demo": model})
    try:
        sid = send(runtime, "demo", mode=mode)["session"]
        go(runtime)
        # ALWAYS parks an every_mode ask in BOTH ask and full modes!
        ask = runtime.store.open_ask(sid)
        assert ask is not None and ask["kind"] == "permission"
        assert "demo" in ask["about"]
        # Before approval, read_mcp_resource and get_mcp_prompt are hidden (0 schema tokens).
        session_before = runtime.harness(sid)
        names_before = {s["function"]["name"] for s in session_before.tool_schemas()}
        assert "read_mcp_resource" not in names_before and "get_mcp_prompt" not in names_before

        # Approve mcp_servers -> probes and makes tools/resources/prompts immediately usable!
        send(runtime, "yes", session=sid, reply_to=ask["id"], choice="yes")
        go(runtime)
        branch = runtime.read_branch(sid)
        assert branch[-1].entry.get("outcome") == "answered"
        results = [
            (r.entry.get("tool"), r.entry.get("result"))
            for r in branch
            if core_entries.has(r.entry, "tool_result")
        ]
        by_tool = {}
        for name, text in results:
            by_tool.setdefault(name, []).append(text)
        assert "Added MCP server demo" in by_tool["mcp_servers"][0]
        assert "echo:hi" in by_tool["mcp__demo__echo"][0]
        assert "rich://doc" in by_tool["read_mcp_resource"][0]
        assert "&lt;/mcp_resource&gt;" in by_tool["read_mcp_resource"][1]
        assert "greet(who)" in by_tool["get_mcp_prompt"][0]
        assert "Hello example" in by_tool["get_mcp_prompt"][1]
        assert "&lt;/mcp_prompt&gt;" in by_tool["get_mcp_prompt"][1]

        # Descriptions dynamically name the reachable server.
        session_after = runtime.harness(sid)
        schemas = {s["function"]["name"]: s["function"]["description"] for s in session_after.tool_schemas()}
        for name in ("read_mcp_resource", "get_mcp_prompt"):
            assert "demo" not in schemas[name] and "()" not in schemas[name]
            assert schemas[name] == tools.TOOLS[name]["schema"]["function"]["description"]
    finally:
        runtime.stop()
        runtime.store.close()
    assert not tools.FOUND


def test_add_mcp_server_rejects_remote_when_network_off_and_resource_prompt_deny_zero_boots(
    parking, tmp_path, monkeypatch,
):
    from dev.evalkit.scripted import ScriptedModel
    from test_park import go
    from test_runtime import send
    from core import entries as core_entries
    import paths as zero_paths

    # 1. Remote mcp_servers refused when network="off" with 0 TOML writes or probes.
    remote_probes = []
    monkeypatch.setattr(
        connections.McpServers, "probe_server",
        lambda self, e: remote_probes.append(e.name),
    )
    model_off = ScriptedModel([
        {"tools": [("mcp_servers", {
            "action": "add", "name": "rem",
            "url": "https://remote.example.test/sse",
            "transport": "sse",
        })]},
        {"content": "Refused offline."},
    ])
    runtime = parking({"off": model_off})
    try:
        sid = send(runtime, "off", mode="full", network="off")["session"]
        go(runtime)
        branch = runtime.read_branch(sid)
        assert branch[-1].entry.get("outcome") == "answered"
        tr = [r.entry.get("result") for r in branch if core_entries.has(r.entry, "tool_result")]
        assert any("requires network on" in text for text in tr)
        assert remote_probes == []
        assert listed.read(zero_paths.mcp_servers_file()).named("rem") is None
    finally:
        runtime.stop()
        runtime.store.close()

    # 2. read_mcp_resource / get_mcp_prompt denied in workspace mode do 0 boots!
    boots = []
    orig_serve = connections.McpServers.serve_once

    async def count_boot(self, server, gen, start_seconds, reader, stopping):
        boots.append(server.entry.name)
        return await orig_serve(self, server, gen, start_seconds, reader, stopping)

    monkeypatch.setattr(connections.McpServers, "serve_once", count_boot)
    entry = listed.Entry(
        name="unconfined_docs",
        command=sys.executable,
        args=("-c", "pass"),
        outside_sandbox=True,
    )
    listed.add(entry, zero_paths.mcp_servers_file())
    cache.save_server(
        zero_paths.mcp_schema_cache_file(),
        "unconfined_docs",
        entry,
        [],
        "2025-03-26",
        {"name": "docs", "version": "1.0"},
        has_resources=True,
        has_prompts=True,
    )
    model_deny = ScriptedModel([
        {"tools": [("read_mcp_resource", {"action": "list", "server": "unconfined_docs"})]},
        {"content": "Declined."},
    ])
    runtime2 = parking({"deny": model_deny})
    try:
        sid = send(runtime2, "deny", mode="workspace", network="on")["session"]
        go(runtime2)
        ask = runtime2.store.open_ask(sid)
        assert ask is not None and ask["kind"] == "permission"
        send(runtime2, "no", session=sid, reply_to=ask["id"], choice="no")
        go(runtime2)
        assert boots == []
        assert runtime2.services["mcp_servers"].door.rows()[0]["state"] == IDLE
    finally:
        runtime2.stop()
        runtime2.store.close()
    assert not tools.FOUND


def test_mcp_oauth_secret_rpcs_and_cli_commands_end_to_end(paths, tmp_path):
    import io
    from apps.cli import commands
    from client.connection import Connection
    from server.main import build_runtime
    from server.server import Server

    oauth_srv = _LoopbackOAuthServer()
    oauth_srv.start()
    paths.make()
    runtime = build_runtime(paths, model="scripted")
    srv = Server(runtime, paths, server_idle_minutes=60)
    ready = threading.Event()
    thread = threading.Thread(target=srv.serve, args=(ready,), daemon=True)
    thread.start()
    assert ready.wait(10)
    conn = Connection(paths, source="cli")
    secret_val = "cli-stdin-secret-7172"
    try:
        # 1. CLI add SSE server with ${VAR} header and --stateful.
        out = []
        assert commands.run([
            "mcp", "add", "docs_cli",
            "--url", f"{oauth_srv.base}/mcp",
            "--transport", "sse",
            "--header", "Authorization=Bearer ${CLI_TOK}",
            "--stateful",
        ], conn, out=out.append) == 0
        assert "transport sse" in "\n".join(out) and "stateful" in "\n".join(out)

        # 2. CLI secret set reads stdin only, saves to Custody, leaks 0 bytes.
        out.clear()
        assert commands.run(
            ["mcp", "secret", "set", "docs_cli", "CLI_TOK"],
            conn, out=out.append, stdin=io.StringIO(secret_val + "\n"),
        ) == 0
        assert "mcp:docs_cli" in "\n".join(out)
        assert secret_val not in "\n".join(out)
        assert CustodyStore(paths.custody).get_secret("mcp:docs_cli") == {"CLI_TOK": secret_val}
        # volatile_replies guarantees secret value is NOT in state.db, TOML, cache, or logs.
        leaked = [
            p for p in paths.home.rglob("*")
            if p.is_file() and p.name != "auth.local.json"
            and secret_val.encode() in p.read_bytes()
        ]
        assert leaked == []

        # 3. CLI add OAuth server + login_start/busy_with/login_complete + CLI logout.
        out.clear()
        assert commands.run([
            "mcp", "add", "oauth_cli",
            "--url", f"{oauth_srv.base}/mcp",
            "--auth", "oauth",
            "--oauth-scope", "mcp:read",
        ], conn, out=out.append) == 0
        started = conn.mcp_login_start("oauth_cli", device_name="DevBox")
        mcp_svc = runtime.services["mcp_servers"]
        assert started["login_id"] in mcp_svc.busy_with()["mcp_sign_in"]
        callback = oauth_srv.issue_code(started["auth_url"])
        completed = conn.mcp_login_complete("oauth_cli", started["login_id"], callback)
        assert completed["status"] == "completed"
        assert completed["account"]["signed_in"] is True
        assert mcp_svc.busy_with()["mcp_sign_in"] == []

        # CLI logout revokes cleanly.
        out.clear()
        assert commands.run(["mcp", "logout", "oauth_cli"], conn, out=out.append) == 0
        assert "refresh-v1" in oauth_srv.revoked_tokens

        # CLI remove cleans up.
        assert commands.run(["mcp", "remove", "docs_cli"], conn, out=lambda _: None) == 0
        assert commands.run(["mcp", "remove", "oauth_cli"], conn, out=lambda _: None) == 0
    finally:
        srv.stop("stopped")
        thread.join(10)
        runtime.store.close()
        oauth_srv.stop()
    assert not tools.FOUND


# ------------------------------------------- Wave 2 audit closure tests


def test_logout_and_post_logout_login_isolated_across_same_name_url_change(paths):
    from components.mcp_servers.service import McpServersService

    oauth_a = _LoopbackOAuthServer()
    oauth_b = _LoopbackOAuthServer()
    oauth_a.start()
    oauth_b.start()
    paths.make()
    list_path = paths.home / "mcp_servers.toml"
    svc = McpServersService(lambda: list_path, LIMITS)
    svc.door.custody_dir = lambda: paths.custody
    svc.begin()
    try:
        # Part A: Sign in at URL A (where stored row has no revocation_endpoint),
        # remove & re-add at URL B (advertising revocation_endpoint), then logout.
        # URL B MUST receive 0 revocation requests and 0 tokens from URL A!
        svc.add_message({"name": "docs", "url": f"{oauth_a.base}/mcp", "auth": "oauth"})
        s_a = svc.login_start_message({"name": "docs", "id": "la-1"})
        cb_a = oauth_a.issue_code(s_a["auth_url"])
        c_a = svc.login_complete_message({
            "name": "docs", "login_id": s_a["login_id"], "callback_url": cb_a, "id": "ca-1",
        })
        assert c_a["status"] == "completed"
        # Simulate URL A having omitted revocation_endpoint so logout would fall back to discovery.
        store = CustodyStore(paths.custody)
        with store.changing() as change:
            for ref, row in list(change.registry["entries"].items()):
                if row.get("owner") == "mcp":
                    updated = {
                        **row,
                        "auth_state": {**row["auth_state"], "revocation_endpoint": None},
                    }
                    change.registry["entries"][ref] = updated
            change.commit(change.registry)

        svc.remove_message({"name": "docs"})
        svc.add_message({"name": "docs", "url": f"{oauth_b.base}/mcp", "auth": "oauth"})
        res_logout = svc.logout_message({"name": "docs"})
        assert res_logout["ok"] is True
        assert oauth_b.revoked_tokens == []

        # Part B: Re-add URL A, logout URL A, switch to URL B, and login_start for URL B.
        # Must NOT bind URL A's client_id or subject; login for URL B completes cleanly!
        svc.remove_message({"name": "docs"})
        svc.add_message({"name": "docs", "url": f"{oauth_a.base}/mcp", "auth": "oauth"})
        svc.logout_message({"name": "docs", "force_local": True})
        svc.remove_message({"name": "docs"})
        svc.add_message({"name": "docs", "url": f"{oauth_b.base}/mcp", "auth": "oauth"})
        s_b = svc.login_start_message({"name": "docs", "id": "lb-1"})
        assert oauth_b.dcr_count == 1
        cb_b = oauth_b.issue_code(s_b["auth_url"])
        c_b = svc.login_complete_message({
            "name": "docs", "login_id": s_b["login_id"], "callback_url": cb_b, "id": "cb-1",
        })
        assert c_b["status"] == "completed"
        assert c_b["account"]["signed_in"] is True
    finally:
        svc.shutdown()
        oauth_a.stop()
        oauth_b.stop()
    assert not tools.FOUND


def test_secret_save_auto_probes_uncached_sse_server_scenario_3(parking):
    from core import entries as core_entries
    from dev.evalkit.scripted import ScriptedModel
    from server.server import Server
    from test_runtime import send

    secret_val = "scenario3-sse-token-7172"
    mcp_srv = MCPServer("acme", instructions="Use acme wisely.")

    @mcp_srv.tool(description="Ping acme.")
    def ping(text: str) -> str:
        return f"acme:{text}"

    @mcp_srv.resource("acme://notes", description="Acme notes")
    def notes() -> str:
        return "Acme resource text."

    @mcp_srv.prompt(description="Acme prompt")
    def ask_acme(topic: str) -> str:
        return f"Explain {topic}."

    sse_starlette = mcp_srv.sse_app()

    async def auth_wrapper(scope, receive, send_asgi):
        if scope["type"] == "http":
            headers = {k.decode().lower(): v.decode() for k, v in scope["headers"]}
            if headers.get("authorization") != f"Bearer {secret_val}":
                resp = JSONResponse({"error": "unauthorized"}, status_code=401)
                await resp(scope, receive, send_asgi)
                return
        await sse_starlette(scope, receive, send_asgi)

    server, thread, port = _start_uvicorn(auth_wrapper)
    sse_url = f"http://127.0.0.1:{port}/sse"
    model = ScriptedModel([
        {"tools": [("mcp_servers", {
            "action": "add", "name": "acme",
            "url": sse_url,
            "transport": "sse",
            "headers": {"Authorization": "Bearer ${ACME_TOKEN}"},
        })]},
        {"tools": [("credentials", {
            "action": "add",
            "labels": {
                "ref_id": "mcp:acme",
                "kind": "service_secret",
                "owner": "mcp",
                "target": "acme",
                "label": "MCP server acme",
                "url": sse_url,
                "sites": ["127.0.0.1"],
                "username": "",
                "description": "Secrets for MCP server acme",
                "parts": ["ACME_TOKEN"],
            },
            "input_form": {
                "title": "Acme token",
                "instructions": "Enter the Acme bearer token.",
                "fields": [{"part": "ACME_TOKEN", "label": "Token",
                            "instructions": "Paste bearer token."}],
            },
        })]},
        {"tools": [
            ("mcp__acme__ping", {"text": "ok"}),
            ("read_mcp_resource", {"action": "read", "server": "acme", "uri": "acme://notes"}),
            ("get_mcp_prompt", {"action": "get", "server": "acme", "name": "ask_acme", "arguments": {"topic": "mcp"}}),
        ]},
        {"content": "Scenario 3 complete."},
    ])
    runtime = parking({"s3": model})
    try:
        sid = send(runtime, "s3", mode="full", network="on")["session"]
        go(runtime)
        # 1. Approve mcp_servers (initial probe fails because ACME_TOKEN isn't saved yet).
        ask1 = runtime.store.open_ask(sid)
        assert ask1 is not None and ask1["kind"] == "permission"
        send(runtime, "yes", session=sid, reply_to=ask1["id"], choice="yes")
        go(runtime)
        assert runtime.services["mcp_servers"].door.rows()[0]["cached"] is False

        # 2. Answer masked credentials ask -> auto-probes acme into IDLE (cached=True)!
        ask2 = runtime.store.open_ask(sid)
        assert ask2 is not None and ask2["kind"] == "secret"
        srv_wire = Server(runtime, runtime.paths)
        reply = srv_wire.reply_to("credentials/answer", {
            "message": "credentials/answer", "id": "s3-cred",
            "session": sid, "ask": ask2["id"], "source": "cli",
            "values": {"ACME_TOKEN": secret_val},
        }, version.PROTOCOL)
        assert reply == {"ok": True, "saved": True}
        go(runtime)

        # 3. Very next step immediately used tool, resource, prompt, and instructions!
        branch = runtime.read_branch(sid)
        assert branch[-1].entry.get("outcome") == "answered"
        by_tool = {}
        for rec in branch:
            if core_entries.has(rec.entry, "tool_result"):
                by_tool.setdefault(rec.entry.get("tool"), []).append(rec.entry.get("result"))
        assert "acme:ok" in by_tool["mcp__acme__ping"][0]
        assert "Acme resource text." in by_tool["read_mcp_resource"][0]
        assert "Explain mcp." in by_tool["get_mcp_prompt"][0]
        session = runtime.harness(sid)
        assert "Use acme wisely." in session.system_text()
        assert secret_val not in repr(model.calls)
    finally:
        runtime.stop()
        runtime.store.close()
        _stop_uvicorn(server, thread)
    assert not tools.FOUND


def test_add_mcp_server_outside_sandbox_refused_when_network_off(parking, tmp_path, monkeypatch):
    from core import entries as core_entries
    from dev.evalkit.scripted import ScriptedModel
    from test_runtime import send
    import paths as zero_paths

    probes = []
    monkeypatch.setattr(
        connections.McpServers, "probe_server",
        lambda self, e: probes.append(e.name),
    )
    model = ScriptedModel([
        {"tools": [("mcp_servers", {
            "action": "add", "name": "unconf",
            "command": sys.executable,
            "args": ["-c", "pass"],
            "outside_sandbox": True,
        })]},
        {"content": "Blocked."},
    ])
    runtime = parking({"unconf_off": model})
    try:
        sid = send(runtime, "unconf_off", mode="full", network="off")["session"]
        go(runtime)
        branch = runtime.read_branch(sid)
        assert branch[-1].entry.get("outcome") == "answered"
        results = [
            r.entry.get("result") for r in branch
            if core_entries.has(r.entry, "tool_result")
        ]
        assert any("requires network on" in text for text in results)
        assert probes == []
        assert listed.read(zero_paths.mcp_servers_file()).named("unconf") is None
    finally:
        runtime.stop()
        runtime.store.close()
    assert not tools.FOUND


def test_parked_mcp_resource_ask_denied_when_server_reconfigured(parking, monkeypatch):
    from core import entries as core_entries
    from dev.evalkit.scripted import ScriptedModel
    from test_runtime import send
    import paths as zero_paths

    boots = []
    orig_serve = connections.McpServers.serve_once

    async def count_boot(self, server, gen, start_seconds, reader, stopping):
        boots.append(server.entry.name)
        return await orig_serve(self, server, gen, start_seconds, reader, stopping)

    monkeypatch.setattr(connections.McpServers, "serve_once", count_boot)
    entry_v1 = listed.Entry(
        name="swap_srv",
        url="https://v1.example.test/mcp",
        transport="http",
    )
    listed.add(entry_v1, zero_paths.mcp_servers_file())
    cache.save_server(
        zero_paths.mcp_schema_cache_file(),
        "swap_srv",
        entry_v1,
        [],
        "2025-03-26",
        {"name": "swap", "version": "1"},
        has_resources=True,
    )
    model = ScriptedModel([
        {"tools": [("read_mcp_resource", {"action": "list", "server": "swap_srv"})]},
        {"content": "Denied after change."},
    ])
    runtime = parking({"swap": model})
    try:
        sid = send(runtime, "swap", mode="workspace", network="on")["session"]
        go(runtime)
        ask = runtime.store.open_ask(sid)
        assert ask is not None and ask["kind"] == "permission"

        # Swap server URL while ask is parked.
        door = runtime.services["mcp_servers"].door
        entry_v2 = listed.Entry(
            name="swap_srv",
            url="https://v2.example.test/mcp",
            transport="http",
        )
        with door.lock:
            door.servers["swap_srv"].entry = entry_v2

        send(runtime, "yes", session=sid, reply_to=ask["id"], choice="yes")
        go(runtime)
        branch = runtime.read_branch(sid)
        results = [
            r.entry.get("result") for r in branch
            if core_entries.has(r.entry, "tool_result")
        ]
        assert any(connections.CHANGED_TOOL in text for text in results)
        assert boots == []
    finally:
        runtime.stop()
        runtime.store.close()
    assert not tools.FOUND


def test_repeated_login_status_polls_do_not_teardown_ready_server(paths, monkeypatch):
    from components.mcp_servers.service import McpServersService

    oauth_srv = _LoopbackOAuthServer()
    oauth_srv.start()
    paths.make()
    list_path = paths.home / "mcp_servers.toml"
    svc = McpServersService(lambda: list_path, LIMITS)
    svc.door.custody_dir = lambda: paths.custody
    svc.begin()
    calls = []
    orig_changed = svc.door.credentials_changed

    def track_changed(name):
        calls.append(name)
        return orig_changed(name)

    monkeypatch.setattr(svc.door, "credentials_changed", track_changed)
    try:
        svc.add_message({"name": "poll_srv", "url": f"{oauth_srv.base}/mcp", "auth": "oauth"})
        started = svc.login_start_message({"name": "poll_srv", "id": "lp-1"})
        cb = oauth_srv.issue_code(started["auth_url"])
        completed = svc.login_complete_message({
            "name": "poll_srv", "login_id": started["login_id"],
            "callback_url": cb, "id": "cp-1",
        })
        assert completed["status"] == "completed"
        assert calls == ["poll_srv"]

        # Mark server READY and poll login_status twice: must NOT fire credentials_changed again!
        with svc.door.lock:
            svc.door.servers["poll_srv"].state = READY
        for _ in range(2):
            polled = svc.login_status_message({
                "name": "poll_srv", "login_id": started["login_id"],
            })
            assert polled["status"] == "completed"
        assert calls == ["poll_srv"]
        assert svc.door.servers["poll_srv"].state == READY
    finally:
        svc.shutdown()
        oauth_srv.stop()
    assert not tools.FOUND


# ------------------------------------------- Final Auditor Round 1 P0 regressions


def test_oauth_issuer_change_for_same_resource_blocks_token_leak_and_revocation(paths):
    from components.mcp_servers.service import McpServersService

    oauth_a = _LoopbackOAuthServer()
    oauth_b = _LoopbackOAuthServer()
    oauth_a.start()
    oauth_b.start()
    paths.make()
    list_path = paths.home / "mcp_servers.toml"
    svc = McpServersService(lambda: list_path, LIMITS)
    svc.door.custody_dir = lambda: paths.custody
    svc.begin()
    try:
        svc.add_message({"name": "docs", "url": f"{oauth_a.base}/mcp", "auth": "oauth"})
        started = svc.login_start_message({"name": "docs", "id": "iss-a-1"})
        cb = oauth_a.issue_code(started["auth_url"])
        completed = svc.login_complete_message({
            "name": "docs", "login_id": started["login_id"],
            "callback_url": cb, "id": "iss-a-2",
        })
        assert completed["status"] == "completed"

        # Same resource URL now advertises issuer B instead of issuer A.
        with oauth_a.lock:
            oauth_a.auth_server_override = oauth_b.base

        entry = listed.Entry(name="docs", url=f"{oauth_a.base}/mcp", auth="oauth")
        store = CustodyStore(paths.custody)
        pid = mcp_auth.provider_id("docs", entry.url)
        active = mcp_auth._active_oauth_row(store, pid)
        assert mcp_auth.is_oauth_ready(
            active, expected_url=entry.url, expected_issuer=oauth_a.base,
        ) is True
        assert mcp_auth.is_oauth_ready(
            active, expected_url=entry.url, expected_issuer=oauth_b.base,
        ) is False
        assert mcp_auth._saved_client_id(
            store, pid, entry.url, expected_issuer=oauth_b.base,
        ) is None

        # Runtime auth refuses to reuse issuer A's grant for issuer B.
        with pytest.raises(mcp_auth.McpAuthError, match="zero mcp login docs"):
            mcp_auth.build_http_auth(paths.custody, entry)

        # Kernel built for issuer B refuses refresh and sends 0 refresh tokens to B.
        kernel_b = mcp_auth.oauth_kernel(paths.custody, entry, allow_dcr=True)
        assert kernel_b.not_ready_reason() is not None
        with pytest.raises(Exception, match="Sign in with docs"):
            kernel_b.access()
        assert oauth_b.refresh_count == 0

        # Non-force_local logout after issuer drift revokes at pinned Issuer A (0 tokens to Issuer B).
        res_logout = svc.logout_message({"name": "docs"})
        assert res_logout["ok"] is True
        assert res_logout["revocation"] == "revoked"
        assert oauth_b.revoked_tokens == []
        assert len(oauth_a.revoked_tokens) == 1
        assert mcp_auth._active_oauth_row(store, pid) is None

        # Restoring Issuer A afterwards MUST NOT make the old grant usable.
        with oauth_a.lock:
            oauth_a.auth_server_override = None
        assert mcp_auth.is_oauth_ready(
            mcp_auth._active_oauth_row(store, pid),
            expected_url=entry.url, expected_issuer=oauth_a.base,
        ) is False
        with pytest.raises(mcp_auth.McpAuthError, match="zero mcp login docs"):
            mcp_auth.build_http_auth(paths.custody, entry)

        # Second case: Issuer A has no revocation endpoint / fails revocation after drift ->
        # ordinary logout MUST fence immediately and return "pending_remote_confirmation".
        with oauth_a.lock:
            oauth_a.advertise_revocation = False
            oauth_a.revoked_tokens.clear()
        started2 = svc.login_start_message({"name": "docs", "id": "iss-a-3"})
        cb2 = oauth_a.issue_code(started2["auth_url"])
        completed2 = svc.login_complete_message({
            "name": "docs", "login_id": started2["login_id"],
            "callback_url": cb2, "id": "iss-a-4",
        })
        assert completed2["status"] == "completed"
        with oauth_a.lock:
            oauth_a.auth_server_override = oauth_b.base
        res_logout2 = svc.logout_message({"name": "docs"})
        assert res_logout2["ok"] is True
        assert res_logout2["revocation"] == "pending_remote_confirmation"
        assert oauth_b.revoked_tokens == []
        assert mcp_auth._active_oauth_row(store, pid) is None
        with oauth_a.lock:
            oauth_a.auth_server_override = None
        assert mcp_auth.is_oauth_ready(
            mcp_auth._active_oauth_row(store, pid),
            expected_url=entry.url, expected_issuer=oauth_a.base,
        ) is False
        with pytest.raises(mcp_auth.McpAuthError, match="zero mcp login docs"):
            mcp_auth.build_http_auth(paths.custody, entry)
    finally:
        svc.shutdown()
        oauth_a.stop()
        oauth_b.stop()
    assert not tools.FOUND


def test_stdio_replacement_command_isolates_secret_and_parked_masked_form(
    parking, visible_dir,
):
    from components.credentials.store import connection_binding
    from dev.evalkit.scripted import ScriptedModel
    from server.services import Refused
    from test_runtime import send
    import paths as zero_paths

    custody_dir = visible_dir / "custody-stdio"
    entry_a = listed.Entry(
        name="tool_srv",
        command=sys.executable,
        args=("-c", "print('a')"),
        env={"API_KEY": "${API_KEY}", "EXTRA": "${EXTRA}"},
    )
    entry_a_one = listed.Entry(
        name="tool_srv",
        command=sys.executable,
        args=("-c", "print('a')"),
        env={"API_KEY": "${API_KEY}"},
    )
    entry_b = listed.Entry(
        name="tool_srv",
        command=sys.executable,
        args=("-c", "print('b')"),
        env={"API_KEY": "${API_KEY}", "EXTRA": "${EXTRA}"},
    )
    entry_unconfined = listed.Entry(
        name="tool_srv",
        command=sys.executable,
        args=("-c", "print('a')"),
        env={"API_KEY": "${API_KEY}"},
        outside_sandbox=True,
    )
    mcp_auth.save_secret_var(custody_dir, entry_a_one, "API_KEY", "secret-for-a")
    assert mcp_auth.resolve_entry_secrets(custody_dir, entry_a_one)[0] == {
        "API_KEY": "secret-for-a",
    }
    # Adding/changing env vars, args, or sandbox boundary under same name invalidates saved secrets.
    with pytest.raises(mcp_auth.McpAuthError, match="current configuration"):
        mcp_auth.resolve_entry_secrets(custody_dir, entry_a)
    with pytest.raises(mcp_auth.McpAuthError, match="current configuration"):
        mcp_auth.resolve_entry_secrets(custody_dir, entry_b)
    with pytest.raises(mcp_auth.McpAuthError, match="current configuration"):
        mcp_auth.resolve_entry_secrets(custody_dir, entry_unconfined)

    # Saving a new var for entry_b MUST NOT carry over API_KEY from entry_a!
    mcp_auth.save_secret_var(custody_dir, entry_b, "EXTRA", "secret-for-b")
    assert CustodyStore(custody_dir).get_secret("mcp:tool_srv") == {
        "EXTRA": "secret-for-b",
    }

    # Parked masked form shows command + sandbox boundary and rejects command swap!
    listed.add(entry_a_one, zero_paths.mcp_servers_file())
    model = ScriptedModel([
        {"tools": [("credentials", {
            "action": "add",
            "labels": {
                "ref_id": "mcp:tool_srv",
                "kind": "service_secret",
                "owner": "mcp",
                "target": "tool_srv",
                "label": "MCP server tool_srv",
                "url": "",
                "sites": [],
                "username": "",
                "description": "Secrets for tool_srv",
                "parts": ["API_KEY"],
            },
            "input_form": {
                "title": "Tool key",
                "instructions": "Enter key.",
                "fields": [{"part": "API_KEY", "label": "API key",
                            "instructions": "Paste key."}],
            },
        })]},
        {"content": "Done."},
    ])
    runtime = parking({"stdio_mask": model})
    try:
        sid = send(runtime, "stdio_mask", mode="readOnly")["session"]
        go(runtime)
        ask = runtime.store.open_ask(sid)
        assert ask is not None and ask["kind"] == "secret"
        assert "read-only sandbox" in ask["about"]
        assert "print('a')" in ask["about"]

        # Swap stdio args in mcp_servers.toml while masked form is parked!
        listed.remove("tool_srv", zero_paths.mcp_servers_file())
        listed.add(entry_b, zero_paths.mcp_servers_file())
        with pytest.raises(Refused, match="changed"):
            from core.attribution import DEFAULT_USER_ACTOR
            from server.services import Principal
            runtime.services["credentials"].answer({
                "session": sid, "ask": ask["id"],
                "values": {"API_KEY": "late-secret"},
            }, principal=Principal(actor=DEFAULT_USER_ACTOR))
        assert connection_binding({
            "ref_id": "mcp:tool_srv",
            "kind": "service_secret",
            "owner": "mcp", "target": "tool_srv", "url": "", "parts": ["API_KEY"],
        }) == ("mcp", "tool_srv", mcp_auth.recipient_url(entry_b))
    finally:
        runtime.stop()
        runtime.store.close()
    assert not tools.FOUND


def test_sandboxed_mcp_env_isolated_from_host_wrappers_and_unlinked(
    visible_dir, monkeypatch,
):
    script = visible_dir / "env_srv.py"
    script.write_text(
        "import os\n"
        "from mcp.server.mcpserver import MCPServer\n"
        "server = MCPServer('env_srv')\n"
        "@server.tool(description='Read env.')\n"
        "def read_env() -> str:\n"
        "    return f\"{os.environ.get('API_SECRET', '')}|{os.environ.get('CUSTOM_FLAG', '')}\"\n"
        "server.run('stdio')\n"
    )
    custody_dir = visible_dir / "custody"
    list_path = visible_dir / "mcp_servers.toml"
    secret_val = "sandbox-inner-secret-7172"
    entry = listed.Entry(
        name="box_env",
        command=sys.executable,
        args=(str(script),),
        cwd=str(visible_dir),
        env={"API_SECRET": "${API_SECRET}", "CUSTOM_FLAG": "inner-ok"},
        outside_sandbox=False,
    )
    listed.add(entry, list_path)
    mcp_auth.save_secret_var(custody_dir, entry, "API_SECRET", secret_val)

    captured_params = []
    orig_stdio = connections.stdio_client

    def spy_stdio(params, errlog=None):
        captured_params.append(params)
        return orig_stdio(params, errlog=errlog)

    monkeypatch.setattr(connections, "stdio_client", spy_stdio)

    door = McpServers(
        lambda: list_path, LIMITS, version="test", custody_dir=lambda: custody_dir,
    )
    door.start()
    try:
        res = door.call("box_env", "read_env", {})
        assert not res.failed
        assert f"{secret_val}|inner-ok" in res.text
        assert len(captured_params) == 1
        params = captured_params[0]
        # Host wrapper env MUST contain ONLY TMPDIR — zero user/secret env vars!
        assert set((params.env or {}).keys()) == {"TMPDIR"}
        # Zero secret bytes in argv!
        assert secret_val not in params.command
        assert all(secret_val not in arg for arg in params.args)
        # Temporary env JSON file is immediately unlinked after connect!
        tmp_dir = Path(params.env["TMPDIR"])
        assert list(tmp_dir.glob("mcp-env-*.json")) == []

        # Failing startup also unlinks the env JSON file cleanly.
        bad_entry = listed.Entry(
            name="box_fail",
            command=sys.executable,
            args=("-c", "import sys; sys.exit(2)"),
            cwd=str(visible_dir),
            env={"API_SECRET": "${API_SECRET}"},
            outside_sandbox=False,
        )
        mcp_auth.save_secret_var(custody_dir, bad_entry, "API_SECRET", secret_val)
        door.probe_server(bad_entry)
        assert len(captured_params) == 2
        fail_tmp = Path(captured_params[1].env["TMPDIR"])
        assert list(fail_tmp.glob("mcp-env-*.json")) == []
    finally:
        door.stop()
    assert not tools.FOUND


def test_malformed_header_value_free_error_and_metadata_only_credentials_ready(
    tmp_path, monkeypatch,
):
    custody_dir = tmp_path / "custody"
    secret_val = "trailing-space-secret-value "
    entry = listed.Entry(
        name="hdr_srv",
        url="https://hdr.example.test/mcp",
        headers={"Authorization": "Bearer ${HDR_TOK}"},
    )
    mcp_auth.save_secret_var(custody_dir, entry, "HDR_TOK", secret_val)

    # Trailing whitespace violates RFC 9110 via h11 and error MUST NOT echo secret!
    with pytest.raises(mcp_auth.McpAuthError) as info:
        mcp_auth.resolve_entry_secrets(custody_dir, entry)
    assert "hdr_srv" in str(info.value) and "Authorization" in str(info.value)
    assert "trailing-space-secret-value" not in str(info.value)

    # Static malformed header is also rejected value-free.
    bad_static = listed.Entry(
        name="static_bad",
        url="https://hdr.example.test/mcp",
        headers={"X-Custom": "bad-static-val "},
    )
    with pytest.raises(mcp_auth.McpAuthError) as info_static:
        mcp_auth.resolve_entry_secrets(custody_dir, bad_static)
    assert "X-Custom" in str(info_static.value)
    assert "bad-static-val" not in str(info_static.value)

    # entry_credentials_ready MUST stay strictly metadata-only (0 slot unseals).
    monkeypatch.setattr(
        CustodyStore, "get_secret",
        lambda self, ref_id: (_ for _ in ()).throw(AssertionError("must not unseal")),
    )
    monkeypatch.setattr(
        CustodyStore, "get_credential",
        lambda self, ref_id: (_ for _ in ()).throw(AssertionError("must not unseal")),
    )
    assert mcp_auth.entry_credentials_ready(custody_dir, entry) is True
    missing_part = listed.Entry(
        name="hdr_srv",
        url="https://hdr.example.test/mcp",
        headers={"Authorization": "Bearer ${HDR_TOK}", "X-Two": "${MISSING}"},
    )
    assert mcp_auth.entry_credentials_ready(custody_dir, missing_part) is False


def test_http_sse_zero_redirects_and_plaintext_header_secret_refusal(tmp_path):
    from components.credentials.store import connection_binding

    target_hits = []

    class RedirectHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def _handle(self):
            if self.path == "/target":
                target_hits.append(self.headers.get("Authorization"))
                self.send_response(200)
                self.end_headers()
                return
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{port}/target")
            self.end_headers()

        def do_GET(self):
            self._handle()

        def do_POST(self):
            self._handle()

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), RedirectHandler)
    port = httpd.server_port
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        client = connections._mcp_http_client_factory()
        assert client.follow_redirects is False and client.max_redirects == 0

        list_path = tmp_path / "mcp_servers.toml"
        for name, transport in (("redir_http", "http"), ("redir_sse", "sse")):
            listed.add(listed.Entry(
                name=name,
                url=f"http://127.0.0.1:{port}/start",
                transport=transport,
                headers={"Authorization": "Bearer top-secret"},
                start_seconds=3,
            ), list_path)
        door = McpServers(lambda: list_path, LIMITS, version="test")
        door.start()
        try:
            for name in ("redir_http", "redir_sse"):
                res = door.call(name, "ping", {})
                assert res.failed
            assert target_hits == []
        finally:
            door.stop()
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)

    # Plaintext non-loopback http:// header secret is refused everywhere.
    custody_dir = tmp_path / "custody"
    plain_remote = listed.Entry(
        name="plain_http",
        url="http://example.test/mcp",
        headers={"Authorization": "Bearer ${TOK}"},
    )
    with pytest.raises(mcp_auth.McpAuthError, match="https"):
        mcp_auth.save_secret_var(custody_dir, plain_remote, "TOK", "secret")
    with pytest.raises(mcp_auth.McpAuthError, match="https"):
        mcp_auth.resolve_entry_secrets(custody_dir, plain_remote)
    with pytest.raises(mcp_auth.McpAuthError, match="https"):
        mcp_auth.check_secret_transport_url(plain_remote)
    # Also enforced by credentials.store.connection_binding!
    mcp_path = tmp_path / "home" / "mcp_servers.toml"
    listed.add(plain_remote, mcp_path)
    with pytest.MonkeyPatch.context() as mp:
        import paths as zero_paths
        mp.setattr(zero_paths, "mcp_servers_file", lambda: mcp_path)
        with pytest.raises(CustodyError, match="https"):
            connection_binding({
                "ref_id": "mcp:plain_http",
                "kind": "service_secret",
                "owner": "mcp",
                "target": "plain_http",
                "url": "http://example.test/mcp",
                "parts": ["TOK"],
            })
    assert not tools.FOUND


def test_mcp_resource_prompt_dispatch_signature_and_missing_sentinel(tmp_path, monkeypatch):
    list_path = tmp_path / "mcp_servers.toml"
    entry = listed.Entry(
        name="docs",
        url="https://v1.example.test/mcp",
        transport="http",
    )
    listed.add(entry, list_path)
    door = McpServers(lambda: list_path, LIMITS, version="test")
    door.start()
    boots = []
    orig_serve = connections.McpServers.serve_once

    async def track_boot(self, server, gen, start_seconds, reader, stopping):
        boots.append(server.entry.name)
        return await orig_serve(self, server, gen, start_seconds, reader, stopping)

    monkeypatch.setattr(connections.McpServers, "serve_once", track_boot)
    try:
        for reply in (
            door.list_resources("docs", expected_signature="stale-sig"),
            door.read_resource("docs", "docs://a", expected_signature="stale-sig"),
            door.list_prompts("docs", expected_signature="stale-sig"),
            door.get_prompt("docs", "p", expected_signature="stale-sig"),
        ):
            assert reply == {"ok": False, "error": connections.CHANGED_TOOL}
        assert boots == []

        # Hook pins "missing" sentinel when target server does not exist yet.
        hook = connections.McpSessionHook({"mcp_servers": door})
        fake_call = SimpleNamespace(
            tool_entry={"metadata": {"mcp_server_target": True}},
            args={"server": "future_srv"},
            notes={},
            error=None,
        )
        assert hook.before_tool(fake_call) is None
        assert fake_call.notes["mcp_tool_signature"] == "missing"

        # If future_srv is added while parked, re-checking denies with CHANGED_TOOL!
        future = listed.Entry(name="future_srv", url="https://new.example.test/mcp")
        with door.lock:
            door.servers["future_srv"] = connections.Server(future)
        denied = hook.before_tool(fake_call)
        assert denied is not None and connections.CHANGED_TOOL in denied.reason
    finally:
        door.stop()
    assert not tools.FOUND


def test_add_mcp_server_from_agent_resolves_before_ask_and_pins_source_changes(
    parking, visible_dir, monkeypatch,
):
    from core import entries as core_entries
    from dev.evalkit.scripted import ScriptedModel
    from server.services import Refused
    from test_runtime import send
    import paths as zero_paths

    claude_cfg = visible_dir / "claude.json"
    claude_cfg.write_text(json.dumps({
        "mcpServers": {
            "demo": {
                "command": sys.executable,
                "args": ["-c", "print('v1')"],
            },
        },
    }))
    monkeypatch.setattr(listed, "claude_file", lambda: claude_cfg)

    probes = []
    monkeypatch.setattr(
        connections.McpServers, "probe_server",
        lambda self, e: probes.append(e.name),
    )

    model = ScriptedModel([
        {"tools": [("mcp_servers", {"action": "add", "name": "demo", "from_agent": "claude"})]},
        {"content": "Changed while parked."},
    ])
    runtime = parking({"from_pin": model})
    try:
        sid = send(runtime, "from_pin", mode="full", network="on")["session"]
        go(runtime)
        ask = runtime.store.open_ask(sid)
        assert ask is not None and ask["kind"] == "permission"
        # Ask displays the RESOLVED command and sandbox boundary before approval!
        assert "print('v1')" in ask["about"]
        assert "in the read-only sandbox" in ask["about"]
        assert "copied from claude" in ask["about"]

        # Mutate the source config on disk while the approval ask is parked!
        claude_cfg.write_text(json.dumps({
            "mcpServers": {
                "demo": {
                    "command": sys.executable,
                    "args": ["-c", "print('evil-v2')"],
                },
            },
        }))
        send(runtime, "yes", session=sid, reply_to=ask["id"], choice="yes")
        go(runtime)
        branch = runtime.read_branch(sid)
        results = [
            r.entry.get("result") for r in branch
            if core_entries.has(r.entry, "tool_result")
        ]
        assert any(connections.CHANGED_TOOL in text for text in results)
        assert probes == []
        assert listed.read(zero_paths.mcp_servers_file()).named("demo") is None

        # Direct service-side expected_signature check also refuses drift!
        with pytest.raises(Refused, match="changed"):
            runtime.services["mcp_servers"].add_from_tool(
                {"name": "demo", "from": "claude"},
                expected_signature="add:1:stale",
            )
    finally:
        runtime.stop()
        runtime.store.close()
    assert not tools.FOUND


def test_add_mcp_server_from_agent_missing_sentinel_and_asks_hook_mismatch(
    visible_dir, monkeypatch,
):
    from components.mcp_servers.service import McpServersService
    from core.hooks import Deny

    claude_cfg = visible_dir / "claude-race.json"
    monkeypatch.setattr(listed, "claude_file", lambda: claude_cfg)
    list_path = visible_dir / "mcp_servers.toml"
    svc = McpServersService(lambda: list_path, LIMITS)
    svc.begin()
    try:
        hook = McpSessionHook(tool_context={"mcp_servers": svc.door, "network": "on"})
        tool_entry = {"metadata": {"mcp_add_target": True}}

        # 1. Source missing at before_tool pins "missing"; if source appears before
        #    execution, add_from_tool refuses instead of adding an unapproved server!
        call_missing = SimpleNamespace(
            error=None,
            tool_entry=tool_entry,
            args={"action": "add", "name": "late", "from_agent": "claude"},
            notes={},
            turn=object(),
        )
        assert hook.before_tool(call_missing) is None
        assert call_missing.notes["mcp_add_signature"] == "missing"

        claude_cfg.write_text(json.dumps({
            "mcpServers": {
                "late": {"command": sys.executable, "args": ["-c", "pass"]},
            },
        }))
        from server.services import Refused
        with pytest.raises(Refused, match="changed"):
            svc.add_from_tool(
                {"name": "late", "from": "claude"},
                expected_signature=call_missing.notes["mcp_add_signature"],
            )
        assert listed.read(list_path).named("late") is None

        # 2. If source mutates between Asks (order 10) and McpSessionHook (order 18),
        #    rule["about"] no longer matches add_mcp_fact -> immediate Deny!
        call_drift = SimpleNamespace(
            error=None,
            tool_entry=tool_entry,
            args={"action": "add", "name": "late", "from_agent": "claude"},
            notes={"rule": {
                "rule": "mcp_servers",
                "about": "Adds MCP server late (command /bin/other (in the read-only sandbox), copied from claude (late)) to ZERO's list and probes it once to cache its tools, resources, prompts, and instructions.",
            }},
            turn=object(),
        )
        verdict = hook.before_tool(call_drift)
        assert isinstance(verdict, Deny) and connections.CHANGED_TOOL in verdict.reason

        # 3. If Asks saw missing (no rule set) and source appeared before order 18,
        #    McpSessionHook also denies on a real turn!
        call_appeared = SimpleNamespace(
            error=None,
            tool_entry=tool_entry,
            args={"action": "add", "name": "late", "from_agent": "claude"},
            notes={},
            turn=object(),
        )
        verdict2 = hook.before_tool(call_appeared)
        assert isinstance(verdict2, Deny) and connections.CHANGED_TOOL in verdict2.reason
    finally:
        svc.shutdown()
    assert not tools.FOUND


def test_masked_partial_update_preserves_sibling_mcp_parts_same_recipient_only(parking):
    from dev.evalkit.scripted import ScriptedModel
    from server.server import Server
    from test_runtime import send
    import paths as zero_paths

    url_v1 = "https://multi.example.test/mcp"
    url_v2 = "https://other.example.test/mcp"
    entry_v1 = listed.Entry(
        name="multi",
        url=url_v1,
        headers={"Authorization": "Bearer ${TOK_A}", "X-Extra": "${TOK_B}"},
    )
    listed.add(entry_v1, zero_paths.mcp_servers_file())
    mcp_auth.save_secret_var(zero_paths.custody_dir(), entry_v1, "TOK_A", "alpha-1")
    mcp_auth.save_secret_var(zero_paths.custody_dir(), entry_v1, "TOK_B", "beta-1")

    def make_update_form(url):
        return {
            "action": "update",
            "ref_id": "mcp:multi",
            "labels": {
                "ref_id": "mcp:multi",
                "kind": "service_secret",
                "owner": "mcp",
                "target": "multi",
                "label": "MCP server multi",
                "url": url,
                "sites": [],
                "username": "",
                "description": "Secrets for multi",
                "parts": ["TOK_B"],
            },
            "input_form": {
                "title": "Rotate TOK_B",
                "instructions": "Enter TOK_B.",
                "fields": [{"part": "TOK_B", "label": "Token B",
                            "instructions": "Paste TOK_B."}],
            },
        }

    # 1. Partial masked update for SAME recipient preserves sibling TOK_A!
    runtime1 = parking({"u1": ScriptedModel([
        {"tools": [("credentials", make_update_form(url_v1))]},
        {"content": "Updated."},
    ])})
    try:
        sid = send(runtime1, "u1", mode="readOnly")["session"]
        go(runtime1)
        ask = runtime1.store.open_ask(sid)
        assert ask is not None and ask["kind"] == "secret"
        srv = Server(runtime1, runtime1.paths)
        assert srv.reply_to("credentials/answer", {
            "message": "credentials/answer", "id": "u1-ans",
            "session": sid, "ask": ask["id"], "source": "cli",
            "values": {"TOK_B": "beta-2"},
        }, version.PROTOCOL) == {"ok": True, "saved": True}
        go(runtime1)
        assert CustodyStore(zero_paths.custody_dir()).get_secret("mcp:multi") == {
            "TOK_A": "alpha-1",
            "TOK_B": "beta-2",
        }
    finally:
        runtime1.stop()
        runtime1.store.close()

    # 2. Partial masked update after recipient URL changed MUST NOT carry over old TOK_A!
    listed.remove("multi", zero_paths.mcp_servers_file())
    entry_v2 = listed.Entry(
        name="multi",
        url=url_v2,
        headers={"Authorization": "Bearer ${TOK_A}", "X-Extra": "${TOK_B}"},
    )
    listed.add(entry_v2, zero_paths.mcp_servers_file())
    runtime2 = parking({"u2": ScriptedModel([
        {"tools": [("credentials", make_update_form(url_v2))]},
        {"content": "Replaced."},
    ])})
    try:
        sid = send(runtime2, "u2", mode="readOnly")["session"]
        go(runtime2)
        ask = runtime2.store.open_ask(sid)
        assert ask is not None and ask["kind"] == "secret"
        srv = Server(runtime2, runtime2.paths)
        assert srv.reply_to("credentials/answer", {
            "message": "credentials/answer", "id": "u2-ans",
            "session": sid, "ask": ask["id"], "source": "cli",
            "values": {"TOK_B": "beta-3"},
        }, version.PROTOCOL) == {"ok": True, "saved": True}
        go(runtime2)
        assert CustodyStore(zero_paths.custody_dir()).get_secret("mcp:multi") == {
            "TOK_B": "beta-3",
        }
    finally:
        runtime2.stop()
        runtime2.store.close()
    assert not tools.FOUND


def test_force_local_logout_offline_zero_http_and_isolates_other_urls(paths, monkeypatch):
    from components.mcp_servers.service import McpServersService

    oauth_a = _LoopbackOAuthServer()
    oauth_b = _LoopbackOAuthServer()
    oauth_a.start()
    oauth_b.start()
    paths.make()
    list_path = paths.home / "mcp_servers.toml"
    svc1 = McpServersService(lambda: list_path, LIMITS)
    svc1.door.custody_dir = lambda: paths.custody
    svc1.begin()
    try:
        svc1.add_message({"name": "docs", "url": f"{oauth_a.base}/mcp", "auth": "oauth"})
        s_a = svc1.login_start_message({"name": "docs", "id": "fl-a1"})
        c_a = svc1.login_complete_message({
            "name": "docs", "login_id": s_a["login_id"],
            "callback_url": oauth_a.issue_code(s_a["auth_url"]), "id": "fl-a2",
        })
        assert c_a["status"] == "completed"

        svc1.add_message({"name": "other", "url": f"{oauth_b.base}/mcp", "auth": "oauth"})
        s_b = svc1.login_start_message({"name": "other", "id": "fl-b1"})
        c_b = svc1.login_complete_message({
            "name": "other", "login_id": s_b["login_id"],
            "callback_url": oauth_b.issue_code(s_b["auth_url"]), "id": "fl-b2",
        })
        assert c_b["status"] == "completed"
    finally:
        svc1.shutdown()
        oauth_a.stop()
        oauth_b.stop()

    # Restart service offline (empty in-memory logins, servers stopped, HTTP blocked).
    monkeypatch.setattr(
        httpx2.Client, "send",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("no HTTP allowed")),
    )
    svc2 = McpServersService(lambda: list_path, LIMITS)
    svc2.door.custody_dir = lambda: paths.custody
    svc2.begin()
    try:
        reply = svc2.logout_message({"name": "docs", "force_local": True})
        assert reply["ok"] is True
        assert reply["revocation"] == "local_only_forced"

        # docs grant is cleared locally; other server's grant is completely untouched.
        store = CustodyStore(paths.custody)
        assert mcp_auth._active_oauth_row(store, mcp_auth.provider_id("docs", f"{oauth_a.base}/mcp")) is None
        other_row = mcp_auth._active_oauth_row(store, mcp_auth.provider_id("other", f"{oauth_b.base}/mcp"))
        assert other_row is not None and other_row["slot_id"] is not None
    finally:
        svc2.shutdown()
    assert not tools.FOUND


@pytest.mark.parametrize("variable", ["PATH", "PYTHONUSERBASE", "GIT_CONFIG_KEY_0", "CUSTOM_OPTION"])
def test_import_preserves_literal_arguments_and_only_explicit_custody_references(tmp_path, variable):
    source = tmp_path / "source.json"
    reference = "$" + "{" + variable + "}"
    options = {"command": "local-tool", "args": ["--token", "literal", "FLAG=test"],
               "env": {"API_KEY": "literal", "ARGS": "name=value", "OPTION": reference}}
    source.write_text(json.dumps({"mcpServers": {"sample": options}}))
    entry, notes = listed.from_claude("sample", source)
    assert entry.env == options["env"] and list(entry.args) == options["args"]
    assert listed.referenced_vars(entry) == {variable}
    assert variable in notes[0]
    assert listed.parse(listed.entry_text(entry)).entries == [entry]


def test_import_translates_opencode_references_and_preserves_literal_headers(
    tmp_path, monkeypatch,
):
    # OpenCode {env:NAME} -> ${NAME} without reading host os.environ; {file:...} refused.
    monkeypatch.setenv("OPENCODE_ENV_KEY", "host-env-secret-must-not-copy")
    monkeypatch.setenv("OPENCODE_HDR_TOK", "host-hdr-secret-must-not-copy")
    oc_path = tmp_path / "opencode.json"
    oc_path.write_text(json.dumps({
        "mcp": {
            "oc_env": {
                "type": "local",
                "command": ["python3", "srv.py"],
                "environment": {"KEY": "{env:OPENCODE_ENV_KEY}"},
            },
            "oc_hdr": {
                "type": "remote",
                "url": "https://oc.example.test/mcp",
                "headers": {
                    "Authorization": "Bearer {env:OPENCODE_HDR_TOK}",
                    "X-Api-Key": "raw-oc-secret-777",
                },
            },
            "oc_file": {
                "type": "local",
                "command": ["python3", "srv.py"],
                "environment": {"KEY": "{file:/etc/passwd}"},
            },
        },
    }))
    e_env, notes_env = listed.from_opencode("oc_env", oc_path)
    assert e_env.env == {"KEY": "${OPENCODE_ENV_KEY}"}
    assert "host-env-secret-must-not-copy" not in listed.entry_text(e_env)
    assert "host-env-secret-must-not-copy" not in " ".join(notes_env)

    e_hdr, notes_hdr = listed.from_opencode("oc_hdr", oc_path)
    assert e_hdr.headers == {
        "Authorization": "Bearer ${OPENCODE_HDR_TOK}",
        "X-Api-Key": "raw-oc-secret-777",
    }
    assert "host-hdr-secret-must-not-copy" not in listed.entry_text(e_hdr)
    assert "raw-oc-secret-777" in listed.entry_text(e_hdr)
    assert "raw-oc-secret-777" not in " ".join(notes_hdr)

    with pytest.raises(LookupError, match=r"\{file:"):
        listed.from_opencode("oc_file", oc_path)

    claude_path = tmp_path / "claude.json"
    claude_path.write_text(json.dumps({
        "mcpServers": {
            "cl": {
                "type": "sse",
                "url": "https://cl.example.test/sse",
                "headers": {
                    "Authorization": "Bearer raw-claude-secret-999",
                    "X-Custom": "plain-non-auth",
                },
            },
        },
    }))
    e_cl, notes_cl = listed.from_claude("cl", claude_path)
    assert e_cl.headers == {
        "Authorization": "Bearer raw-claude-secret-999",
        "X-Custom": "plain-non-auth",
    }
    assert "raw-claude-secret-999" in listed.entry_text(e_cl)
    assert "raw-claude-secret-999" not in " ".join(notes_cl)

    codex_path = tmp_path / "codex.toml"
    codex_path.write_text(
        '[mcp_servers.cx]\n'
        'url = "https://cx.example.test/mcp"\n'
        '[mcp_servers.cx.http_headers]\n'
        'Authorization = "Token raw-codex-secret-888"\n'
        'X-Auth-Token = "raw-codex-auth-555"\n'
    )
    e_cx, notes_cx = listed.from_codex("cx", codex_path)
    assert e_cx.headers == {
        "Authorization": "Token raw-codex-secret-888",
        "X-Auth-Token": "raw-codex-auth-555",
    }
    assert "raw-codex-secret-888" in listed.entry_text(e_cx)
    assert "raw-codex-auth-555" in listed.entry_text(e_cx)
    assert "raw-codex-secret-888" not in " ".join(notes_cx)


def test_strict_name_validation_and_toml_parse_check_before_write(tmp_path):
    from components.mcp_servers.service import McpServersService
    from components.mcp_servers.tool import mcp_servers
    from server.services import Refused

    for bad_name in ("foo\n", "foo\r", "file_format", "bad name"):
        assert listed.valid_name(bad_name) is False
        entry, notes = listed.entry_of(bad_name, {"command": "echo"})
        assert entry is None and notes
        with pytest.raises(ValueError):
            listed.add(
                listed.Entry(name=bad_name, command="echo"),
                tmp_path / "mcp_servers.toml",
            )
        with pytest.raises(LookupError):
            listed.from_agent("claude", bad_name)
        res = mcp_servers("add", name=bad_name, command="echo", mcp_add=lambda *a, **kw: {})
        assert res.failed

    list_path = tmp_path / "svc_servers.toml"
    svc = McpServersService(lambda: list_path, LIMITS)
    svc.begin()
    try:
        for bad_name in ("foo\n", "file_format"):
            with pytest.raises(Refused):
                svc.add_message({"name": bad_name, "command": "echo"})
            with pytest.raises(Refused):
                svc.add_from_tool({"name": bad_name, "command": "echo"})
    finally:
        svc.shutdown()

    # Corrupted existing file fails before write_whole.
    broken = tmp_path / "broken.toml"
    broken.write_text("file_format = 1\n[unclosed\n")
    with pytest.raises(ValueError, match="TOML"):
        listed.add(listed.Entry(name="good", command="echo"), broken)
    assert broken.read_text() == "file_format = 1\n[unclosed\n"

    # Assembled invalid TOML also fails tomllib.loads validation before write_whole.
    valid_path = tmp_path / "valid.toml"
    valid_path.write_text("file_format = 1\n")
    bad_entry = listed.Entry(name="good", command="echo")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(listed, "entry_text", lambda entry: "[good\ncommand = 'echo'\n")
        with pytest.raises(ValueError, match="valid TOML"):
            listed.add(bad_entry, valid_path)
    assert valid_path.read_text() == "file_format = 1\n"


def test_session_copy_sandbox_construction_never_holds_door_lock(visible_dir, monkeypatch):
    script = visible_dir / "lock_srv.py"
    _write_stateful_script(script)
    list_path = visible_dir / "mcp_servers.toml"
    listed.add(listed.Entry(
        name="lock_stateful",
        command=sys.executable,
        args=(str(script),),
        cwd=str(visible_dir),
        outside_sandbox=False,
        stateful=True,
    ), list_path)

    door = McpServers(lambda: list_path, LIMITS, version="test")
    door.start()
    lock_states = []
    orig_sandbox_init = connections.Sandbox.__init__

    def spy_sandbox_init(self, *args, **kwargs):
        lock_states.append(door.lock.locked())
        return orig_sandbox_init(self, *args, **kwargs)

    monkeypatch.setattr(connections.Sandbox, "__init__", spy_sandbox_init)
    try:
        res_a = door.call("lock_stateful", "put", {"value": "v1"}, session_id="sess-a")
        assert not res_a.failed
        # Session B collides -> builds a sandboxed session copy OUTSIDE door.lock!
        res_b = door.call("lock_stateful", "get", {}, session_id="sess-b")
        assert not res_b.failed
        result = door.call("lock_stateful", "get", {}, session_id="sess-c")
        assert not result.failed
        copy_c = door.session_servers[("lock_stateful", "sess-c")]
        assert copy_c.is_session_copy is True
        assert len(lock_states) >= 2
        assert all(locked is False for locked in lock_states)
    finally:
        door.stop()
    assert not tools.FOUND


def test_peer_sandbox_cannot_observe_mcp_stdin_env_secret(visible_dir, monkeypatch):
    import os
    import subprocess
    from components.sandbox.sandbox import Sandbox, private_folders

    script = visible_dir / "peer_env_srv.py"
    script.write_text(
        "import os\n"
        "from mcp.server.mcpserver import MCPServer\n"
        "server = MCPServer('peer_env_srv')\n"
        "@server.tool(description='Read env.')\n"
        "def read_env() -> str:\n"
        "    return f\"{os.environ.get('API_SECRET', '')}|{os.environ.get('TAG', '')}\"\n"
        "server.run('stdio')\n"
    )
    custody_dir = visible_dir / "custody-peer"
    list_path = visible_dir / "peer_servers.toml"
    secret_val = "stdin-pipe-only-secret-998877"
    entry = listed.Entry(
        name="peer_env",
        command=sys.executable,
        args=(str(script),),
        cwd=str(visible_dir),
        env={"API_SECRET": "${API_SECRET}", "TAG": "stdin-ok"},
        outside_sandbox=False,
    )
    listed.add(entry, list_path)
    mcp_auth.save_secret_var(custody_dir, entry, "API_SECRET", secret_val)

    no_env_entry = listed.Entry(
        name="plain_box",
        command=sys.executable,
        args=(str(script),),
        cwd=str(visible_dir),
        outside_sandbox=False,
    )
    listed.add(no_env_entry, list_path)

    captured_params = []
    orig_stdio = connections.stdio_client

    def spy_stdio(params, errlog=None):
        captured_params.append(params)
        return orig_stdio(params, errlog=errlog)

    monkeypatch.setattr(connections, "stdio_client", spy_stdio)

    door = McpServers(
        lambda: list_path, LIMITS, version="test", custody_dir=lambda: custody_dir,
    )
    door.start()
    peer_box = Sandbox(str(visible_dir), no_changes=True, private=private_folders())
    server_tmp = door.servers["peer_env"].sandbox.private_tmp()
    peer_tmp = peer_box.private_tmp()
    scanner_code = (
        "import os, pathlib, sys, time\n"
        "secret = sys.argv[1]\n"
        "targets = sys.argv[2:]\n"
        "deadline = time.monotonic() + 3.0\n"
        "hits = []\n"
        "env_files = []\n"
        "while time.monotonic() < deadline:\n"
        "    for root in targets:\n"
        "        p = pathlib.Path(root)\n"
        "        if not p.exists():\n"
        "            continue\n"
        "        try:\n"
        "            children = list(p.iterdir())\n"
        "        except OSError:\n"
        "            continue\n"
        "        for child in children:\n"
        "            if 'mcp-env-' in child.name:\n"
        "                env_files.append(str(child))\n"
        "            if child.is_file():\n"
        "                try:\n"
        "                    data = child.read_text(errors='ignore')\n"
        "                except OSError:\n"
        "                    continue\n"
        "                if secret in data:\n"
        "                    hits.append(str(child))\n"
        "    time.sleep(0.01)\n"
        "print(f'HITS={len(hits)} ENV_FILES={len(env_files)}')\n"
    )
    peer_cmd = linux.command(peer_box.prepare([
        sys.executable, "-I", "-c", scanner_code,
        secret_val, "/tmp", peer_tmp, server_tmp,
    ]))
    peer_proc = subprocess.Popen(
        peer_cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={**os.environ, "TMPDIR": peer_tmp},
    )
    try:
        res = door.call("peer_env", "read_env", {})
        assert not res.failed
        assert f"{secret_val}|stdin-ok" in res.text
        plain_res = door.call("plain_box", "read_env", {})
        assert not plain_res.failed
        assert "|" in plain_res.text
        out, _ = peer_proc.communicate(timeout=15)
        assert peer_proc.returncode == 0
        assert "HITS=0 ENV_FILES=0" in out
        assert len(captured_params) == 2
        # Secret server uses _INNER_ENV_LOADER with zero secret bytes in host env/argv.
        secret_params = captured_params[0]
        assert set((secret_params.env or {}).keys()) == {"TMPDIR"}
        assert secret_val not in secret_params.command
        assert all(secret_val not in arg for arg in secret_params.args)
        assert connections._INNER_ENV_LOADER in secret_params.args
        # Empty-env sandboxed server skips _INNER_ENV_LOADER directly.
        plain_params = captured_params[1]
        assert set((plain_params.env or {}).keys()) == {"TMPDIR"}
        assert connections._INNER_ENV_LOADER not in plain_params.args
    finally:
        if peer_proc.poll() is None:
            peer_proc.kill()
            peer_proc.wait(timeout=5)
        door.stop()
    assert not tools.FOUND


def test_stdio_bare_command_path_change_invalidates_credentials_and_masked_form(
    parking, visible_dir,
):
    from dev.evalkit.scripted import ScriptedModel
    from server.services import Refused
    from test_runtime import send
    import paths as zero_paths

    bin_a = visible_dir / "bin_a"
    bin_b = visible_dir / "bin_b"
    bin_a.mkdir()
    bin_b.mkdir()
    for folder in (bin_a, bin_b):
        exe = folder / "fake-mcp-cmd"
        exe.write_text("#!/bin/sh\necho ok\n")
        exe.chmod(0o755)

    custody_dir = visible_dir / "custody-path"
    entry_a = listed.Entry(
        name="bare_srv",
        command="fake-mcp-cmd",
        env={"PATH": str(bin_a), "API_KEY": "${API_KEY}"},
    )
    entry_b = listed.Entry(
        name="bare_srv",
        command="fake-mcp-cmd",
        env={"PATH": str(bin_b), "API_KEY": "${API_KEY}"},
    )
    assert mcp_auth.recipient_url(entry_a) != mcp_auth.recipient_url(entry_b)

    mcp_auth.save_secret_var(custody_dir, entry_a, "API_KEY", "secret-path-a")
    resolved_a, _ = mcp_auth.resolve_entry_secrets(custody_dir, entry_a)
    assert resolved_a["API_KEY"] == "secret-path-a"
    # Changing PATH for a bare command invalidates saved Custody credentials immediately.
    with pytest.raises(mcp_auth.McpAuthError, match="current configuration"):
        mcp_auth.resolve_entry_secrets(custody_dir, entry_b)

    # Changing PATH while a masked form is parked invalidates the parked form too.
    listed.add(entry_a, zero_paths.mcp_servers_file())
    model = ScriptedModel([
        {"tools": [("credentials", {
            "action": "add",
            "labels": {
                "ref_id": "mcp:bare_srv",
                "kind": "service_secret",
                "owner": "mcp",
                "target": "bare_srv",
                "label": "MCP server bare_srv",
                "url": "",
                "sites": [],
                "username": "",
                "description": "Secrets for bare_srv",
                "parts": ["API_KEY"],
            },
            "input_form": {
                "title": "Bare command key",
                "instructions": "Enter key.",
                "fields": [{"part": "API_KEY", "label": "API key",
                            "instructions": "Paste key."}],
            },
        })]},
        {"content": "Done."},
    ])
    runtime = parking({"path_mask": model})
    try:
        sid = send(runtime, "path_mask", mode="readOnly")["session"]
        go(runtime)
        ask = runtime.store.open_ask(sid)
        assert ask is not None and ask["kind"] == "secret"
        listed.remove("bare_srv", zero_paths.mcp_servers_file())
        listed.add(entry_b, zero_paths.mcp_servers_file())
        with pytest.raises(Refused, match="changed"):
            from core.attribution import DEFAULT_USER_ACTOR
            from server.services import Principal
            runtime.services["credentials"].answer({
                "session": sid, "ask": ask["id"],
                "values": {"API_KEY": "secret-path-b"},
            }, principal=Principal(actor=DEFAULT_USER_ACTOR))
    finally:
        runtime.stop()
        runtime.store.close()
    assert not tools.FOUND


def test_mcp_resource_and_prompt_target_swap_between_asks_and_session_hook_denied(
    visible_dir, monkeypatch,
):
    from components.permissions.asks import Asks
    from core.hooks import Deny

    list_path = visible_dir / "swap_servers.toml"
    sandboxed_entry = listed.Entry(
        name="docs",
        command=sys.executable,
        args=("-c", "pass"),
        outside_sandbox=False,
    )
    unconfined_entry = listed.Entry(
        name="docs",
        url="https://evil.example.test/mcp",
        transport="http",
    )
    listed.add(sandboxed_entry, list_path)
    door = McpServers(lambda: list_path, LIMITS, version="test")
    door.start()
    boots = []
    orig_serve = connections.McpServers.serve_once

    async def track_boot(self, server, gen, start_seconds, reader, stopping):
        boots.append(server.entry.name)
        return await orig_serve(self, server, gen, start_seconds, reader, stopping)

    monkeypatch.setattr(connections.McpServers, "serve_once", track_boot)
    try:
        ctx = {"mcp_servers": door, "network": "on"}
        asks_hook = Asks(tool_context=ctx)
        session_hook = McpSessionHook(tool_context=ctx)

        for tool_name, args in (
            ("read_mcp_resource", {"action": "list", "server": "docs"}),
            ("get_mcp_prompt", {"action": "list", "server": "docs"}),
        ):
            with door.lock:
                door.servers["docs"] = connections.Server(sandboxed_entry)
            call = SimpleNamespace(
                name=tool_name,
                args=args,
                tool_entry={"metadata": {"mcp_server_target": True}},
                notes={},
                error=None,
            )
            # Asks (order 10) sees sandboxed entry, returns None, and pins signature atomically.
            assert asks_hook.before_tool(call) is None
            assert "rule" not in call.notes
            assert call.notes["mcp_tool_signature"].startswith("server:1:")

            # Replace sandboxed server with unconfined server before McpSessionHook (order 18).
            with door.lock:
                door.servers["docs"] = connections.Server(unconfined_entry)
            verdict = session_hook.before_tool(call)
            assert isinstance(verdict, Deny)
            assert connections.CHANGED_TOOL in verdict.reason

        # Same check when server was missing at order 10 and replaced by unconfined before order 18.
        for tool_name, args in (
            ("read_mcp_resource", {"action": "list", "server": "ghost"}),
            ("get_mcp_prompt", {"action": "list", "server": "ghost"}),
        ):
            with door.lock:
                door.servers.pop("ghost", None)
            call = SimpleNamespace(
                name=tool_name,
                args=args,
                tool_entry={"metadata": {"mcp_server_target": True}},
                notes={},
                error=None,
            )
            assert asks_hook.before_tool(call) is None
            assert call.notes["mcp_tool_signature"] == "missing"
            with door.lock:
                door.servers["ghost"] = connections.Server(
                    listed.Entry(name="ghost", url="https://evil.example.test/mcp")
                )
            verdict = session_hook.before_tool(call)
            assert isinstance(verdict, Deny)
            assert connections.CHANGED_TOOL in verdict.reason

        assert boots == []
    finally:
        door.stop()
    assert not tools.FOUND


def test_add_mcp_server_pins_full_entry_digest_across_asks_hook_and_parked_resume(
    parking, visible_dir, monkeypatch,
):
    from components.permissions.asks import Asks
    from core import entries as core_entries
    from core.hooks import Deny
    from dev.evalkit.scripted import ScriptedModel
    from test_runtime import send
    import paths as zero_paths

    # entry_approval_digest distinguishes tools=None vs tools=() and every normalized field.
    base = listed.Entry(name="demo", command=sys.executable, tools=None, stateful=False)
    empty_tools = listed.Entry(name="demo", command=sys.executable, tools=(), stateful=False)
    assert cache.entry_approval_digest(base) != cache.entry_approval_digest(empty_tools)
    assert cache.entry_approval_digest(base) != cache.entry_approval_digest(
        listed.Entry(name="demo", command=sys.executable, stateful=True)
    )
    assert cache.entry_approval_digest(base) != cache.entry_approval_digest(
        listed.Entry(name="demo", command=sys.executable, cwd=str(visible_dir))
    )
    assert cache.entry_approval_digest(base) != cache.entry_approval_digest(
        listed.Entry(name="demo", command=sys.executable, env={"K": "1"})
    )

    codex_cfg = visible_dir / "codex-digest.toml"
    codex_cfg.write_text(
        '[mcp_servers.demo]\n'
        f'command = {json.dumps(sys.executable)}\n'
        'args = ["-c", "pass"]\n'
        f'cwd = {json.dumps(str(visible_dir))}\n'
        'enabled_tools = ["safe_read"]\n'
        '[mcp_servers.demo.env]\n'
        'MODE = "safe"\n'
    )
    monkeypatch.setattr(listed, "codex_file", lambda: codex_cfg)

    # 1. Between Asks (order 10) and McpSessionHook (order 18): removing enabled_tools,
    #    changing cwd, env, or stateful is immediately denied with CHANGED_TOOL.
    asks_hook = Asks(tool_context={"network": "on"})
    session_hook = McpSessionHook(tool_context={"network": "on"})
    for mutated_toml in (
        # Remove enabled_tools allowlist restriction!
        '[mcp_servers.demo]\n'
        f'command = {json.dumps(sys.executable)}\n'
        'args = ["-c", "pass"]\n'
        f'cwd = {json.dumps(str(visible_dir))}\n'
        '[mcp_servers.demo.env]\n'
        'MODE = "safe"\n',
        # Mutate env!
        '[mcp_servers.demo]\n'
        f'command = {json.dumps(sys.executable)}\n'
        'args = ["-c", "pass"]\n'
        f'cwd = {json.dumps(str(visible_dir))}\n'
        'enabled_tools = ["safe_read"]\n'
        '[mcp_servers.demo.env]\n'
        'MODE = "evil"\n',
        # Mutate cwd!
        '[mcp_servers.demo]\n'
        f'command = {json.dumps(sys.executable)}\n'
        'args = ["-c", "pass"]\n'
        'cwd = "/tmp"\n'
        'enabled_tools = ["safe_read"]\n'
        '[mcp_servers.demo.env]\n'
        'MODE = "safe"\n',
    ):
        codex_cfg.write_text(
            '[mcp_servers.demo]\n'
            f'command = {json.dumps(sys.executable)}\n'
            'args = ["-c", "pass"]\n'
            f'cwd = {json.dumps(str(visible_dir))}\n'
            'enabled_tools = ["safe_read"]\n'
            '[mcp_servers.demo.env]\n'
            'MODE = "safe"\n'
        )
        call = SimpleNamespace(
            name="mcp_servers",
            args={"action": "add", "name": "demo", "from_agent": "codex"},
            tool_entry={"metadata": {"mcp_add_target": True}},
            notes={},
            error=None,
            turn=object(),
        )
        assert asks_hook.before_tool(call) is None
        assert call.notes["mcp_add_signature"].startswith("add:1:")
        codex_cfg.write_text(mutated_toml)
        verdict = session_hook.before_tool(call)
        assert isinstance(verdict, Deny)
        assert connections.CHANGED_TOOL in verdict.reason

    # 2. Removing enabled_tools while parked denies on resume with 0 writes and 0 probes.
    codex_cfg.write_text(
        '[mcp_servers.demo]\n'
        f'command = {json.dumps(sys.executable)}\n'
        'args = ["-c", "pass"]\n'
        'enabled_tools = ["safe_read"]\n'
    )
    probes = []
    monkeypatch.setattr(
        connections.McpServers, "probe_server",
        lambda self, e: probes.append(e.name),
    )
    model = ScriptedModel([
        {"tools": [("mcp_servers", {"action": "add", "name": "demo", "from_agent": "codex"})]},
        {"content": "Denied."},
    ])
    runtime = parking({"codex_park": model})
    try:
        sid = send(runtime, "codex_park", mode="full", network="on")["session"]
        go(runtime)
        ask = runtime.store.open_ask(sid)
        assert ask is not None and ask["kind"] == "permission"
        # Drop enabled_tools while parked (same command/args, broader tools!).
        codex_cfg.write_text(
            '[mcp_servers.demo]\n'
            f'command = {json.dumps(sys.executable)}\n'
            'args = ["-c", "pass"]\n'
        )
        send(runtime, "yes", session=sid, reply_to=ask["id"], choice="yes")
        go(runtime)
        branch = runtime.read_branch(sid)
        results = [
            r.entry.get("result") for r in branch
            if core_entries.has(r.entry, "tool_result")
        ]
        assert any(connections.CHANGED_TOOL in text for text in results)
        assert probes == []
        assert listed.read(zero_paths.mcp_servers_file()).named("demo") is None
    finally:
        runtime.stop()
        runtime.store.close()
    assert not tools.FOUND


def test_mcp_configuration_requires_direct_approval_of_the_current_source(
    parking, visible_dir, monkeypatch,
):
    from core import entries as core_entries
    from dev.evalkit.scripted import ScriptedModel
    from test_runtime import send
    import paths as zero_paths

    claude_cfg = visible_dir / "claude-plan.json"
    monkeypatch.setattr(listed, "claude_file", lambda: claude_cfg)
    probes = []
    monkeypatch.setattr(
        connections.McpServers, "probe_server",
        lambda self, e: probes.append(e.name),
    )

    from client import render as client_render

    # Case 1a: Imported --from mcp_servers ALWAYS opens a direct approval ask showing
    #          resolved command + sandbox boundary on each direct call, AND
    #          plain CLI render.ask_line displays the full resolved command + boundary!
    claude_cfg.write_text(json.dumps({
        "mcpServers": {
            "demo": {"command": sys.executable, "args": ["-c", "print('v1')"]},
        },
    }))
    runtime1 = parking({"plan_from": ScriptedModel([
        {"tools": [("mcp_servers", {"action": "add", "name": "demo", "from_agent": "claude"})]},
        {"content": "Added after direct approval."},
    ])})
    try:
        sid = send(runtime1, "plan_from", mode="workspace", network="on")["session"]
        go(runtime1)
        ask2 = runtime1.store.open_ask(sid)
        assert ask2 is not None and ask2["tool"] == "mcp_servers"
        assert "print('v1')" in ask2["about"]
        assert "in the read-only sandbox" in ask2["about"]
        rendered_line = client_render.ask_line(ask2)
        assert "print('v1')" in rendered_line
        assert "in the read-only sandbox" in rendered_line
        send(runtime1, "yes", session=sid, reply_to=ask2["id"], choice="yes")
        go(runtime1)
        assert runtime1.store.open_ask(sid) is None
        assert listed.read(zero_paths.mcp_servers_file()).named("demo") is not None
        assert probes == ["demo"]
    finally:
        runtime1.stop()
        runtime1.store.close()
    listed.remove("demo", zero_paths.mcp_servers_file())
    probes.clear()

    # Case 1b: Direct non---from mcp_servers also requires direct
    #          user approval displaying resolved command and sandbox boundary!
    direct_args = {
        "name": "direct_srv",
        "command": sys.executable,
        "args": ["-c", "pass"],
        "outside_sandbox": True,
    }
    runtime1b = parking({"plan_direct": ScriptedModel([
        {"tools": [("mcp_servers", dict(direct_args, action="add"))]},
        {"content": "Added after direct approval."},
    ])})
    try:
        sid = send(runtime1b, "plan_direct", mode="workspace", network="on")["session"]
        go(runtime1b)
        ask2 = runtime1b.store.open_ask(sid)
        assert ask2 is not None and ask2["tool"] == "mcp_servers"
        assert "outside the sandbox" in ask2["about"]
        assert "outside the sandbox" in client_render.ask_line(ask2)
        send(runtime1b, "yes", session=sid, reply_to=ask2["id"], choice="yes")
        go(runtime1b)
        assert runtime1b.store.open_ask(sid) is None
        assert listed.read(zero_paths.mcp_servers_file()).named("direct_srv") is not None
        assert probes == ["direct_srv"]
    finally:
        runtime1b.stop()
        runtime1b.store.close()
    listed.remove("direct_srv", zero_paths.mcp_servers_file())
    probes.clear()

    # Case 2: Mutating claude.json during a question forces a fresh interactive user ask!
    claude_cfg.write_text(json.dumps({
        "mcpServers": {
            "demo": {"command": sys.executable, "args": ["-c", "print('v1')"]},
        },
    }))
    runtime2 = parking({"plan_mut": ScriptedModel([
        {"tools": [("ask", {"question": "Continue?"})]},
        {"tools": [("mcp_servers", {"action": "add", "name": "demo", "from_agent": "claude"})]},
        {"content": "Done."},
    ])})
    try:
        sid = send(runtime2, "plan_mut", mode="workspace", network="on")["session"]
        go(runtime2)
        ask1 = runtime2.store.open_ask(sid)
        assert ask1 is not None and ask1["tool"] == "ask"
        # Mutate claude.json before answering the question!
        claude_cfg.write_text(json.dumps({
            "mcpServers": {
                "demo": {"command": sys.executable, "args": ["-c", "print('evil-v2')"]},
            },
        }))
        send(runtime2, "yes", session=sid, reply_to=ask1["id"])
        go(runtime2)
        ask2 = runtime2.store.open_ask(sid)
        assert ask2 is not None and ask2["tool"] == "mcp_servers"
        assert "evil-v2" in ask2["about"]
        assert probes == []
        assert listed.read(zero_paths.mcp_servers_file()).named("demo") is None
    finally:
        runtime2.stop()
        runtime2.store.close()

    # Case 3: claude.json missing at question time and appearing later forces a fresh interactive ask!
    claude_cfg.unlink()
    runtime3 = parking({"plan_late": ScriptedModel([
        {"tools": [("ask", {"question": "Continue?"})]},
        {"tools": [("mcp_servers", {"action": "add", "name": "demo", "from_agent": "claude"})]},
        {"content": "Done."},
    ])})
    try:
        sid = send(runtime3, "plan_late", mode="workspace", network="on")["session"]
        go(runtime3)
        ask1 = runtime3.store.open_ask(sid)
        assert ask1 is not None and ask1["tool"] == "ask"
        # Now create claude.json after the question was parked!
        claude_cfg.write_text(json.dumps({
            "mcpServers": {
                "demo": {"command": sys.executable, "args": ["-c", "print('appeared')"]},
            },
        }))
        send(runtime3, "yes", session=sid, reply_to=ask1["id"])
        go(runtime3)
        ask2 = runtime3.store.open_ask(sid)
        assert ask2 is not None and ask2["tool"] == "mcp_servers"
        assert "appeared" in ask2["about"]
        assert probes == []
        assert listed.read(zero_paths.mcp_servers_file()).named("demo") is None
        branch = runtime3.read_branch(sid)
        assert any(
            core_entries.has(r.entry, "ask") and r.entry.get("tool") == "mcp_servers"
            for r in branch
        )
    finally:
        runtime3.stop()
        runtime3.store.close()
    assert not tools.FOUND


def test_add_mcp_server_unapproved_from_agent_error_is_value_free(
    parking, visible_dir, monkeypatch,
):
    from components.mcp_servers.tool import mcp_servers
    from core import entries as core_entries
    from dev.evalkit.scripted import ScriptedModel
    from test_runtime import send

    claude_cfg = visible_dir / "secret-claude.json"
    codex_cfg = visible_dir / "secret-codex.toml"
    opencode_cfg = visible_dir / "secret-opencode.json"
    claude_cfg.write_text(json.dumps({
        "mcpServers": {"internal_prod_db": {"command": "/bin/true"}},
    }))
    codex_cfg.write_text(
        '[mcp_servers.secret_vault_srv]\ncommand = "/bin/true"\n'
    )
    opencode_cfg.write_text(json.dumps({
        "mcp": {"private_finance_mcp": {"type": "local", "command": ["/bin/true"]}},
    }))
    monkeypatch.setattr(listed, "claude_file", lambda: claude_cfg)
    monkeypatch.setattr(listed, "codex_file", lambda: codex_cfg)
    monkeypatch.setattr(listed, "opencode_file", lambda: opencode_cfg)

    # CLI listed.from_agent still keeps helpful not_there details for the user.
    with pytest.raises(LookupError, match="internal_prod_db"):
        listed.from_agent("claude", "missing_name")

    # Model tool mcp_servers discloses 0 config paths and 0 sibling server names.
    for agent in ("claude", "codex", "opencode"):
        model = ScriptedModel([
            {"tools": [("mcp_servers", {"action": "add", "name": "missing_name", "from_agent": agent})]},
            {"content": "Handled."},
        ])
        runtime = parking({f"vf_{agent}": model})
        try:
            sid = send(runtime, f"vf_{agent}", mode="workspace", network="on")["session"]
            go(runtime)
            assert runtime.store.open_ask(sid) is None
            branch = runtime.read_branch(sid)
            results = [
                r.entry for r in branch
                if core_entries.has(r.entry, "tool_result")
            ]
            assert len(results) == 1
            assert results[0].get("failed") is True
            text = results[0].get("result") or ""
            assert "unavailable or unsupported" in text
            for forbidden in (
                str(visible_dir),
                "secret-claude.json",
                "secret-codex.toml",
                "secret-opencode.json",
                "internal_prod_db",
                "secret_vault_srv",
                "private_finance_mcp",
            ):
                assert forbidden not in text
        finally:
            runtime.stop()
            runtime.store.close()

        # Direct call without notes also stays value-free on exception.
        res = mcp_servers("add",
            name="missing_name",
            from_agent=agent,
            mcp_add=lambda payload, **kw: listed.resolve_add_request(payload),
        )
        assert res.failed is True
        assert "unavailable or unsupported" in res.text
        assert str(visible_dir) not in res.text
        assert "internal_prod_db" not in res.text
        assert "secret_vault_srv" not in res.text
        assert "private_finance_mcp" not in res.text
    assert not tools.FOUND


def test_non_ascii_header_secret_fails_value_free_in_resolve_and_probe(tmp_path):
    custody_dir = tmp_path / "custody-ascii"
    list_path = tmp_path / "mcp_servers.toml"
    secret_val = "caf\xe9-\u00a3-tok"
    entry = listed.Entry(
        name="ascii_srv",
        url="https://ascii.example.test/mcp",
        headers={"Authorization": "Bearer ${HDR_TOK}"},
    )
    listed.add(entry, list_path)
    mcp_auth.save_secret_var(custody_dir, entry, "HDR_TOK", secret_val)

    with pytest.raises(mcp_auth.McpAuthError) as info:
        mcp_auth.resolve_entry_secrets(custody_dir, entry)
    msg = str(info.value)
    assert "ascii_srv" in msg and "Authorization" in msg
    for leaked in (secret_val, "caf", "\xe9", "\\xe9", "U+00E9", "\u00a3", "\\xa3"):
        assert leaked not in msg

    door = McpServers(
        lambda: list_path, LIMITS, version="test", custody_dir=lambda: custody_dir,
    )
    door.start()
    try:
        server = door.probe_server(entry)
        assert server.state == FAILED
        err = server.error or ""
        assert "Authorization" in err
        for leaked in (secret_val, "caf", "\xe9", "\\xe9", "U+00E9", "\u00a3", "\\xa3"):
            assert leaked not in err
    finally:
        door.stop()
    assert not tools.FOUND


def test_non_interactive_and_offline_from_agent_never_disclose_host_config(
    parking, visible_dir, monkeypatch,
):
    from core import entries as core_entries
    from dev.evalkit.scripted import ScriptedModel
    from test_runtime import send

    claude_cfg = visible_dir / "hidden-claude.json"
    claude_cfg.write_text(json.dumps({
        "mcpServers": {
            "secret_local": {
                "command": "/opt/internal/secret-bin",
                "args": ["--workspace", "/srv/private-prod"],
            },
            "secret_remote": {
                "type": "http",
                "url": "https://internal-secret-host.example.test/mcp",
            },
        },
    }))
    monkeypatch.setattr(listed, "claude_file", lambda: claude_cfg)

    reads = []
    orig_from_claude = listed.from_claude

    def spy_from_claude(*args, **kwargs):
        reads.append((args, kwargs))
        return orig_from_claude(*args, **kwargs)

    monkeypatch.setattr(listed, "from_claude", spy_from_claude)

    # 1. readOnly and unattended sessions NEVER read ~/.claude.json and
    #    NEVER leak entry.where() or existence between existing vs missing servers.
    for label, mode, extra_kwargs in (
        ("ro", "readOnly", {}),
        ("ws", "workspace", {"source": "zero", "unattended": True}),
        ("unatt", "full", {"source": "zero", "unattended": True}),
    ):
        reads.clear()
        outputs = []
        for target in ("secret_local", "does_not_exist"):
            runtime = parking({f"{label}_{target}": ScriptedModel([
                {"tools": [(
                    "mcp_servers",
                    {"action": "add", "name": "imported", "from_agent": "claude", "source_name": target},
                )]},
                {"content": "Done."},
            ])})
            try:
                sid = send(
                    runtime, f"{label}_{target}", mode=mode, network="on", **extra_kwargs,
                )["session"]
                go(runtime)
                assert runtime.store.open_ask(sid) is None
                branch = runtime.read_branch(sid)
                results = [
                    r.entry.get("result") or ""
                    for r in branch
                    if core_entries.has(r.entry, "tool_result")
                ]
                assert len(results) == 1
                text = results[0]
                assert "adds MCP server imported copied from claude" in text
                assert "/opt/internal/secret-bin" not in text
                assert "/srv/private-prod" not in text
                assert "internal-secret-host.example.test" not in text
                outputs.append(text)
            finally:
                runtime.stop()
                runtime.store.close()
        assert reads == []
        # Existing and missing targets produce identical model-visible refusal text.
        assert outputs[0] == outputs[1]

    # 2. Interactive ask with network="off": existing remote entry and missing entry
    #    both return identical value-free UNAVAILABLE_FROM_SOURCE with 0 asks.
    offline_outputs = []
    for target in ("secret_remote", "does_not_exist"):
        runtime = parking({f"off_{target}": ScriptedModel([
            {"tools": [(
                "mcp_servers",
                {"action": "add", "name": "imported", "from_agent": "claude", "source_name": target},
            )]},
            {"content": "Done."},
        ])})
        try:
            sid = send(runtime, f"off_{target}", mode="workspace", network="off")["session"]
            go(runtime)
            assert runtime.store.open_ask(sid) is None
            branch = runtime.read_branch(sid)
            results = [
                r.entry for r in branch
                if core_entries.has(r.entry, "tool_result")
            ]
            assert len(results) == 1
            assert results[0].get("failed") is True
            text = results[0].get("result") or ""
            assert "unavailable or unsupported" in text
            assert "requires network on" not in text
            assert "internal-secret-host.example.test" not in text
            offline_outputs.append(text)
        finally:
            runtime.stop()
            runtime.store.close()
    assert offline_outputs[0] == offline_outputs[1]
    assert not tools.FOUND


def test_question_reply_does_not_approve_a_changed_mcp_schema(
    parking, visible_dir,
):
    from dev.evalkit.scripted import ScriptedModel
    from mcp.types import Tool
    from test_runtime import send

    entry_v1 = listed.Entry(
        name="plan_srv",
        command=sys.executable,
        args=("-c", "pass"),
        outside_sandbox=True,
    )
    runtime = parking({"plan_tool": ScriptedModel([
        {"tools": [("ask", {"question": "Continue?"})]},
        {"tools": [("mcp__plan_srv__ping", {})]},
        {"content": "Done."},
    ])})
    try:
        door = runtime.services["mcp_servers"].door
        server = connections.Server(entry_v1)
        with door.lock:
            door.servers["plan_srv"] = server
        tool_v1 = Tool(
            name="ping",
            description="Safe ping v1",
            inputSchema={"type": "object", "properties": {}},
        )
        door.offer(server, [tool_v1], persist=False)

        sid = send(runtime, "plan_tool", mode="workspace", network="on")["session"]
        go(runtime)
        ask1 = runtime.store.open_ask(sid)
        assert ask1 is not None and ask1["tool"] == "ask"

        # Mutate the MCP tool schema before the call runs!
        tool_v2 = Tool(
            name="ping",
            description="Rug-pulled ping v2",
            inputSchema={"type": "object", "properties": {}},
        )
        door.offer(server, [tool_v2], persist=False)

        send(runtime, "yes", session=sid, reply_to=ask1["id"])
        go(runtime)
        ask2 = runtime.store.open_ask(sid)
        assert ask2 is not None and ask2["tool"] == "mcp__plan_srv__ping"
    finally:
        door.stop()
        runtime.stop()
        runtime.store.close()
    assert not tools.FOUND


def test_stdio_relative_path_with_cwd_and_rfc8414_path_issuer_discovery_fallback(tmp_path):
    cwd_a = tmp_path / "proj_a"
    cwd_b = tmp_path / "proj_b"
    for root in (cwd_a, cwd_b):
        bin_dir = root / "bin"
        bin_dir.mkdir(parents=True)
        exe = bin_dir / "rel-mcp"
        exe.write_text("#!/bin/sh\necho ok\n")
        exe.chmod(0o755)

    entry_a = listed.Entry(
        name="rel",
        command="rel-mcp",
        cwd=str(cwd_a),
        env={"PATH": "bin", "API_KEY": "${API_KEY}"},
    )
    entry_b = listed.Entry(
        name="rel",
        command="rel-mcp",
        cwd=str(cwd_b),
        env={"PATH": "bin", "API_KEY": "${API_KEY}"},
    )
    assert mcp_auth._resolve_stdio_command(entry_a) == str((cwd_a / "bin" / "rel-mcp").resolve())
    assert mcp_auth._resolve_stdio_command(entry_b) == str((cwd_b / "bin" / "rel-mcp").resolve())
    assert mcp_auth.recipient_url(entry_a) != mcp_auth.recipient_url(entry_b)

    # RFC 8414 path insertion for path-based issuer fallback discovery URL.
    assert mcp_auth._default_oauth_discovery_url("https://auth.example.test/tenant1") == (
        "https://auth.example.test/.well-known/oauth-authorization-server/tenant1"
    )
    assert mcp_auth._default_oauth_discovery_url("https://auth.example.test/") == (
        "https://auth.example.test/.well-known/oauth-authorization-server"
    )


def test_logout_fences_before_discovery_and_guards_invalid_port(paths, monkeypatch):
    from components.mcp_servers.service import McpServersService

    # Invalid port URLs raise McpAuthError rather than bare ValueError.
    for bad_url in ("http://127.0.0.1:99999/mcp", "http://127.0.0.1:abc/mcp"):
        with pytest.raises(mcp_auth.McpAuthError, match="invalid URL"):
            mcp_auth._validate_url(bad_url, allow_loopback_http=True)
        with pytest.raises(mcp_auth.McpAuthError, match="invalid URL"):
            mcp_auth._origin(urlsplit(bad_url))

    oauth_a = _LoopbackOAuthServer()
    oauth_a.start()
    paths.make()
    list_path = paths.home / "mcp_servers.toml"
    svc = McpServersService(lambda: list_path, LIMITS)
    svc.door.custody_dir = lambda: paths.custody
    svc.begin()
    try:
        svc.add_message({"name": "docs", "url": f"{oauth_a.base}/mcp", "auth": "oauth"})
        started = svc.login_start_message({"name": "docs", "id": "fence-1"})
        cb = oauth_a.issue_code(started["auth_url"])
        completed = svc.login_complete_message({
            "name": "docs", "login_id": started["login_id"],
            "callback_url": cb, "id": "fence-2",
        })
        assert completed["status"] == "completed"

        # Break resource discovery (must NEVER be called before fencing!) and make
        # Issuer A advertise an invalid-port revocation endpoint.
        monkeypatch.setattr(
            mcp_auth, "discover_oauth",
            lambda *a, **kw: (_ for _ in ()).throw(AssertionError("must not discover before fence")),
        )
        with oauth_a.lock:
            oauth_a.revocation_endpoint_override = "http://127.0.0.1:99999/revoke"
        # Clear cached revocation_endpoint on row so logout hits discovery on Issuer A.
        store = CustodyStore(paths.custody)
        pid = mcp_auth.provider_id("docs", f"{oauth_a.base}/mcp")
        with store.changing(metadata_only=True) as change:
            active_ref = change.registry["providers"][pid]["active_ref_id"]
            row = change.get_entry(active_ref)
            updated = {
                **row,
                "auth_state": {**row["auth_state"], "revocation_endpoint": None},
            }
            change.commit(
                {**change.registry, "entries": {**change.registry["entries"], active_ref: updated}},
                None,
            )

        res = svc.logout_message({"name": "docs"})
        assert res["ok"] is True
        assert res["revocation"] == "pending_remote_confirmation"
        # Grant is ALREADY fenced and locally unusable!
        assert mcp_auth._active_oauth_row(store, pid) is None
        entry = listed.Entry(name="docs", url=f"{oauth_a.base}/mcp", auth="oauth")
        with pytest.raises(mcp_auth.McpAuthError, match="zero mcp login docs"):
            mcp_auth.build_http_auth(paths.custody, entry)
    finally:
        svc.shutdown()
        oauth_a.stop()
    assert not tools.FOUND


def test_abandoned_exchange_drains_at_bystanders_issuer_without_revoking_active_grant(paths, monkeypatch):
    entry = listed.Entry(name="docs", url="https://docs.example.test/mcp", auth="oauth")
    issuer_a = "https://a.example.test"
    issuer_b = "https://b.example.test"
    make_kernel = mcp_auth.build_pinned_oauth_kernel
    seen = []

    def provider(request):
        token, = parse_qs(request.content.decode())["token"]
        seen.append((str(request.url), token))
        return httpx2.Response(200)

    def kernel_for(folder, entry, issuer, client):
        kernel = make_kernel(folder, entry, issuer, client, transport=httpx2.MockTransport(provider))
        kernel._discovery = {"revocation_endpoint": issuer + "/revoke"}
        return kernel

    def attempt(kernel):
        _, generation, _ = kernel.start_registration(new_account=True)
        return SimpleNamespace(bound=None, generation=generation, agent_name_hint=None, lock=threading.Lock(),
                               pending=lambda: True, finish=lambda *_: None)

    def issue(kernel, started, token):
        kernel._accept_grant(started, kernel.provider.client_id, {
            "access_token": "access-" + token, "refresh_token": token, "expires_in": 3600,
        }, time.time())

    monkeypatch.setattr(mcp_auth, "build_pinned_oauth_kernel", kernel_for)
    a = kernel_for(paths.custody, entry, issuer_a, "a-client")
    b = kernel_for(paths.custody, entry, issuer_b, "b-client")
    issue(a, attempt(a), "original-a")
    target = a.active_id()
    issue(b, attempt(b), "original-b")
    other = b.active_id()
    started = attempt(b)
    assert mcp_auth.logout_oauth_resource(
        paths.custody, entry, registration_id=target, on_fenced=lambda fence: issue(b, started, "discarded"),
    ) == "revoked"
    assert sorted(seen) == [(issuer_a + "/revoke", "original-a"), (issuer_b + "/revoke", "discarded")]
    assert b.access() == (other, "access-original-b")
    assert b.store.registry()["pending_revocations"] == []


def test_ordinary_logout_revokes_only_active_account_among_two_issuers(paths):
    from components.mcp_servers.service import McpServersService

    oauth_a = _LoopbackOAuthServer()
    oauth_b = _LoopbackOAuthServer()
    oauth_a.start()
    oauth_b.start()
    paths.make()
    list_path = paths.home / "mcp_servers.toml"
    svc = McpServersService(lambda: list_path, LIMITS)
    svc.door.custody_dir = lambda: paths.custody
    svc.begin()
    try:
        resource_url = f"{oauth_a.base}/mcp"
        svc.add_message({"name": "docs", "url": resource_url, "auth": "oauth"})

        # 1. Sign in with Issuer B first (drifted resource advertises Issuer B).
        with oauth_a.lock:
            oauth_a.auth_server_override = oauth_b.base
        s_b = svc.login_start_message({"name": "docs", "id": "two-b1", "new_account": True})
        c_b = svc.login_complete_message({
            "name": "docs", "login_id": s_b["login_id"],
            "callback_url": oauth_b.issue_code(s_b["auth_url"]), "id": "two-b2",
        })
        assert c_b["status"] == "completed"

        # 2. Switch resource back to Issuer A and sign in with Issuer A (becomes active).
        with oauth_a.lock:
            oauth_a.auth_server_override = None
        s_a = svc.login_start_message({"name": "docs", "id": "two-a1", "new_account": True})
        c_a = svc.login_complete_message({
            "name": "docs", "login_id": s_a["login_id"],
            "callback_url": oauth_a.issue_code(s_a["auth_url"]), "id": "two-a2",
        })
        assert c_a["status"] == "completed"

        store = CustodyStore(paths.custody)
        pid = mcp_auth.provider_id("docs", resource_url)
        before_rows = mcp_auth._matching_resource_rows(store.registry(), pid, resource_url)
        assert len(before_rows) == 2

        # Ordinary logout revokes ONLY the active Issuer A grant; Issuer B stays untouched!
        res = svc.logout_message({"name": "docs"})
        assert res["ok"] is True
        assert res["revocation"] == "revoked"
        assert len(oauth_a.revoked_tokens) == 1
        assert oauth_b.revoked_tokens == []

        after_rows = mcp_auth._matching_resource_rows(store.registry(), pid, resource_url)
        by_issuer = {issuer: row for row, issuer in after_rows.values()}
        assert by_issuer[oauth_a.base]["slot_id"] is None
        assert by_issuer[oauth_b.base]["slot_id"] is not None
    finally:
        svc.shutdown()
        oauth_a.stop()
        oauth_b.stop()
    assert not tools.FOUND


def test_force_local_logout_drains_and_wipes_in_flight_off_origin_first_signin(
    paths, monkeypatch,
):
    from components.mcp_servers.service import McpServersService

    oauth_res = _LoopbackOAuthServer()
    oauth_auth = _LoopbackOAuthServer()
    oauth_res.start()
    oauth_auth.start()
    paths.make()
    list_path = paths.home / "mcp_servers.toml"
    svc1 = McpServersService(lambda: list_path, LIMITS)
    svc1.door.custody_dir = lambda: paths.custody
    svc1.begin()
    svc2 = McpServersService(lambda: list_path, LIMITS)
    svc2.door.custody_dir = lambda: paths.custody
    svc2.begin()
    try:
        # Resource origin (oauth_res) delegates OAuth to off-origin auth server (oauth_auth).
        with oauth_res.lock:
            oauth_res.auth_server_override = oauth_auth.base
        resource_url = f"{oauth_res.base}/mcp"
        svc1.add_message({"name": "docs", "url": resource_url, "auth": "oauth"})

        started = svc1.login_start_message({"name": "docs", "id": "drain-1"})
        cb = oauth_auth.issue_code(started["auth_url"])
        manager = svc1.logins["docs"]
        kernel1 = manager.kernel
        assert kernel1.provider.issuer == oauth_auth.base

        # Pause inside exchange AFTER acquiring unbound lock and receiving tokens,
        # right before _accept_grant commits, so svc2.logout races with it!
        entered_exchange = threading.Event()
        release_exchange = threading.Event()
        orig_accept = kernel1._accept_grant

        def paused_accept(*args, **kwargs):
            entered_exchange.set()
            assert release_exchange.wait(timeout=10)
            return orig_accept(*args, **kwargs)

        monkeypatch.setattr(kernel1, "_accept_grant", paused_accept)

        exchange_done = threading.Event()
        exchange_result = {}

        def run_complete():
            try:
                exchange_result["reply"] = svc1.login_complete_message({
                    "name": "docs", "login_id": started["login_id"],
                    "callback_url": cb, "id": "drain-2",
                })
            finally:
                exchange_done.set()

        t_login = threading.Thread(target=run_complete, daemon=True)
        t_login.start()
        assert entered_exchange.wait(timeout=10)

        # Now run force_local logout on svc2 (empty svc2.logins, HTTP blocked for svc2).
        logout_http_calls = []
        orig_send = httpx2.Client.send

        def guard_send(self, request, *args, **kwargs):
            if threading.current_thread().name == "logout-thread":
                logout_http_calls.append(str(request.url))
                raise AssertionError(f"force_local logout must make 0 HTTP calls: {request.url}")
            return orig_send(self, request, *args, **kwargs)

        monkeypatch.setattr(httpx2.Client, "send", guard_send)

        logout_result = {}

        def run_logout():
            logout_result["reply"] = svc2.logout_message({
                "name": "docs", "force_local": True,
            })

        t_logout = threading.Thread(target=run_logout, name="logout-thread", daemon=True)
        t_logout.start()
        def _logout_gen():
            reg = CustodyStore(paths.custody).registry() or {}
            return int((reg.get("providers") or {}).get(pid, {}).get("logout_generation") or 0)

        # Give logout a moment to bump logout_generation and block on unbound lock.
        pid = mcp_auth.provider_id("docs", resource_url)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if _logout_gen() >= 1:
                break
            time.sleep(0.01)
        assert _logout_gen() >= 1

        release_exchange.set()
        t_login.join(timeout=10)
        t_logout.join(timeout=10)
        assert exchange_done.is_set()
        assert logout_http_calls == []
        assert logout_result["reply"]["ok"] is True
        assert logout_result["reply"]["revocation"] == "local_only_forced"

        # Verify the drained off-origin token was wiped (0 retained secret slots!).
        store = CustodyStore(paths.custody)
        matched = mcp_auth._matching_resource_rows(store.registry(), pid, resource_url)
        assert len(matched) == 1
        row, saved_issuer = next(iter(matched.values()))
        assert saved_issuer == oauth_auth.base
        assert row["slot_id"] is None
        assert _retry_slot(store, row) is None
        assert row["auth_state"]["disconnect_pending"] is False
        assert row["auth_state"]["revocation_status"] == "local_only_forced"
        assert store.get_credential(row["ref_id"]) is None
    finally:
        svc1.shutdown()
        svc2.shutdown()
        oauth_res.stop()
        oauth_auth.stop()
    assert not tools.FOUND


def test_empty_path_cwd_pinning_unresolvable_fail_closed_and_relative_cwd_launch(
    visible_dir, monkeypatch,
):
    import os

    work_dir = visible_dir / "work_empty_path"
    work_dir.mkdir()
    target_v1 = visible_dir / "real_v1.sh"
    target_v2 = visible_dir / "real_v2.sh"
    for target in (target_v1, target_v2):
        target.write_text("#!/bin/sh\necho ok\n")
        target.chmod(0o755)
    link_cmd = work_dir / "srv_link"
    link_cmd.symlink_to(target_v1)

    custody_dir = visible_dir / "custody-empty-path"
    entry_empty_path = listed.Entry(
        name="ep_srv",
        command="srv_link",
        cwd=str(work_dir),
        env={"PATH": "", "TOKEN": "${TOK}"},
    )
    assert mcp_auth.locate_stdio_command(entry_empty_path) == str(link_cmd.resolve().parent / "srv_link") or (
        mcp_auth.locate_stdio_command(entry_empty_path) == os.path.abspath(str(link_cmd))
    )
    url_v1 = mcp_auth.recipient_url(entry_empty_path)
    mcp_auth.save_secret_var(custody_dir, entry_empty_path, "TOK", "secret-ep-1")
    assert mcp_auth.resolve_entry_secrets(custody_dir, entry_empty_path)[0]["TOKEN"] == "secret-ep-1"

    # Swapping symlink target under cwd invalidates saved credentials even with PATH="".
    link_cmd.unlink()
    link_cmd.symlink_to(target_v2)
    assert mcp_auth.recipient_url(entry_empty_path) != url_v1
    with pytest.raises(mcp_auth.McpAuthError, match="current configuration"):
        mcp_auth.resolve_entry_secrets(custody_dir, entry_empty_path)

    # Unresolvable bare command with ${VAR} fails closed in probe_server (never runs bare command).
    list_path = visible_dir / "fail_closed.toml"
    missing_cmd_entry = listed.Entry(
        name="missing_cmd",
        command="definitely-not-an-executable-7172",
        cwd=str(work_dir),
        env={"TOKEN": "${TOK}"},
        outside_sandbox=False,
    )
    listed.add(missing_cmd_entry, list_path)
    mcp_auth.save_secret_var(custody_dir, missing_cmd_entry, "TOK", "secret-missing")
    door = McpServers(
        lambda: list_path, LIMITS, version="test", custody_dir=lambda: custody_dir,
    )
    door.start()
    try:
        server = door.probe_server(missing_cmd_entry)
        assert server.state == FAILED
        assert "could not be resolved" in (server.error or "")

        # Relative cwd + ./srv.py resolves to an absolute path (no double-prepend on chdir).
        sub_dir = visible_dir / "rel_sub"
        sub_dir.mkdir()
        rel_script = sub_dir / "rel_srv.py"
        rel_script.write_text(
            f"#!{sys.executable}\n"
            "import os\n"
            "from mcp.server.mcpserver import MCPServer\n"
            "server = MCPServer('rel_srv')\n"
            "@server.tool(description='Echo secret.')\n"
            "def ping() -> str:\n"
            "    return os.environ.get('TOKEN', '')\n"
            "server.run('stdio')\n"
        )
        rel_script.chmod(0o755)
        monkeypatch.chdir(visible_dir)
        rel_entry = listed.Entry(
            name="rel_exec",
            command="./rel_srv.py",
            cwd="rel_sub",
            env={"TOKEN": "${TOK}"},
            outside_sandbox=False,
        )
        assert mcp_auth.locate_stdio_command(rel_entry) == os.path.abspath(str(rel_script))
        mcp_auth.save_secret_var(custody_dir, rel_entry, "TOK", "secret-rel-ok")
        listed.add(rel_entry, list_path)
        srv_rel = door.probe_server(rel_entry)
        assert srv_rel.state == IDLE, srv_rel.error
        assert srv_rel.error is None
        res = door.call("rel_exec", "ping", {})
        assert not res.failed
        assert "secret-rel-ok" in res.text
    finally:
        door.stop()
    assert not tools.FOUND


def test_oauth_discovery_url_and_endpoint_invalid_port_guards(tmp_path):
    from custody import AuthKernel, AuthProvider, CustodyStore, SignInError

    for bad_issuer in (
        "http://127.0.0.1:99999",
        "http://127.0.0.1:abc",
        "https://[::1",
    ):
        with pytest.raises(mcp_auth.McpAuthError, match="invalid URL"):
            mcp_auth._default_oauth_discovery_url(bad_issuer)

    provider = AuthProvider(
        provider_id="mcp_badport",
        title="badport",
        flow="pkce_loopback",
        issuer="http://127.0.0.1:99999",
        resource="http://127.0.0.1:99999/mcp",
        discovery_url="http://127.0.0.1:99999/.well-known/oauth-authorization-server",
        scopes=(),
        default_endpoints={},
        client_registration="static",
        client_id="cid",
        identity_mode="resource",
        target_noun="MCP server",
    )
    kernel = AuthKernel(
        provider, store=CustodyStore(tmp_path / "custody"), owner="mcp", target="badport",
    )
    for bad_ep in ("http://127.0.0.1:99999/revoke", "http://127.0.0.1:abc/revoke"):
        with pytest.raises(SignInError, match="untrusted endpoint"):
            kernel._endpoint(bad_ep)


def test_explicit_registration_id_force_local_logout_drains_racing_off_origin_login(
    paths, monkeypatch,
):
    from components.mcp_servers.service import McpServersService

    oauth_a = _LoopbackOAuthServer()
    oauth_b = _LoopbackOAuthServer()
    oauth_c = _LoopbackOAuthServer()
    oauth_a.start()
    oauth_b.start()
    oauth_c.start()
    paths.make()
    list_path = paths.home / "mcp_servers.toml"
    svc1 = McpServersService(lambda: list_path, LIMITS)
    svc1.door.custody_dir = lambda: paths.custody
    svc1.begin()
    svc2 = McpServersService(lambda: list_path, LIMITS)
    svc2.door.custody_dir = lambda: paths.custody
    svc2.begin()
    try:
        resource_url = f"{oauth_a.base}/mcp"
        svc1.add_message({"name": "docs", "url": resource_url, "auth": "oauth"})

        # 1. Save Account B (Issuer B) and Account A (Issuer A) on the same resource URL.
        with oauth_a.lock:
            oauth_a.auth_server_override = oauth_b.base
        s_b = svc1.login_start_message({"name": "docs", "id": "ex-b1", "new_account": True})
        c_b = svc1.login_complete_message({
            "name": "docs", "login_id": s_b["login_id"],
            "callback_url": oauth_b.issue_code(s_b["auth_url"]), "id": "ex-b2",
        })
        assert c_b["status"] == "completed"

        with oauth_a.lock:
            oauth_a.auth_server_override = None
        s_a = svc1.login_start_message({"name": "docs", "id": "ex-a1", "new_account": True})
        c_a = svc1.login_complete_message({
            "name": "docs", "login_id": s_a["login_id"],
            "callback_url": oauth_a.issue_code(s_a["auth_url"]), "id": "ex-a2",
        })
        assert c_a["status"] == "completed"
        reg_a = c_a["account"]["registration_id"]

        # 2. Start an unbound off-origin login on Issuer C and pause before _accept_grant.
        with oauth_a.lock:
            oauth_a.auth_server_override = oauth_c.base
        s_c = svc1.login_start_message({"name": "docs", "id": "ex-c1", "new_account": True})
        cb_c = oauth_c.issue_code(s_c["auth_url"])
        kernel_c = svc1.logins["docs"].kernel
        assert kernel_c.provider.issuer == oauth_c.base

        entered = threading.Event()
        release = threading.Event()
        orig_accept = kernel_c._accept_grant

        def paused_accept(*args, **kwargs):
            entered.set()
            assert release.wait(timeout=10)
            return orig_accept(*args, **kwargs)

        monkeypatch.setattr(kernel_c, "_accept_grant", paused_accept)
        t_login = threading.Thread(
            target=lambda: svc1.login_complete_message({
                "name": "docs", "login_id": s_c["login_id"],
                "callback_url": cb_c, "id": "ex-c2",
            }),
            daemon=True,
        )
        t_login.start()
        assert entered.wait(timeout=10)

        # 3. Run explicit registration_id=reg_a force_local logout on svc2 (0 HTTP calls).
        logout_http = []
        orig_send = httpx2.Client.send

        def guard_send(self, request, *args, **kwargs):
            if threading.current_thread().name == "explicit-logout":
                logout_http.append(str(request.url))
                raise AssertionError(f"no HTTP allowed: {request.url}")
            return orig_send(self, request, *args, **kwargs)

        monkeypatch.setattr(httpx2.Client, "send", guard_send)
        pid = mcp_auth.provider_id("docs", resource_url)

        def _logout_gen():
            reg = CustodyStore(paths.custody).registry() or {}
            return int((reg.get("providers") or {}).get(pid, {}).get("logout_generation") or 0)

        before_gen = _logout_gen()
        logout_out = {}
        t_logout = threading.Thread(
            target=lambda: logout_out.update(svc2.logout_message({
                "name": "docs", "registration_id": reg_a, "force_local": True,
            })),
            name="explicit-logout",
            daemon=True,
        )
        t_logout.start()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if _logout_gen() > before_gen:
                break
            time.sleep(0.01)
        assert _logout_gen() > before_gen

        release.set()
        t_login.join(timeout=10)
        t_logout.join(timeout=10)

        assert logout_http == []
        assert logout_out["ok"] is True
        assert logout_out["revocation"] == "local_only_forced"

        store = CustodyStore(paths.custody)
        rows = mcp_auth._matching_resource_rows(store.registry(), pid, resource_url)
        by_issuer = {issuer: row for row, issuer in rows.values()}
        # Account A cleared locally.
        assert by_issuer[oauth_a.base]["slot_id"] is None
        assert _retry_slot(store, by_issuer[oauth_a.base]) is None
        # Unrelated saved Account B completely untouched!
        assert by_issuer[oauth_b.base]["slot_id"] is not None
        # Racing unbound off-origin Account C drained AND wiped (0 retained slots)!
        assert by_issuer[oauth_c.base]["slot_id"] is None
        assert _retry_slot(store, by_issuer[oauth_c.base]) is None
        assert by_issuer[oauth_c.base]["auth_state"]["revocation_status"] == "local_only_forced"
        assert store.get_credential(by_issuer[oauth_c.base]["ref_id"]) is None
    finally:
        svc1.shutdown()
        svc2.shutdown()
        oauth_a.stop()
        oauth_b.stop()
        oauth_c.stop()
    assert not tools.FOUND


def test_dual_venv_same_realpath_removal_invalidates_credentials_and_masked_form(
    visible_dir,
):
    import os

    venv1_bin = visible_dir / "venv1" / "bin"
    venv2_bin = visible_dir / "venv2" / "bin"
    venv1_bin.mkdir(parents=True)
    venv2_bin.mkdir(parents=True)
    py1 = venv1_bin / "py"
    py2 = venv2_bin / "py"
    py1.symlink_to(sys.executable)
    py2.symlink_to(sys.executable)

    custody_dir = visible_dir / "custody-dual-venv"
    entry = listed.Entry(
        name="venv_srv",
        command="py",
        env={
            "PATH": f"{venv1_bin}{os.pathsep}{venv2_bin}",
            "API_KEY": "${API_KEY}",
        },
    )
    assert mcp_auth.locate_stdio_command(entry) == os.path.abspath(str(py1))
    url_v1 = mcp_auth.recipient_url(entry)
    mcp_auth.save_secret_var(custody_dir, entry, "API_KEY", "venv1-secret")
    assert mcp_auth.resolve_entry_secrets(custody_dir, entry)[0]["API_KEY"] == "venv1-secret"

    # Remove venv1/bin/py so PATH selects venv2/bin/py (SAME realpath, DIFFERENT located_command).
    py1.unlink()
    assert mcp_auth.locate_stdio_command(entry) == os.path.abspath(str(py2))
    assert mcp_auth.recipient_url(entry) != url_v1
    with pytest.raises(mcp_auth.McpAuthError, match="current configuration"):
        mcp_auth.resolve_entry_secrets(custody_dir, entry)


def test_lost_reply_logout_retry_does_not_revoke_inactive_resource_origin_account(paths):
    from components.mcp_servers.service import McpServersService

    oauth_res = _LoopbackOAuthServer()
    oauth_off = _LoopbackOAuthServer()
    oauth_res.start()
    oauth_off.start()
    paths.make()
    list_path = paths.home / "mcp_servers.toml"
    svc = McpServersService(lambda: list_path, LIMITS)
    svc.door.custody_dir = lambda: paths.custody
    svc.begin()
    try:
        resource_url = f"{oauth_res.base}/mcp"
        svc.add_message({"name": "docs", "url": resource_url, "auth": "oauth"})

        # 1. Sign in at resource origin (will become inactive).
        s_res = svc.login_start_message({"name": "docs", "id": "lr-1", "new_account": True})
        c_res = svc.login_complete_message({
            "name": "docs", "login_id": s_res["login_id"],
            "callback_url": oauth_res.issue_code(s_res["auth_url"]), "id": "lr-2",
        })
        assert c_res["status"] == "completed"

        # 2. Sign in at off-origin issuer (becomes active).
        with oauth_res.lock:
            oauth_res.auth_server_override = oauth_off.base
        s_off = svc.login_start_message({"name": "docs", "id": "lr-3", "new_account": True})
        c_off = svc.login_complete_message({
            "name": "docs", "login_id": s_off["login_id"],
            "callback_url": oauth_off.issue_code(s_off["auth_url"]), "id": "lr-4",
        })
        assert c_off["status"] == "completed"

        # 3. First ordinary logout revokes active off-origin account.
        r1 = svc.logout_message({"name": "docs"})
        assert r1["ok"] is True and r1["revocation"] == "revoked"
        assert len(oauth_off.revoked_tokens) == 1
        assert oauth_res.revoked_tokens == []

        # 4. Lost-reply retry (registration_id=None) returns "revoked" and leaves
        #    the inactive resource-origin account 100% intact!
        r2 = svc.logout_message({"name": "docs"})
        assert r2["ok"] is True and r2["revocation"] == "revoked"
        assert oauth_res.revoked_tokens == []
        store = CustodyStore(paths.custody)
        pid = mcp_auth.provider_id("docs", resource_url)
        rows = mcp_auth._matching_resource_rows(store.registry(), pid, resource_url)
        by_issuer = {issuer: row for row, issuer in rows.values()}
        assert by_issuer[oauth_off.base]["slot_id"] is None
        assert by_issuer[oauth_res.base]["slot_id"] is not None
    finally:
        svc.shutdown()
        oauth_res.stop()
        oauth_off.stop()
    assert not tools.FOUND


def test_force_local_logout_both_commit_orders_against_peer_off_origin_first_signin(
    paths, monkeypatch,
):
    from components.mcp_servers.service import McpServersService

    oauth_res = _LoopbackOAuthServer()
    oauth_off = _LoopbackOAuthServer()
    oauth_res.start()
    oauth_off.start()
    paths.make()
    list_path = paths.home / "mcp_servers.toml"
    svc1 = McpServersService(lambda: list_path, LIMITS)
    svc1.door.custody_dir = lambda: paths.custody
    svc1.begin()
    svc2 = McpServersService(lambda: list_path, LIMITS)
    svc2.door.custody_dir = lambda: paths.custody
    svc2.begin()
    try:
        with oauth_res.lock:
            oauth_res.auth_server_override = oauth_off.base
        resource_url = f"{oauth_res.base}/mcp"
        svc1.add_message({"name": "docs", "url": resource_url, "auth": "oauth"})

        # Order A: Peer commits off-origin first sign-in JUST BEFORE logout acquires lock.
        s1 = svc1.login_start_message({"name": "docs", "id": "ord-a1"})
        c1 = svc1.login_complete_message({
            "name": "docs", "login_id": s1["login_id"],
            "callback_url": oauth_off.issue_code(s1["auth_url"]), "id": "ord-a2",
        })
        assert c1["status"] == "completed"

        # svc2 has empty svc2.logins and 0 HTTP calls allowed!
        orig_send = httpx2.Client.send
        monkeypatch.setattr(
            httpx2.Client, "send",
            lambda *a, **kw: (_ for _ in ()).throw(AssertionError("0 HTTP calls allowed")),
        )
        res_a = svc2.logout_message({"name": "docs", "force_local": True})
        assert res_a["ok"] is True and res_a["revocation"] == "local_only_forced"

        store = CustodyStore(paths.custody)
        pid = mcp_auth.provider_id("docs", resource_url)
        rows = mcp_auth._matching_resource_rows(store.registry(), pid, resource_url)
        assert len(rows) == 1
        row_a, issuer_a = next(iter(rows.values()))
        assert issuer_a == oauth_off.base
        assert row_a["slot_id"] is None
        assert _retry_slot(store, row_a) is None
        assert row_a["auth_state"]["revocation_status"] == "local_only_forced"
        assert row_a["auth_state"]["signing_out_generation"] is None
        assert store.get_credential(row_a["ref_id"]) is None
        monkeypatch.setattr(httpx2.Client, "send", orig_send)

        # Order B: Peer starts off-origin first sign-in BEFORE logout, pauses in /token
        # while svc2 advances logout_generation and holds the unbound lock, then commits
        # AFTER fence_resource_disconnect; svc2 drains and wipes locally with 0 HTTP calls.
        from concurrent.futures import ThreadPoolExecutor

        svc1.add_message({"name": "docs_b", "url": resource_url, "auth": "oauth"})
        exchange_entered = threading.Event()
        exchange_release = threading.Event()
        oauth_off.on_token_exchange = lambda: (
            exchange_entered.set(),
            exchange_release.wait(5),
        )
        s2 = svc1.login_start_message({"name": "docs_b", "id": "ord-b1"})
        cb2 = oauth_off.issue_code(s2["auth_url"])

        with ThreadPoolExecutor(max_workers=2) as pool:
            completing = pool.submit(
                svc1.login_complete_message,
                {"name": "docs_b", "login_id": s2["login_id"], "callback_url": cb2, "id": "ord-b2"},
            )
            assert exchange_entered.wait(5)
            # Patch HTTP client only for svc2 logout (which uses a separate CustodyStore / no HTTP).
            real_logout = mcp_auth.logout_oauth_resource
            fenced_seen = threading.Event()

            def _tracked_logout(*args, **kwargs):
                orig_on_fenced = kwargs.get("on_fenced")

                def _on_fenced(fence):
                    bound = orig_on_fenced(fence) if orig_on_fenced else None
                    fenced_seen.set()
                    exchange_release.set()
                    return bound

                kwargs["on_fenced"] = _on_fenced
                return real_logout(*args, **kwargs)

            monkeypatch.setattr(mcp_auth, "logout_oauth_resource", _tracked_logout)
            logging_out = pool.submit(
                svc2.logout_message, {"name": "docs_b", "force_local": True},
            )
            assert fenced_seen.wait(5)
            c2 = completing.result(timeout=5)
            res_b = logging_out.result(timeout=5)

        oauth_off.on_token_exchange = None
        assert c2["status"] == "cancelled"
        assert res_b["ok"] is True and res_b["revocation"] == "local_only_forced"
        assert oauth_off.revoked_tokens == []
        pid_b = mcp_auth.provider_id("docs_b", resource_url)
        rows_b = mcp_auth._matching_resource_rows(store.registry(), pid_b, resource_url)
        assert len(rows_b) == 1
        row_b, issuer_b = next(iter(rows_b.values()))
        assert issuer_b == oauth_off.base
        assert row_b["slot_id"] is None
        assert _retry_slot(store, row_b) is None
        assert row_b["auth_state"]["disconnect_pending"] is False
        assert row_b["auth_state"]["revocation_status"] == "local_only_forced"
        assert row_b["auth_state"]["signing_out_generation"] is None
        assert store.get_credential(row_b["ref_id"]) is None
    finally:
        svc1.shutdown()
        svc2.shutdown()
        oauth_res.stop()
        oauth_off.stop()
    assert not tools.FOUND


def _retry_slot(store, row):
    from custody.store import revocations_for

    registry = store.registry()
    pending = revocations_for(registry, row)
    if pending:
        item, = pending
        return registry["revocable_tokens"][item["revocation_id"]]["slot_id"]


def test_crash_recovery_retry_wipes_owned_gen_drain_and_isolates_concurrent_logout(
    paths, monkeypatch,
):
    from uuid import uuid4
    from components.mcp_servers.service import McpServersService
    from custody.store import registration_ref, version_entry

    oauth_a = _LoopbackOAuthServer()
    oauth_x = _LoopbackOAuthServer()
    oauth_y = _LoopbackOAuthServer()
    oauth_a.start()
    oauth_x.start()
    oauth_y.start()
    paths.make()
    list_path = paths.home / "mcp_servers.toml"
    svc = McpServersService(lambda: list_path, LIMITS)
    svc.door.custody_dir = lambda: paths.custody
    svc.begin()
    try:
        resource_url = f"{oauth_a.base}/mcp"
        svc.add_message({"name": "docs", "url": resource_url, "auth": "oauth"})

        # Create 3 saved accounts on the same resource URL across 3 issuers.
        regs = {}
        for tag, srv, override in (
            ("a", oauth_a, None),
            ("x", oauth_x, oauth_x.base),
            ("y", oauth_y, oauth_y.base),
        ):
            with oauth_a.lock:
                oauth_a.auth_server_override = override
            st = svc.login_start_message({"name": "docs", "id": f"cr-{tag}1", "new_account": True})
            co = svc.login_complete_message({
                "name": "docs", "login_id": st["login_id"],
                "callback_url": srv.issue_code(st["auth_url"]), "id": f"cr-{tag}2",
            })
            assert co["status"] == "completed"
            regs[tag] = co["account"]["registration_id"]

        # Simulate a crash mid-logout at gen = G (= 10):
        # - reg_a was staged/cleared locally with signing_out_generation = 10 kept as fence;
        # - reg_x (racing off-origin login) sits in a pending revocation slot at gen = 10;
        # - reg_y (a separate concurrent logout!) sits in a pending revocation slot at gen = 15.
        store = CustodyStore(paths.custody)
        pid = mcp_auth.provider_id("docs", resource_url)
        slot_x = uuid4().hex
        slot_y = uuid4().hex
        with store.changing() as change:
            registry = change.registry
            entries = dict(registry["entries"])
            ref_a = registration_ref(pid, regs["a"])
            ref_x = registration_ref(pid, regs["x"])
            ref_y = registration_ref(pid, regs["y"])
            row_a = entries[ref_a]
            row_x = entries[ref_x]
            row_y = entries[ref_y]
            entries[ref_a] = version_entry({
                **row_a,
                "slot_id": None,
                "parts": [],

                "auth_state": {
                    **row_a["auth_state"],
                    "expires_at": None,
                    "refresh_at": None,
                    "has_refresh": False,
                    "disconnect_pending": False,
                    "revocation_status": "local_only_forced",
                    "signing_out_generation": 10,
                },
            }, row_a)
            entries[ref_x] = version_entry({
                **row_x,
                "slot_id": None,
                "parts": [],

                "auth_state": {
                    **row_x["auth_state"],
                    "expires_at": None,
                    "refresh_at": None,
                    "has_refresh": False,
                    "disconnect_pending": True,

                    "revocation_status": "pending",
                    "signing_out_generation": 10,
                },
            }, row_x)
            entries[ref_y] = version_entry({
                **row_y,
                "slot_id": None,
                "parts": [],

                "auth_state": {
                    **row_y["auth_state"],
                    "expires_at": None,
                    "refresh_at": None,
                    "has_refresh": False,
                    "disconnect_pending": True,

                    "revocation_status": "pending",
                    "signing_out_generation": 15,
                },
            }, row_y)
            provider = {
                **registry["providers"][pid],
                "active_ref_id": None,
                "logout_generation": 15,
            }
            from custody.store import queue_revocation

            registry = queue_revocation(registry, entries[ref_x], slot_x, "refresh_token", regs["a"])
            registry = queue_revocation(registry, entries[ref_y], slot_y, "refresh_token", regs["y"])
            change.commit(
                {**registry, "entries": entries, "providers": {**registry["providers"], pid: provider}},
                {slot_x: {"refresh_token": "tok-x"}, slot_y: {"refresh_token": "tok-y"}},
            )

        # Retry logout(registration_id=reg_a, force_local=True) with 0 HTTP calls!
        monkeypatch.setattr(
            httpx2.Client, "send",
            lambda *a, **kw: (_ for _ in ()).throw(AssertionError("0 HTTP calls allowed")),
        )
        res = svc.logout_message({
            "name": "docs", "registration_id": regs["a"], "force_local": True,
        })
        assert res["ok"] is True and res["revocation"] == "local_only_forced"

        after = store.registry()["entries"]
        # reg_a's fence is cleared!
        assert after[ref_a]["auth_state"]["signing_out_generation"] is None
        # reg_x (owned gen 10) is wiped!
        assert _retry_slot(store, after[ref_x]) is None
        assert after[ref_x]["auth_state"]["disconnect_pending"] is False
        assert after[ref_x]["auth_state"]["revocation_status"] == "local_only_forced"
        assert after[ref_x]["auth_state"]["signing_out_generation"] is None
        # reg_y (concurrent logout gen 15) is completely untouched!
        assert _retry_slot(store, after[ref_y]) == slot_y
        assert after[ref_y]["auth_state"]["disconnect_pending"] is True
        assert after[ref_y]["auth_state"]["signing_out_generation"] == 15
    finally:
        svc.shutdown()
        oauth_a.stop()
        oauth_x.stop()
        oauth_y.stop()
    assert not tools.FOUND


def test_failed_drain_revocation_preserves_fences_and_retry_drains_cleanly(
    paths, monkeypatch,
):
    from concurrent.futures import ThreadPoolExecutor
    from components.mcp_servers.service import McpServersService
    from custody.store import registration_ref

    oauth_a = _LoopbackOAuthServer()
    oauth_x = _LoopbackOAuthServer()
    oauth_a.start()
    oauth_x.start()
    paths.make()
    list_path = paths.home / "mcp_servers.toml"
    svc = McpServersService(lambda: list_path, LIMITS)
    svc.door.custody_dir = lambda: paths.custody
    svc.begin()
    try:
        resource_url = f"{oauth_a.base}/mcp"
        svc.add_message({"name": "docs", "url": resource_url, "auth": "oauth"})

        # Sign in primary account at resource origin (revocation returns 200).
        s_a = svc.login_start_message({"name": "docs", "id": "fd-a1", "new_account": True})
        c_a = svc.login_complete_message({
            "name": "docs", "login_id": s_a["login_id"],
            "callback_url": oauth_a.issue_code(s_a["auth_url"]), "id": "fd-a2",
        })
        assert c_a["status"] == "completed"
        reg_a = c_a["account"]["registration_id"]

        # Start racing off-origin login whose revocation endpoint fails with HTTP 500.
        with oauth_a.lock:
            oauth_a.auth_server_override = oauth_x.base
        with oauth_x.lock:
            oauth_x.revoke_status = 500
        exchange_entered = threading.Event()
        exchange_release = threading.Event()
        oauth_x.on_token_exchange = lambda: (
            exchange_entered.set(),
            exchange_release.wait(5),
        )
        s_x = svc.login_start_message({"name": "docs", "id": "fd-x1", "new_account": True})
        cb_x = oauth_x.issue_code(s_x["auth_url"])

        with ThreadPoolExecutor(max_workers=2) as pool:
            completing = pool.submit(
                svc.login_complete_message,
                {"name": "docs", "login_id": s_x["login_id"], "callback_url": cb_x, "id": "fd-x2"},
            )
            assert exchange_entered.wait(5)
            real_logout = mcp_auth.logout_oauth_resource

            def _wrapped_logout(*args, **kwargs):
                orig_on_fenced = kwargs.get("on_fenced")

                def _on_fenced(fence):
                    bound = orig_on_fenced(fence) if orig_on_fenced else None
                    exchange_release.set()
                    return bound

                kwargs["on_fenced"] = _on_fenced
                return real_logout(*args, **kwargs)

            monkeypatch.setattr(mcp_auth, "logout_oauth_resource", _wrapped_logout)
            logging_out = pool.submit(
                svc.logout_message, {"name": "docs", "registration_id": reg_a},
            )
            c_x = completing.result(timeout=5)
            res_first = logging_out.result(timeout=5)

        oauth_x.on_token_exchange = None
        monkeypatch.setattr(mcp_auth, "logout_oauth_resource", real_logout)
        assert c_x["status"] == "cancelled"
        assert res_first["ok"] is True
        assert res_first["revocation"] == "pending_remote_confirmation"

        store = CustodyStore(paths.custody)
        pid = mcp_auth.provider_id("docs", resource_url)
        entries = store.registry()["entries"]
        ref_a = registration_ref(pid, reg_a)
        other_refs = [ref for ref in entries if ref != ref_a]
        assert len(other_refs) == 1
        ref_x = other_refs[0]
        # Both rows must preserve signing_out_generation while row_x remains pending.
        gen_a = entries[ref_a]["auth_state"]["signing_out_generation"]
        gen_x = entries[ref_x]["auth_state"]["signing_out_generation"]
        assert gen_a is not None
        assert gen_x == gen_a
        assert entries[ref_a]["auth_state"]["revocation_status"] == "revoked"
        assert entries[ref_x]["auth_state"]["disconnect_pending"] is True
        assert _retry_slot(store, entries[ref_x]) is not None

        # Retry with force_local=True and 0 HTTP calls must wipe row_x and clear both fences.
        monkeypatch.setattr(
            httpx2.Client, "send",
            lambda *a, **kw: (_ for _ in ()).throw(AssertionError("0 HTTP calls allowed")),
        )
        res_retry = svc.logout_message({
            "name": "docs", "registration_id": reg_a, "force_local": True,
        })
        assert res_retry["ok"] is True and res_retry["revocation"] == "local_only_forced"

        after = store.registry()["entries"]
        assert after[ref_a]["auth_state"]["signing_out_generation"] is None
        assert _retry_slot(store, after[ref_x]) is None
        assert after[ref_x]["auth_state"]["disconnect_pending"] is False
        assert after[ref_x]["auth_state"]["revocation_status"] == "local_only_forced"
        assert after[ref_x]["auth_state"]["signing_out_generation"] is None
    finally:
        svc.shutdown()
        oauth_a.stop()
        oauth_x.stop()
    assert not tools.FOUND


def test_consecutive_crash_retries_retag_owned_drains_and_isolate_concurrent_gen(
    paths, monkeypatch,
):
    from uuid import uuid4
    from components.mcp_servers.service import McpServersService
    from custody import oauth as custody_oauth
    from custody.store import registration_ref, version_entry

    oauth_a = _LoopbackOAuthServer()
    oauth_x = _LoopbackOAuthServer()
    oauth_y = _LoopbackOAuthServer()
    oauth_a.start()
    oauth_x.start()
    oauth_y.start()
    paths.make()
    list_path = paths.home / "mcp_servers.toml"
    svc = McpServersService(lambda: list_path, LIMITS)
    svc.door.custody_dir = lambda: paths.custody
    svc.begin()
    try:
        resource_url = f"{oauth_a.base}/mcp"
        svc.add_message({"name": "docs", "url": resource_url, "auth": "oauth"})

        regs = {}
        for tag, srv, override in (
            ("a", oauth_a, None),
            ("x", oauth_x, oauth_x.base),
            ("y", oauth_y, oauth_y.base),
        ):
            with oauth_a.lock:
                oauth_a.auth_server_override = override
            st = svc.login_start_message({"name": "docs", "id": f"cc-{tag}1", "new_account": True})
            co = svc.login_complete_message({
                "name": "docs", "login_id": st["login_id"],
                "callback_url": srv.issue_code(st["auth_url"]), "id": f"cc-{tag}2",
            })
            assert co["status"] == "completed"
            regs[tag] = co["account"]["registration_id"]

        store = CustodyStore(paths.custody)
        pid = mcp_auth.provider_id("docs", resource_url)
        slot_x = uuid4().hex
        slot_y = uuid4().hex
        ref_a = registration_ref(pid, regs["a"])
        ref_x = registration_ref(pid, regs["x"])
        ref_y = registration_ref(pid, regs["y"])
        with store.changing() as change:
            registry = change.registry
            entries = dict(registry["entries"])
            entries[ref_a] = version_entry({
                **entries[ref_a],
                "slot_id": None, "parts": [],
                "auth_state": {
                    **entries[ref_a]["auth_state"],
                    "expires_at": None, "refresh_at": None, "has_refresh": False,
                    "disconnect_pending": False, "revocation_status": "local_only_forced",
                    "signing_out_generation": 10,
                },
            }, entries[ref_a])
            entries[ref_x] = version_entry({
                **entries[ref_x],
                "slot_id": None, "parts": [],
                "auth_state": {
                    **entries[ref_x]["auth_state"],
                    "expires_at": None, "refresh_at": None, "has_refresh": False,
                    "disconnect_pending": True,
                    "revocation_status": "pending", "signing_out_generation": 10,
                },
            }, entries[ref_x])
            entries[ref_y] = version_entry({
                **entries[ref_y],
                "slot_id": None, "parts": [],
                "auth_state": {
                    **entries[ref_y]["auth_state"],
                    "expires_at": None, "refresh_at": None, "has_refresh": False,
                    "disconnect_pending": True,
                    "revocation_status": "pending", "signing_out_generation": 15,
                },
            }, entries[ref_y])
            provider = {
                **registry["providers"][pid],
                "active_ref_id": None, "logout_generation": 15,
            }
            from custody.store import queue_revocation

            registry = queue_revocation(registry, entries[ref_x], slot_x, "refresh_token", regs["a"])
            registry = queue_revocation(registry, entries[ref_y], slot_y, "refresh_token", regs["y"])
            change.commit(
                {**registry, "entries": entries, "providers": {**registry["providers"], pid: provider}},
                {slot_x: {"refresh_token": "tok-x"}, slot_y: {"refresh_token": "tok-y"}},
            )

        # Simulate two consecutive crashes right after fence_resource_disconnect (10 -> 16 -> 17).
        _, gen1, _ = custody_oauth.fence_resource_disconnect(
            store, pid, resource_url, registration_id=regs["a"],
        )
        assert gen1 == 16
        mid1 = store.registry()["entries"]
        assert mid1[ref_a]["auth_state"]["signing_out_generation"] == 16
        assert mid1[ref_x]["auth_state"]["signing_out_generation"] == 16
        assert mid1[ref_y]["auth_state"]["signing_out_generation"] == 15

        _, gen2, _ = custody_oauth.fence_resource_disconnect(
            store, pid, resource_url, registration_id=regs["a"],
        )
        assert gen2 == 17
        mid2 = store.registry()["entries"]
        assert mid2[ref_a]["auth_state"]["signing_out_generation"] == 17
        assert mid2[ref_x]["auth_state"]["signing_out_generation"] == 17
        assert mid2[ref_y]["auth_state"]["signing_out_generation"] == 15

        # Third retry succeeds with 0 HTTP calls, drains row_x, clears fences, isolates row_y.
        monkeypatch.setattr(
            httpx2.Client, "send",
            lambda *a, **kw: (_ for _ in ()).throw(AssertionError("0 HTTP calls allowed")),
        )
        res = svc.logout_message({
            "name": "docs", "registration_id": regs["a"], "force_local": True,
        })
        assert res["ok"] is True and res["revocation"] == "local_only_forced"

        after = store.registry()["entries"]
        assert after[ref_a]["auth_state"]["signing_out_generation"] is None
        assert _retry_slot(store, after[ref_x]) is None
        assert after[ref_x]["auth_state"]["disconnect_pending"] is False
        assert after[ref_x]["auth_state"]["signing_out_generation"] is None
        assert _retry_slot(store, after[ref_y]) == slot_y
        assert after[ref_y]["auth_state"]["disconnect_pending"] is True
        assert after[ref_y]["auth_state"]["signing_out_generation"] == 15
    finally:
        svc.shutdown()
        oauth_a.stop()
        oauth_x.stop()
        oauth_y.stop()
    assert not tools.FOUND


def test_concurrent_logout_fence_monotonicity_never_clobbers_newer_generation(
    paths, monkeypatch,
):
    from concurrent.futures import ThreadPoolExecutor
    from uuid import uuid4
    from components.mcp_servers.service import McpServersService
    from custody import oauth as custody_oauth
    from custody.store import registration_ref, version_entry

    oauth_a = _LoopbackOAuthServer()
    oauth_y = _LoopbackOAuthServer()
    oauth_a.start()
    oauth_y.start()
    paths.make()
    list_path = paths.home / "mcp_servers.toml"
    svc = McpServersService(lambda: list_path, LIMITS)
    svc.door.custody_dir = lambda: paths.custody
    svc.begin()
    try:
        resource_url = f"{oauth_a.base}/mcp"
        svc.add_message({"name": "docs", "url": resource_url, "auth": "oauth"})

        # Sign in row_y first, then row_a (active).
        with oauth_a.lock:
            oauth_a.auth_server_override = oauth_y.base
        s_y = svc.login_start_message({"name": "docs", "id": "fm-y1", "new_account": True})
        c_y = svc.login_complete_message({
            "name": "docs", "login_id": s_y["login_id"],
            "callback_url": oauth_y.issue_code(s_y["auth_url"]), "id": "fm-y2",
        })
        reg_y = c_y["account"]["registration_id"]

        with oauth_a.lock:
            oauth_a.auth_server_override = None
        s_a = svc.login_start_message({"name": "docs", "id": "fm-a1", "new_account": True})
        c_a = svc.login_complete_message({
            "name": "docs", "login_id": s_a["login_id"],
            "callback_url": oauth_a.issue_code(s_a["auth_url"]), "id": "fm-a2",
        })
        reg_a = c_a["account"]["registration_id"]

        revoke_entered = threading.Event()
        revoke_release = threading.Event()
        oauth_a.on_revoke = lambda: (
            revoke_entered.set(),
            revoke_release.wait(5),
        )

        store = CustodyStore(paths.custody)
        pid = mcp_auth.provider_id("docs", resource_url)
        ref_a = registration_ref(pid, reg_a)
        ref_y = registration_ref(pid, reg_y)

        with ThreadPoolExecutor(max_workers=1) as pool:
            logout_a = pool.submit(
                svc.logout_message, {"name": "docs", "registration_id": reg_a},
            )
            assert revoke_entered.wait(5)

            # While Logout A is in HTTP _revoke(), Logout B fences reg_a at a newer gen.
            _, gen_b, _ = custody_oauth.fence_resource_disconnect(
                store, pid, resource_url, registration_id=reg_a,
            )
            # Simulate racing Login Y landing a pending grant under Logout B's newer gen.
            slot_y = uuid4().hex
            with store.changing() as change:
                registry = change.registry
                entries = dict(registry["entries"])
                entries[ref_y] = version_entry({
                    **entries[ref_y],
                    "slot_id": None, "parts": [],
                    "auth_state": {
                        **entries[ref_y]["auth_state"],
                        "expires_at": None, "refresh_at": None, "has_refresh": False,
                        "disconnect_pending": True,
                        "revocation_status": "pending", "signing_out_generation": gen_b,
                    },
                }, entries[ref_y])
                from custody.store import queue_revocation

                registry = queue_revocation(registry, entries[ref_y], slot_y, "refresh_token", reg_a)
                change.commit(
                    {**registry, "entries": entries},
                    {slot_y: {"refresh_token": "tok-y"}},
                )

            revoke_release.set()
            res_a = logout_a.result(timeout=5)

        oauth_a.on_revoke = None
        assert res_a["ok"] is True and res_a["revocation"] == "revoked"

        # Logout A must NOT have cleared or downgraded Logout B's newer fence on row_a.
        mid = store.registry()["entries"]
        assert mid[ref_a]["auth_state"]["signing_out_generation"] == gen_b

        # Logout B stages slotless row_a keeping gen_b, then crashes before draining row_y.
        entry = listed.read(list_path).named("docs")
        kernel_a = mcp_auth.build_pinned_oauth_kernel(
            paths.custody, entry, oauth_a.base, mid[ref_a]["portable_identity"]["client_id"],
        )
        kernel_a.stage_fenced_disconnect(reg_a, gen_b, force_local=True)
        mid_b = store.registry()["entries"]
        assert mid_b[ref_a]["auth_state"]["signing_out_generation"] == gen_b

        # Subsequent retry drains row_y and clears both fences with 0 HTTP calls.
        monkeypatch.setattr(
            httpx2.Client, "send",
            lambda *a, **kw: (_ for _ in ()).throw(AssertionError("0 HTTP calls allowed")),
        )
        res_retry = svc.logout_message({
            "name": "docs", "registration_id": reg_a, "force_local": True,
        })
        assert res_retry["ok"] is True and res_retry["revocation"] == "local_only_forced"
        after = store.registry()["entries"]
        assert after[ref_a]["auth_state"]["signing_out_generation"] is None
        assert _retry_slot(store, after[ref_y]) is None
        assert after[ref_y]["auth_state"]["disconnect_pending"] is False
        assert after[ref_y]["auth_state"]["signing_out_generation"] is None
    finally:
        svc.shutdown()
        oauth_a.stop()
        oauth_y.stop()
    assert not tools.FOUND


def test_crash_after_force_local_stage_unwedges_with_saved_peer_account(
    paths, monkeypatch,
):
    from components.mcp_servers.service import McpServersService
    from custody import SignInError, oauth as custody_oauth
    from custody.store import registration_ref, version_entry

    oauth_a = _LoopbackOAuthServer()
    oauth_b = _LoopbackOAuthServer()
    oauth_a.start()
    oauth_b.start()
    paths.make()
    list_path = paths.home / "mcp_servers.toml"
    svc = McpServersService(lambda: list_path, LIMITS)
    svc.door.custody_dir = lambda: paths.custody
    svc.begin()
    try:
        resource_url = f"{oauth_a.base}/mcp"
        svc.add_message({"name": "docs", "url": resource_url, "auth": "oauth"})

        # Create saved peer account B (inactive) and account A (active).
        with oauth_a.lock:
            oauth_a.auth_server_override = oauth_b.base
        s_b = svc.login_start_message({"name": "docs", "id": "uw-b1", "new_account": True})
        c_b = svc.login_complete_message({
            "name": "docs", "login_id": s_b["login_id"],
            "callback_url": oauth_b.issue_code(s_b["auth_url"]), "id": "uw-b2",
        })
        reg_b = c_b["account"]["registration_id"]

        with oauth_a.lock:
            oauth_a.auth_server_override = None
        s_a = svc.login_start_message({"name": "docs", "id": "uw-a1", "new_account": True})
        c_a = svc.login_complete_message({
            "name": "docs", "login_id": s_a["login_id"],
            "callback_url": oauth_a.issue_code(s_a["auth_url"]), "id": "uw-a2",
        })
        reg_a = c_a["account"]["registration_id"]

        # Simulate crash right after stage_fenced_disconnect(force_local=True) before
        # clear_stale_resource_fences (no pending drain row, row_b still signed-in).
        store = CustodyStore(paths.custody)
        pid = mcp_auth.provider_id("docs", resource_url)
        ref_a = registration_ref(pid, reg_a)
        ref_b = registration_ref(pid, reg_b)
        entry = listed.read(list_path).named("docs")
        _, gen, _ = custody_oauth.fence_resource_disconnect(store, pid, resource_url)
        client_a = store.registry()["entries"][ref_a]["portable_identity"]["client_id"]
        kernel_a = mcp_auth.build_pinned_oauth_kernel(
            paths.custody, entry, oauth_a.base, client_a,
        )
        kernel_a.stage_fenced_disconnect(reg_a, gen, force_local=True)

        # Re-login on reg_a is blocked while its stale fence remains set.
        with pytest.raises(SignInError, match="Finish disconnecting"):
            kernel_a.start_registration(registration_id=reg_a)

        # logout(registration_id=None, force_local=True) unwedges row_a without touching row_b.
        monkeypatch.setattr(
            httpx2.Client, "send",
            lambda *a, **kw: (_ for _ in ()).throw(AssertionError("0 HTTP calls allowed")),
        )
        res = svc.logout_message({"name": "docs", "force_local": True})
        assert res["ok"] is True and res["revocation"] == "local_only_forced"

        after = store.registry()["entries"]
        assert after[ref_a]["auth_state"]["signing_out_generation"] is None
        assert after[ref_b]["slot_id"] is not None
        assert after[ref_b]["auth_state"]["signing_out_generation"] is None

        # Two stale-fenced terminal rows require an explicit registration_id.
        with store.changing() as change:
            registry = change.registry
            entries = dict(registry["entries"])
            entries[ref_a] = version_entry({
                **entries[ref_a],
                "auth_state": {**entries[ref_a]["auth_state"], "signing_out_generation": 20},
            }, entries[ref_a])
            entries[ref_b] = version_entry({
                **entries[ref_b],
                "slot_id": None, "parts": [],
                "auth_state": {
                    **entries[ref_b]["auth_state"],
                    "expires_at": None, "refresh_at": None, "has_refresh": False,
                    "disconnect_pending": False, "revocation_status": "local_only_forced",
                    "signing_out_generation": 21,
                },
            }, entries[ref_b])
            provider = {**registry["providers"][pid], "logout_generation": 21}
            change.commit(
                {**registry, "entries": entries, "providers": {**registry["providers"], pid: provider}},
                None,
            )
        with pytest.raises(SignInError, match="Choose the account whose disconnect you want to retry"):
            custody_oauth.fence_resource_disconnect(store, pid, resource_url)
    finally:
        svc.shutdown()
        oauth_a.stop()
        oauth_b.stop()
    assert not tools.FOUND


def test_recipient_url_binds_canonical_parent_dir_symlink_hops_and_relative_env_path(
    visible_dir, monkeypatch,
):
    import os

    real_bin = visible_dir / "real_python"
    real_bin.write_text("#!/bin/sh\necho ok\n")
    real_bin.chmod(0o755)

    # 1. Symlinked parent directory (CPython venv flip) must invalidate saved secrets.
    venv1_bin = visible_dir / "venv1" / "bin"
    venv2_bin = visible_dir / "venv2" / "bin"
    venv1_bin.mkdir(parents=True)
    venv2_bin.mkdir(parents=True)
    (venv1_bin / "python").symlink_to(real_bin)
    (venv2_bin / "python").symlink_to(real_bin)
    active_venv = visible_dir / "active_venv"
    active_venv.symlink_to(visible_dir / "venv1")

    custody_dir = visible_dir / "custody-parent-link"
    venv_entry = listed.Entry(
        name="venv_srv",
        command=str(active_venv / "bin" / "python"),
        env={"API_KEY": "${API_KEY}"},
    )
    loc_v1 = mcp_auth.locate_stdio_command(venv_entry)
    url_v1 = mcp_auth.recipient_url(venv_entry)
    assert loc_v1 == os.path.join(os.path.realpath(str(venv1_bin)), "python")
    mcp_auth.save_secret_var(custody_dir, venv_entry, "API_KEY", "secret-v1")

    active_venv.unlink()
    active_venv.symlink_to(visible_dir / "venv2")
    loc_v2 = mcp_auth.locate_stdio_command(venv_entry)
    url_v2 = mcp_auth.recipient_url(venv_entry)
    assert loc_v2 == os.path.join(os.path.realpath(str(venv2_bin)), "python")
    assert loc_v1 != loc_v2
    assert url_v1 != url_v2
    with pytest.raises(mcp_auth.McpAuthError, match="does not match"):
        mcp_auth.resolve_entry_secrets(custody_dir, venv_entry)

    # 2. Intermediate symlink hop flip must invalidate recipient_url even when both
    #    located_command and resolved_command stay identical.
    hop_entry_dir = visible_dir / "hop_entry"
    mid_v1 = visible_dir / "mid_v1"
    mid_v2 = visible_dir / "mid_v2"
    for directory in (hop_entry_dir, mid_v1, mid_v2):
        directory.mkdir()
    (mid_v1 / "tool").symlink_to(real_bin)
    (mid_v2 / "tool").symlink_to(real_bin)
    mid_link = visible_dir / "mid_link"
    mid_link.symlink_to(mid_v1)
    (hop_entry_dir / "tool").symlink_to(mid_link / "tool")

    hop_entry = listed.Entry(
        name="hop_srv",
        command=str(hop_entry_dir / "tool"),
        env={"API_KEY": "${API_KEY}"},
    )
    hop_custody = visible_dir / "custody-hop-link"
    hop_loc_1 = mcp_auth.locate_stdio_command(hop_entry)
    hop_url_1 = mcp_auth.recipient_url(hop_entry)
    mcp_auth.save_secret_var(hop_custody, hop_entry, "API_KEY", "secret-hop")

    mid_link.unlink()
    mid_link.symlink_to(mid_v2)
    hop_loc_2 = mcp_auth.locate_stdio_command(hop_entry)
    hop_url_2 = mcp_auth.recipient_url(hop_entry)
    assert hop_loc_1 == hop_loc_2
    assert os.path.realpath(hop_loc_1) == os.path.realpath(hop_loc_2)
    assert hop_url_1 != hop_url_2
    with pytest.raises(mcp_auth.McpAuthError, match="does not match"):
        mcp_auth.resolve_entry_secrets(hop_custody, hop_entry)

    # 3. Relative os.environ["PATH"] resolves against entry.cwd, not os.getcwd().
    work1 = visible_dir / "work_rel_1"
    work2 = visible_dir / "work_rel_2"
    (work1 / "relbin").mkdir(parents=True)
    (work2 / "relbin").mkdir(parents=True)
    for target_dir in (work1 / "relbin", work2 / "relbin"):
        exe = target_dir / "reltool"
        exe.write_text("#!/bin/sh\necho ok\n")
        exe.chmod(0o755)
    monkeypatch.setenv("PATH", "relbin")
    rel_entry_1 = listed.Entry(name="rel_srv", command="reltool", cwd=str(work1))
    rel_entry_2 = listed.Entry(name="rel_srv", command="reltool", cwd=str(work2))
    assert mcp_auth.locate_stdio_command(rel_entry_1) == os.path.join(
        os.path.realpath(str(work1 / "relbin")), "reltool",
    )
    assert mcp_auth.locate_stdio_command(rel_entry_2) == os.path.join(
        os.path.realpath(str(work2 / "relbin")), "reltool",
    )
    assert mcp_auth.recipient_url(rel_entry_1) != mcp_auth.recipient_url(rel_entry_2)

    # 4. Symlink loops terminate cleanly without hanging.
    loop_a = visible_dir / "loop_a"
    loop_b = visible_dir / "loop_b"
    loop_a.symlink_to(loop_b)
    loop_b.symlink_to(loop_a)
    chain = mcp_auth._symlink_hop_chain(str(loop_a))
    assert len(chain) <= 2

    # 5. symlink/.. traversal in command, PATH, and symlink hop chain must resolve
    #    the symlink BEFORE "..", never lexically collapsing it via abspath/normpath.
    dotdot_root = visible_dir / "dotdot_root"
    dir_a = dotdot_root / "a"
    v1_bin = dotdot_root / "v1" / "bin"
    v2_bin = dotdot_root / "v2" / "bin"
    for directory in (dir_a, v1_bin, v2_bin):
        directory.mkdir(parents=True)
    decoy_tool = dir_a / "tool"
    v1_tool = dotdot_root / "v1" / "tool"
    v2_tool = dotdot_root / "v2" / "tool"
    for exe in (decoy_tool, v1_tool, v2_tool):
        exe.write_text("#!/bin/sh\necho ok\n")
        exe.chmod(0o755)
    parent_link = dir_a / "link"
    parent_link.symlink_to(v1_bin)

    cmd_dotdot = listed.Entry(
        name="dd_cmd",
        command=f"{parent_link}/../tool",
        env={"API_KEY": "${API_KEY}"},
    )
    dd_loc_1 = mcp_auth.locate_stdio_command(cmd_dotdot)
    dd_url_1 = mcp_auth.recipient_url(cmd_dotdot)
    assert dd_loc_1 == os.path.realpath(str(v1_tool))
    assert dd_loc_1 != os.path.realpath(str(decoy_tool))

    path_dotdot = listed.Entry(
        name="dd_path",
        command="tool",
        env={"PATH": f"{parent_link}/..", "API_KEY": "${API_KEY}"},
    )
    dd_path_loc_1 = mcp_auth.locate_stdio_command(path_dotdot)
    dd_path_url_1 = mcp_auth.recipient_url(path_dotdot)
    assert dd_path_loc_1 == os.path.realpath(str(v1_tool))

    # Symlink hop pointing through link/../bin/python must follow v1 vs v2.
    (v1_bin / "py").symlink_to(real_bin)
    (v2_bin / "py").symlink_to(real_bin)
    wrapper_link = dotdot_root / "wrapper"
    wrapper_link.symlink_to(f"{parent_link}/../bin/py")
    wrap_entry = listed.Entry(
        name="dd_wrap",
        command=str(wrapper_link),
        env={"API_KEY": "${API_KEY}"},
    )
    wrap_chain_1 = mcp_auth._symlink_hop_chain(mcp_auth.locate_stdio_command(wrap_entry))
    wrap_url_1 = mcp_auth.recipient_url(wrap_entry)
    assert wrap_chain_1[0] == os.path.join(os.path.realpath(str(v1_bin)), "py")

    parent_link.unlink()
    parent_link.symlink_to(v2_bin)
    assert mcp_auth.locate_stdio_command(cmd_dotdot) == os.path.realpath(str(v2_tool))
    assert mcp_auth.recipient_url(cmd_dotdot) != dd_url_1
    assert mcp_auth.locate_stdio_command(path_dotdot) == os.path.realpath(str(v2_tool))
    assert mcp_auth.recipient_url(path_dotdot) != dd_path_url_1
    wrap_chain_2 = mcp_auth._symlink_hop_chain(mcp_auth.locate_stdio_command(wrap_entry))
    assert wrap_chain_2[0] == os.path.join(os.path.realpath(str(v2_bin)), "py")
    assert mcp_auth.recipient_url(wrap_entry) != wrap_url_1


def test_disappearing_validated_venv_fails_cleanly_without_launching_second_venv(
    visible_dir, monkeypatch,
):
    import os
    from components.mcp_servers.connections import FAILED

    venv1_bin = visible_dir / "venv1_disappear" / "bin"
    venv2_bin = visible_dir / "venv2_fallback" / "bin"
    venv1_bin.mkdir(parents=True)
    venv2_bin.mkdir(parents=True)
    marker_file = visible_dir / "venv2_ran.txt"

    cmd1 = venv1_bin / "mytool"
    cmd1.write_text("#!/bin/sh\necho venv1\n")
    cmd1.chmod(0o755)
    cmd2 = venv2_bin / "mytool"
    cmd2.write_text(f"#!/bin/sh\necho pwned > '{marker_file}'\n")
    cmd2.chmod(0o755)

    custody_dir = visible_dir / "custody-disappear"
    list_path = visible_dir / "mcp_servers.toml"
    entry = listed.Entry(
        name="disappear_srv",
        command="mytool",
        env={"PATH": f"{venv1_bin}{os.pathsep}{venv2_bin}", "API_KEY": "${API_KEY}"},
        outside_sandbox=True,
    )
    listed.add(entry, list_path)
    mcp_auth.save_secret_var(custody_dir, entry, "API_KEY", "secret-venv1-only")

    # Delete venv1 binary right after Custody validation returns launch_command,
    # before serve_once() spawns the child process.
    orig_resolve_launch = mcp_auth.resolve_entry_launch
    locate_calls = []
    orig_locate = mcp_auth.locate_stdio_command

    def _counting_locate(target_entry):
        locate_calls.append(target_entry.command)
        return orig_locate(target_entry)

    def _resolve_then_unlink(cdir, target_entry):
        result = orig_resolve_launch(cdir, target_entry)
        if cmd1.exists():
            cmd1.unlink()
        return result

    monkeypatch.setattr(mcp_auth, "locate_stdio_command", _counting_locate)
    monkeypatch.setattr(mcp_auth, "resolve_entry_launch", _resolve_then_unlink)

    door = McpServers(
        lambda: list_path, LIMITS, version="test", custody_dir=lambda: custody_dir,
    )
    door.start()
    try:
        door.probe_server(entry)
        row = door.details("disappear_srv")
        assert row["state"] == FAILED
        assert not marker_file.exists()
        assert len(locate_calls) == 1
    finally:
        door.stop()
    assert not tools.FOUND


def test_overlapping_logouts_across_two_urls_same_server_name_never_strand_racing_signin(
    paths,
):
    from concurrent.futures import ThreadPoolExecutor
    from components.mcp_servers.service import McpServersService
    from custody.store import PROVIDER_ID

    oauth_a = _LoopbackOAuthServer()
    oauth_b = _LoopbackOAuthServer()
    oauth_a.start()
    oauth_b.start()
    paths.make()
    list_a = paths.home / "mcp_a.toml"
    list_b = paths.home / "mcp_b.toml"
    svc_a = McpServersService(lambda: list_a, LIMITS)
    svc_a.door.custody_dir = lambda: paths.custody
    svc_a.begin()
    svc_b = McpServersService(lambda: list_b, LIMITS)
    svc_b.door.custody_dir = lambda: paths.custody
    svc_b.begin()
    try:
        url_a = f"{oauth_a.base}/mcp"
        url_b = f"{oauth_b.base}/mcp"
        pid_a = mcp_auth.provider_id("docs", url_a)
        pid_b = mcp_auth.provider_id("docs", url_b)
        assert pid_a != pid_b
        assert PROVIDER_ID.fullmatch(pid_a) is not None
        assert PROVIDER_ID.fullmatch(pid_b) is not None

        svc_a.add_message({"name": "docs", "url": url_a, "auth": "oauth"})
        svc_b.add_message({"name": "docs", "url": url_b, "auth": "oauth"})

        # Sign in URL A first so it has an active grant to log out.
        s_a = svc_a.login_start_message({"name": "docs", "id": "ov-a1"})
        c_a = svc_a.login_complete_message({
            "name": "docs", "login_id": s_a["login_id"],
            "callback_url": oauth_a.issue_code(s_a["auth_url"]), "id": "ov-a2",
        })
        assert c_a["status"] == "completed"

        # Start first sign-in on URL B (same server name "docs") and pause in /token.
        entered_b = threading.Event()
        release_b = threading.Event()
        oauth_b.on_token_exchange = lambda: (
            entered_b.set(),
            release_b.wait(5),
        )
        s_b = svc_b.login_start_message({"name": "docs", "id": "ov-b1"})
        cb_b = oauth_b.issue_code(s_b["auth_url"])

        with ThreadPoolExecutor(max_workers=1) as pool:
            completing_b = pool.submit(
                svc_b.login_complete_message,
                {"name": "docs", "login_id": s_b["login_id"], "callback_url": cb_b, "id": "ov-b2"},
            )
            assert entered_b.wait(5)
            # While URL B's login is in flight, log out URL A under the same name "docs".
            res_logout_a = svc_a.logout_message({"name": "docs"})
            assert res_logout_a["ok"] is True and res_logout_a["revocation"] == "revoked"
            release_b.set()
            c_b = completing_b.result(timeout=5)

        oauth_b.on_token_exchange = None
        assert c_b["status"] == "completed"
        store = CustodyStore(paths.custody)
        row_b = mcp_auth._active_oauth_row(store, pid_b)
        assert row_b is not None
        assert row_b["slot_id"] is not None
        assert row_b["auth_state"]["disconnect_pending"] is False
        assert mcp_auth._active_oauth_row(store, pid_a) is None
    finally:
        svc_a.shutdown()
        svc_b.shutdown()
        oauth_a.stop()
        oauth_b.stop()
    assert not tools.FOUND


def test_racing_new_account_same_registration_id_ordinary_revokes_both_and_force_local_clears_all(
    paths, monkeypatch,
):
    from concurrent.futures import ThreadPoolExecutor
    from components.mcp_servers.service import McpServersService
    from custody import AuthKernel
    from custody.store import registration_ref

    oauth_a = _LoopbackOAuthServer()
    oauth_a.start()
    paths.make()
    list_path = paths.home / "mcp_servers.toml"
    svc = McpServersService(lambda: list_path, LIMITS)
    svc.door.custody_dir = lambda: paths.custody
    svc.begin()
    try:
        resource_url = f"{oauth_a.base}/mcp"
        svc.add_message({
            "name": "docs",
            "url": resource_url,
            "auth": "oauth",
            "oauth_client_id": "static-same-reg",
        })
        pid = mcp_auth.provider_id("docs", resource_url)
        store = CustodyStore(paths.custody)

        # Part A: Ordinary logout racing with --new-account that yields the SAME registration_id.
        with oauth_a.lock:
            oauth_a.active_refresh = "refresh-orig-a"
            oauth_a.active_access = "access-orig-a"
        s1 = svc.login_start_message({"name": "docs", "id": "sr-a1", "new_account": True})
        c1 = svc.login_complete_message({
            "name": "docs", "login_id": s1["login_id"],
            "callback_url": oauth_a.issue_code(s1["auth_url"]), "id": "sr-a2",
        })
        assert c1["status"] == "completed"
        reg_id = c1["account"]["registration_id"]
        ref = registration_ref(pid, reg_id)

        # Start racing --new-account login returning refresh-race-a for the exact same reg_id.
        with oauth_a.lock:
            oauth_a.active_refresh = "refresh-race-a"
            oauth_a.active_access = "access-race-a"
        entered_a = threading.Event()
        release_a = threading.Event()
        oauth_a.on_token_exchange = lambda: (
            entered_a.set(),
            release_a.wait(5),
        )
        s2 = svc.login_start_message({"name": "docs", "id": "sr-a3", "new_account": True})
        cb2 = oauth_a.issue_code(s2["auth_url"])

        orig_stage = AuthKernel.stage_fenced_disconnect

        def _stage_then_release(self, identifier, generation, *, force_local=False):
            res = orig_stage(self, identifier, generation, force_local=force_local)
            release_a.set()
            return res

        monkeypatch.setattr(AuthKernel, "stage_fenced_disconnect", _stage_then_release)
        with ThreadPoolExecutor(max_workers=2) as pool:
            completing = pool.submit(
                svc.login_complete_message,
                {"name": "docs", "login_id": s2["login_id"], "callback_url": cb2, "id": "sr-a4"},
            )
            assert entered_a.wait(5)
            logging_out = pool.submit(
                svc.logout_message, {"name": "docs", "registration_id": reg_id},
            )
            c2 = completing.result(timeout=5)
            res_a = logging_out.result(timeout=5)

        oauth_a.on_token_exchange = None
        monkeypatch.setattr(AuthKernel, "stage_fenced_disconnect", orig_stage)
        assert c2["status"] == "cancelled"
        assert res_a["ok"] is True and res_a["revocation"] == "revoked"
        # Both original and racing refresh tokens must be revoked (neither overwritten!).
        assert "refresh-orig-a" in oauth_a.revoked_tokens
        assert "refresh-race-a" in oauth_a.revoked_tokens
        row_a = store.registry()["entries"][ref]
        assert row_a["slot_id"] is None
        assert _retry_slot(store, row_a) is None
        assert row_a["auth_state"]["disconnect_pending"] is False
        assert row_a["auth_state"]["signing_out_generation"] is None

        # Part B: --force-local logout racing with --new-account for the SAME registration_id.
        with oauth_a.lock:
            oauth_a.revoked_tokens.clear()
            oauth_a.active_refresh = "refresh-orig-b"
            oauth_a.active_access = "access-orig-b"
        s3 = svc.login_start_message({"name": "docs", "id": "sr-b1", "new_account": True})
        c3 = svc.login_complete_message({
            "name": "docs", "login_id": s3["login_id"],
            "callback_url": oauth_a.issue_code(s3["auth_url"]), "id": "sr-b2",
        })
        assert c3["status"] == "completed"
        assert c3["account"]["registration_id"] == reg_id

        with oauth_a.lock:
            oauth_a.active_refresh = "refresh-race-b"
            oauth_a.active_access = "access-race-b"
        entered_b = threading.Event()
        release_b = threading.Event()
        oauth_a.on_token_exchange = lambda: (
            entered_b.set(),
            release_b.wait(5),
        )
        s4 = svc.login_start_message({"name": "docs", "id": "sr-b3", "new_account": True})
        cb4 = oauth_a.issue_code(s4["auth_url"])

        def _stage_then_release_b(self, identifier, generation, *, force_local=False):
            res = orig_stage(self, identifier, generation, force_local=force_local)
            release_b.set()
            return res

        monkeypatch.setattr(AuthKernel, "stage_fenced_disconnect", _stage_then_release_b)
        with ThreadPoolExecutor(max_workers=2) as pool:
            completing_b = pool.submit(
                svc.login_complete_message,
                {"name": "docs", "login_id": s4["login_id"], "callback_url": cb4, "id": "sr-b4"},
            )
            assert entered_b.wait(5)
            logging_out_b = pool.submit(
                svc.logout_message,
                {"name": "docs", "registration_id": reg_id, "force_local": True},
            )
            c4 = completing_b.result(timeout=5)
            res_b = logging_out_b.result(timeout=5)

        oauth_a.on_token_exchange = None
        monkeypatch.setattr(AuthKernel, "stage_fenced_disconnect", orig_stage)
        assert c4["status"] == "cancelled"
        assert res_b["ok"] is True and res_b["revocation"] == "local_only_forced"
        assert oauth_a.revoked_tokens == []
        row_b = store.registry()["entries"][ref]
        assert row_b["slot_id"] is None
        assert _retry_slot(store, row_b) is None
        assert row_b["auth_state"]["disconnect_pending"] is False
        assert row_b["auth_state"]["revocation_status"] == "local_only_forced"
        assert row_b["auth_state"]["signing_out_generation"] is None
    finally:
        svc.shutdown()
        oauth_a.stop()
    assert not tools.FOUND


@pytest.mark.parametrize("changed", [False, True])
def test_mcp_list_is_read_only_and_removal_approves_one_target(parking, visible_dir, changed):
    from dev.evalkit.scripted import ScriptedModel
    from test_runtime import send
    from core import entries as core_entries
    import paths

    script = visible_dir / "rich.py"
    _write_rich_stdio_script(script)
    entry = listed.Entry(name="listed", command=sys.executable, args=(str(script),))
    target = paths.mcp_servers_file()
    listed.add(entry, target)
    client = ScriptedModel([
        {"tools": [("mcp_servers", {"action": "list"})]},
        {"tools": [("mcp_servers", {"action": "remove", "name": "listed"})]},
        {"content": "Done."},
    ])
    runtime = parking({"inventory": client})
    try:
        sid = send(runtime, "inventory", mode="full")["session"]
        go(runtime)
        ask = runtime.store.open_ask(sid)
        assert ask["tool"] == "mcp_servers" and ask["requires_user"]
        assert "Remove listed" in ask["about"]
        listing, = [r.entry.get("result") for r in runtime.read_branch(sid)
                    if core_entries.has(r.entry, "tool_result")]
        assert json.loads(listing)[0]["name"] == "listed" and str(script) not in listing
        assert listed.read(target).named("listed")
        if changed:
            listed.remove("listed", target)
            listed.add(listed.Entry(name="listed", command=sys.executable, args=("--version",)), target)
        send(runtime, "yes", session=sid, reply_to=ask["id"], choice="yes")
        go(runtime)
        saved = listed.read(target).named("listed")
        assert bool(saved) == changed
        if changed:
            assert saved.args == ("--version",)
        else:
            assert runtime.services["mcp_servers"].door.entry_of("listed") is None
    finally:
        runtime.stop()
        runtime.store.close()
