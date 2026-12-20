"""Offline OAuth, account isolation and a namespaced local tool round trip."""

import base64
import hashlib
import json
import os
import re
import select
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx2
import openai
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

import assembly
import paths as zero_paths
from components.model import auth_providers, directory, features, servers
from components.model.auth_providers import OPENAI_SIWC
from custody import AuthKernel, CustodyStore, LoginManager, SignInError, oauth
from custody.store import registration_ref
from components.model.service import ModelService
from components.usage.hooks import BudgetLimit
from components.usage.spend import log_use, turn_use
from core import entries, replay, timeline, tools
from core.asking import PARK
from core.llm import (
    ModelAuthorizationError, QuotaExhausted, UnsupportedExecutionCondition, UnsupportedModelRequest, complete,
)
from dev.evalkit.scripted import ScriptedModel
from protocol import version
from server.main import build_runtime
from server.server import Server
from server.turn_runner import MAX_RESUMES
from sessions.log import Log


PROVIDER = OPENAI_SIWC.provider
MODEL = "openai_chatgpt/prism-pro"
FALLBACK_MODEL = "openai_chatgpt/prism"
CLIENT_ID = "oaiapp_bound"
REVOKE = PROVIDER.issuer + "/api/accounts/oauth/revoke"
GRANT_SCOPES = "openid email resource.invoke chatgpt.tokens.use.direct"


def make_kernel(*, store=None, transport=None, adapter=OPENAI_SIWC):
    if isinstance(transport, httpx2.MockTransport) and adapter is OPENAI_SIWC:
        from components.model.providers.openai import CODEX_DIRECTORY

        primary = transport.handler

        def request(message):
            # The synthetic account serves its own primary directory. Exercise
            # the path where the supplementary Codex document is unavailable.
            if str(message.url) == CODEX_DIRECTORY:
                return httpx2.Response(404)
            return primary(message)

        transport.handler = request
    return AuthKernel(adapter.provider, store, owner="model", target=adapter.server_name, transport=transport)


def use_kernel(monkeypatch, kernel, adapter=OPENAI_SIWC):
    # Inference-only accounts can also use explicit user window settings.
    import tomllib

    config = zero_paths.models_file()
    settings = tomllib.loads(config.read_text(encoding="utf-8")) if config.exists() else {}
    for name in (adapter.server_name, "openai"):
        if name not in settings:
            with config.open("a", encoding="utf-8") as file:
                file.write(f'\n[{name}]\ncontext_window = 1050000\n')
    factory = auth_providers.kernel_for
    monkeypatch.setattr(auth_providers, "kernel_for", lambda selected: kernel if selected is adapter else factory(selected))


def account_ref(kernel, identifier):
    return registration_ref(kernel.provider.provider_id, identifier)


def account_entry(kernel, identifier):
    return kernel.store.entries()[account_ref(kernel, identifier)]


def activate_account(kernel, identifier):
    with kernel.store.changing(metadata_only=True) as change:
        provider = change.registry["providers"][kernel.provider.provider_id]
        kernel._commit(change, provider={**provider, "active_ref_id": account_ref(kernel, identifier)})


def expire_bearer_for(kernel, identifier):
    kernel._replace_grant(account_ref(kernel, identifier), {"refresh_at": 1})


def install_account(kernel, *, client_id=CLIENT_ID, subject="subject", scopes=GRANT_SCOPES,
                    seconds=3600, bearer="fixture-bearer", refresh="fixture-refresh", id_token=None,
                    agent_name_hint=None):
    _, generation, _ = kernel.start_registration(new_account=True)
    attempt = SimpleNamespace(generation=generation, bound=None, agent_name_hint=agent_name_hint,
                              lock=threading.Lock(), pending=lambda: True, finish=lambda *_: None)
    kernel_class = type(kernel)
    # Use the actual grant commit path with the identity a provider would have verified.
    with pytest.MonkeyPatch.context() as fixture:
        fixture.setattr(kernel, "_identity", lambda *_args, **_kwargs: {
            "sub": subject, "email": f"Account {subject}",
        })
        kernel_class._accept_grant(kernel, attempt, client_id, {
            "access_token": bearer, "refresh_token": refresh, "id_token": id_token,
            "expires_in": seconds, "scope": scopes,
        }, time.time())
    return oauth.registration_id(client_id, subject, None)


def test_status_reads_the_subscription_without_opening_or_refreshing_the_grant(paths, monkeypatch):
    for variable in servers.key_envs():
        monkeypatch.delenv(variable, raising=False)
    kernel = make_kernel()
    install_account(kernel)
    use_kernel(monkeypatch, kernel)
    monkeypatch.setattr(kernel, "access", lambda *args: pytest.fail("Passive Status opened the grant"))
    runtime = build_runtime(paths, model=MODEL)
    report = Server(runtime, paths).answer({"message": "server/status", "source": "cli"})
    assert report["ok"]
    assert [row["state"] for row in report["core"]] == ["live", "live"]
    assert "prism-pro" in report["core"][0]["detail"]
    assert all("fixture" not in str(row) for row in report["core"] + report["extensions"])


def provider_keys(key, kid):
    numbers = key.public_key().public_numbers()

    def encoded(number):
        return oauth._base64url(number.to_bytes((number.bit_length() + 7) // 8, "big"))

    return {"keys": [{"kid": kid, "kty": "RSA", "alg": "RS256",
                       "e": encoded(numbers.e), "n": encoded(numbers.n)}]}


def identity(key, *, kid="current", client_id=CLIENT_ID, nonce="fixture", **values):
    now = int(time.time())
    claims = {"iss": PROVIDER.issuer, "sub": "subject", "aud": client_id, "nonce": nonce,
              "email": "agent@example.test", "iat": now, "exp": now + 3600, **values}
    header = oauth._base64url(json.dumps({"alg": "RS256", "kid": kid}).encode())
    body = f"{header}.{oauth._base64url(json.dumps(claims).encode())}"
    signature = key.sign(body.encode(), padding.PKCS1v15(), hashes.SHA256())
    return f"{body}.{oauth._base64url(signature)}"


class Listener:
    """The boundary at bind/accept for the in-process callback tests."""

    server_port = 1457

    def __init__(self, address, handler):
        assert address == ("127.0.0.1", 0)
        self.closed = threading.Event()

    def handle_request(self):
        self.closed.wait(0.001)

    def server_close(self):
        self.closed.set()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.server_close()


def status_until_done(attempt):
    deadline = time.monotonic() + 1
    while (reply := attempt.status_reply())["status"] == "pending":
        assert time.monotonic() < deadline
        time.sleep(0.001)
    return reply


def callback(attempt, **fields):
    query = urlencode({"state": attempt.state, **fields})
    return attempt.callback(f"/auth/callback?{query}", attempt.authority)[0]


def test_pkce_verified_accounts_logout_and_local_custody(paths, monkeypatch):
    monkeypatch.setattr(oauth, "CallbackServer", Listener)
    monkeypatch.setattr("custody.store.Keyring", lambda *_a, **_kw: pytest.fail("test used the OS keyring"))
    signing_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    sent = []
    active = {}
    revoke_status = 200
    authorization_endpoint = PROVIDER.issuer + "/oauth/authorize"

    def provider(request):
        url = str(request.url)
        sent.append((url, parse_qs(request.content.decode())))
        if url == PROVIDER.discovery_url:
            return httpx2.Response(200, json={
                "issuer": PROVIDER.issuer, "revocation_endpoint": REVOKE,
                "authorization_endpoint": authorization_endpoint,
            })
        if url == PROVIDER.default_endpoints["jwks_uri"]:
            return httpx2.Response(200, json=provider_keys(signing_key, "current"))
        if url == REVOKE:
            assert not accounts.summary()["accounts"][-1]["signed_in"]
            return httpx2.Response(revoke_status)
        assert url == PROVIDER.default_endpoints["token_endpoint"]
        return httpx2.Response(200, json={
            "id_token": identity(signing_key, client_id=active["client_id"], nonce=active["attempt"].nonce,
                                 sub=active["subject"], workspace_id=active["workspace"]),
            "access_token": "fixture-bearer", "refresh_token": active["refresh_token"],
            "scope": active["scopes"], "expires_in": 3600,
        })

    accounts = make_kernel(transport=httpx2.MockTransport(provider))
    use_kernel(monkeypatch, accounts)
    service = ModelService()
    logins = service.login_manager(OPENAI_SIWC)

    def server_row():
        return next(row for row in service.servers_message({})["servers"]
                    if row["name"] == OPENAI_SIWC.server_name)

    def login(client_id, subject, workspace, *, scopes=GRANT_SCOPES, new_account=False,
              registration_id=None, refresh_token="fixture-refresh"):
        start = logins.start(registration_id, new_account=new_account)
        attempt = logins.find(start["login_id"])
        assert server_row()["pending_login"] == start
        active.update(attempt=attempt, client_id=client_id, subject=subject,
                      workspace=workspace, scopes=scopes, refresh_token=refresh_token)
        authorize = (PROVIDER.default_endpoints["authorization_endpoint"] if not sent
                     else authorization_endpoint)
        assert start["auth_url"].split("?", 1)[0] == authorize
        params = parse_qs(urlsplit(start["auth_url"]).query)
        assert start["redirect_uri"] == params["redirect_uri"][0]
        assert "id_token_hint" not in params
        assert params["code_challenge"] == [
            oauth._base64url(hashlib.sha256(attempt.verifier.encode()).digest())]
        assert params["code_challenge_method"] == ["S256"]
        assert callback(attempt, state="wrong", client_id=client_id, code="fixture-code") == 400
        assert callback(attempt, client_id=client_id, code="fixture-code") == 200
        assert callback(attempt, client_id=client_id, code="fixture-code") == 409
        status = status_until_done(attempt)
        assert "pending_login" not in server_row()
        return params, status

    fresh, status = login(CLIENT_ID, "subject", "workspace-one")
    assert status["status"] == "completed"
    host_id, = fresh["ext_agent_host_id"]
    assert re.fullmatch(r"urn:uuid:[0-9a-f-]{36}", host_id)
    assert fresh["client_id"] == ["dynamic_agent_client"] and fresh["agent_name_hint"] == [zero_paths.agent_name_hint()]
    exchange = next(body for url, body in sent if url == PROVIDER.default_endpoints["token_endpoint"])
    assert exchange["redirect_uri"] == fresh["redirect_uri"]
    assert exchange["client_id"] == [CLIENT_ID] and exchange["resource"] == [PROVIDER.resource]
    first, _ = accounts.access()
    _, status = login("oaiapp_other", "other", "workspace-two", new_account=True,
                      scopes="openid", refresh_token=None)
    assert status["status"] == "completed"
    assert not accounts.summary()["account"]["scopes_ok"]
    with pytest.raises(SignInError, match="approve ChatGPT plan usage"):
        accounts.access()
    assert len(accounts.summary()["accounts"]) == 2
    assert accounts.logout() == "revoked"
    assert sent[-1] == (REVOKE, {"client_id": ["oaiapp_other"], "token": ["fixture-bearer"],
                                 "token_type_hint": ["access_token"]})
    again, status = login(CLIENT_ID, "different", "workspace-one", registration_id=first)
    assert status["status"] == "failed"
    assert again["ext_agent_host_id"] == [host_id] and again["client_id"] == [CLIENT_ID]
    assert "agent_name_hint" not in again
    saved = (accounts.store.directory / "auth.json").read_bytes()
    _, status = login(CLIENT_ID, "subject", None, registration_id=first)
    assert status["status"] == "failed"
    assert "account and workspace saved" in status["login_error"]
    assert (accounts.store.directory / "auth.json").read_bytes() == saved
    _, status = login(CLIENT_ID, "subject", "workspace-one", registration_id=first)
    assert status["status"] == "completed" and accounts.active_id() == first
    assert (accounts.store.directory / "auth.json").stat().st_mode & 0o777 == 0o600
    assert accounts.logout() == "revoked"
    assert sent[-1] == (REVOKE, {"client_id": [CLIENT_ID], "token": ["fixture-refresh"],
                                  "token_type_hint": ["refresh_token"]})
    after = make_kernel(transport=accounts.transport)
    assert after.store.registry()["providers"][PROVIDER.provider_id]["ext_agent_host_id"] == host_id
    assert after.store.get_secret(account_ref(after, first)) is None
    assert after.summary()["account"] is None and first in {row["registration_id"] for row in after.summary()["accounts"]}
    assert "fixture-bearer" not in repr(after.summary())
    _, status = login(CLIENT_ID, "subject", "workspace-one", registration_id=first)
    assert status["status"] == "completed"
    revoke_status = 403
    assert accounts.logout() == "pending_remote_confirmation"


def test_redirected_home_without_explicit_custody_skips_keyring(tmp_path, monkeypatch):
    monkeypatch.setattr("pwd.getpwuid", lambda uid: SimpleNamespace(pw_dir=str(tmp_path / "account")))
    monkeypatch.setenv("HOME", str(tmp_path / "redirected"))
    monkeypatch.delenv("ZERO_HOME")
    monkeypatch.delenv("ZERO_CUSTODY_BACKEND")
    monkeypatch.setattr("custody.store.Keyring", lambda *_args, **_kwargs: pytest.fail("used the OS keyring"))
    assert CustodyStore("/var/lib/example/custody")._desktop_keyring() is None


def test_real_loopback_listener_rejects_wrong_state_and_releases_on_replace_and_cancel(paths):
    logins = LoginManager(make_kernel())
    start = logins.start()
    attempt = logins.find(start["login_id"])
    assert attempt.listener.server_address[0] == "127.0.0.1"
    if hasattr(socket, "SO_REUSEPORT"):
        assert not attempt.listener.socket.getsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT)
    try:
        with httpx2.Client(timeout=1, trust_env=False) as browser:
            assert browser.get(start["redirect_uri"], params={"state": "wrong"}).status_code == 400
            assert attempt.status_reply()["status"] == "pending"
            replacement = logins.start(replace=True)
            assert replacement["redirect_uri"] != start["redirect_uri"]
            with pytest.raises((httpx2.ConnectError, httpx2.ReadError, httpx2.RemoteProtocolError)):
                browser.get(start["redirect_uri"])
            assert browser.get(
                replacement["redirect_uri"], params={"state": "wrong"},
            ).status_code == 400
    finally:
        logins.cancel_all()
    assert attempt.status_reply()["status"] == "cancelled"
    assert attempt.listener.socket.fileno() == -1
    assert logins.find(replacement["login_id"]).listener.socket.fileno() == -1


def test_login_protocol_keeps_start_reply_only_in_memory(paths, monkeypatch):
    assert oauth.LOGIN_SECONDS == 600
    monkeypatch.setattr(oauth, "CallbackServer", Listener)
    accounts = make_kernel()
    use_kernel(monkeypatch, accounts)
    runtime = build_runtime(paths, model=MODEL, mcp_servers=None)
    try:
        server = Server(runtime, paths)
        message = {"message": "model/server/login_start", "id": "sign-in", "new_account": True}
        start = server.reply_to(message["message"], message, version.PROTOCOL)
        assert start["ok"] and start["auth_url"].startswith(PROVIDER.issuer)
        assert server.reply_to(message["message"], message, version.PROTOCOL) == start
        assert runtime.store.message_reply("sign-in") is None
        status = server.answer({"message": "model/server/login_status", "login_id": start["login_id"]})
        assert status["status"] == "pending" and "auth_url" not in status

        another = {"message": message["message"], "id": "another"}
        conflict = server.reply_to(another["message"], another, version.PROTOCOL)
        assert not conflict["ok"] and "already in progress" in conflict["error"]
        invalid = server.reply_to(another["message"], {**another, "replace": "true"}, version.PROTOCOL)
        assert not invalid["ok"] and "boolean" in invalid["error"]
        listed = server.answer({"message": "model/server/list"})
        row = next(row for row in listed["servers"] if row["name"] == OPENAI_SIWC.server_name)
        assert row["account"] is None and row["auth"] == OPENAI_SIWC.auth_id
        assert row["not_ready_reason"] == PROVIDER.signed_out
        assert row["pending_login"] == {key: value for key, value in start.items() if key != "ok"}
        assert all("pending_login" not in other for other in listed["servers"] if other is not row)
        assert "accounts" in row

        replace_request = {**another, "replace": True}
        replacement = server.reply_to(another["message"], replace_request, version.PROTOCOL)
        assert replacement["ok"] and replacement["login_id"] != start["login_id"]
        assert server.reply_to(another["message"], replace_request, version.PROTOCOL) == replacement
        assert not server.reply_to(another["message"], another, version.PROTOCOL)["ok"]
        assert server.reply_to(message["message"], message, version.PROTOCOL) == start
        cancelled = server.answer({"message": "model/server/login_cancel", "login_id": start["login_id"]})
        assert cancelled["status"] == "cancelled"
        rows = server.answer({"message": "model/server/list"})["servers"]
        assert next(row for row in rows if row["name"] == OPENAI_SIWC.server_name)["pending_login"] == {
            key: value for key, value in replacement.items() if key != "ok"
        }
        cancelled = server.answer({
            "message": "model/server/login_cancel", "login_id": replacement["login_id"],
        })
        assert cancelled["status"] == "cancelled"
        assert all("pending_login" not in row for row in server.answer({
            "message": "model/server/list",
        })["servers"])
    finally:
        runtime.stop()
        runtime.store.close()


def test_replace_preserves_the_pending_account_choice(paths, monkeypatch):
    monkeypatch.setattr(oauth, "CallbackServer", Listener)
    accounts = make_kernel()
    previous = install_account(accounts)
    active = install_account(accounts, client_id="oaiapp_active", subject="active")
    logins = LoginManager(accounts)
    try:
        logins.start(previous)
        for _ in range(2):
            reply = logins.start(replace=True)
            fields = parse_qs(urlsplit(reply["auth_url"]).query)
            assert fields["client_id"] == [CLIENT_ID]
        reply = logins.start(active, replace=True)
        assert parse_qs(urlsplit(reply["auth_url"]).query)["client_id"] == ["oaiapp_active"]
        logins.start(new_account=True, replace=True)
        reply = logins.start(replace=True)
        assert parse_qs(urlsplit(reply["auth_url"]).query)["client_id"] == ["dynamic_agent_client"]
    finally:
        logins.cancel_all()


@pytest.mark.parametrize("choice", ["target_b", "new_account"])
def test_concurrent_untargeted_replace_preserves_inflight_starting_account_choice(paths, monkeypatch, choice):
    monkeypatch.setattr(oauth, "CallbackServer", Listener)
    accounts = make_kernel()
    account_b = install_account(accounts, client_id=CLIENT_ID, subject="subject-b")
    install_account(accounts, client_id="oaiapp_active", subject="active-a")
    logins = LoginManager(accounts)
    first_starting = threading.Event()
    release_first = threading.Event()
    original_start_registration = accounts.start_registration

    def gated_start_registration(registration_id=None, new_account=False):
        if not first_starting.is_set():
            first_starting.set()
            assert release_first.wait(5)
        return original_start_registration(registration_id, new_account)

    monkeypatch.setattr(accounts, "start_registration", gated_start_registration)
    try:
        with ThreadPoolExecutor(max_workers=1) as workers:
            if choice == "target_b":
                first = workers.submit(logins.start, account_b)
                expected_client_id = CLIENT_ID
            else:
                first = workers.submit(logins.start, new_account=True)
                expected_client_id = "dynamic_agent_client"
            try:
                assert first_starting.wait(3)
                assert logins.pending_login() is None
                replacement = logins.start(replace=True)
            finally:
                release_first.set()
            with pytest.raises(SignInError, match="Sign-in was cancelled"):
                first.result(timeout=3)
        fields = parse_qs(urlsplit(replacement["auth_url"]).query)
        assert fields["client_id"] == [expected_client_id]
        assert logins.pending_ids() == [replacement["login_id"]]
    finally:
        logins.cancel_all()


def test_concurrent_untargeted_replace_inherits_resolved_active_account_across_peer_switch(paths, monkeypatch):
    monkeypatch.setattr(oauth, "CallbackServer", Listener)
    provider = replace(PROVIDER, default_endpoints={})
    discovery_started = threading.Event()
    discovery_release = threading.Event()
    calls = 0

    def service(request):
        nonlocal calls
        assert str(request.url) == provider.discovery_url
        calls += 1
        if calls == 1:
            discovery_started.set()
            assert discovery_release.wait(5)
        return httpx2.Response(200, json={
            "issuer": provider.issuer,
            "authorization_endpoint": provider.issuer + "/oauth/authorize",
            "token_endpoint": provider.issuer + "/oauth/token",
            "jwks_uri": provider.issuer + "/.well-known/jwks.json",
        })

    accounts = AuthKernel(provider, store=CustodyStore(), transport=httpx2.MockTransport(service))
    peer = AuthKernel(provider, store=CustodyStore(accounts.store.directory), transport=accounts.transport)
    account_a = install_account(accounts, client_id="oaiapp_a", subject="subject-a")
    account_b = install_account(accounts, client_id="oaiapp_b", subject="subject-b")
    assert accounts.active_id() == account_b

    logins = LoginManager(accounts)
    try:
        with ThreadPoolExecutor(max_workers=1) as workers:
            first = workers.submit(logins.start)
            try:
                assert discovery_started.wait(3)
                peer.use_account(account_a)
                assert peer.active_id() == account_a
                replacement = logins.start(replace=True)
            finally:
                discovery_release.set()
            with pytest.raises(SignInError, match="Sign-in was cancelled"):
                first.result(timeout=3)
        fields = parse_qs(urlsplit(replacement["auth_url"]).query)
        assert fields["client_id"] == ["oaiapp_b"]
        assert logins.pending_ids() == [replacement["login_id"]]
    finally:
        logins.cancel_all()


def test_failed_replacement_keeps_the_existing_callback_open(paths, monkeypatch):
    monkeypatch.setattr(oauth, "CallbackServer", Listener)
    logins = LoginManager(make_kernel())
    start = logins.start()
    attempt = logins.find(start["login_id"])

    def bind(*_):
        raise OSError("no callback port available")

    try:
        monkeypatch.setattr(oauth, "CallbackServer", bind)
        with pytest.raises(SignInError, match="Could not bind"):
            logins.start(replace=True)
        assert logins.pending_ids() == [start["login_id"]]
        assert not attempt.listener.closed.is_set()
    finally:
        logins.cancel_all()


@pytest.mark.parametrize("injected", [False, True], ids=["environment", "mock-transport"])
def test_siwc_only_uses_environment_proxies_without_an_injected_transport(monkeypatch, injected):
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.example.test:8080")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example.test:8080")
    monkeypatch.setenv("NO_PROXY", "direct.example.test")
    for variable in ("http_proxy", "https_proxy", "no_proxy"):
        monkeypatch.delenv(variable, raising=False)
    requested = []

    def provider(request):
        requested.append(str(request.url))
        if request.method == "POST":
            assert request.headers["Authorization"] == "Bearer fixture-bearer"
            assert request.headers["x-openai-chatpass-test"] == "codex-direct"
            assert "OpenAI-Organization" not in request.headers and "OpenAI-Project" not in request.headers
        return httpx2.Response(302, headers={"Location": "https://elsewhere.example.test"})

    transport = httpx2.MockTransport(provider) if injected else None
    accounts = make_kernel(transport=transport)
    monkeypatch.setattr(accounts, "access", lambda **_: ("registration", "fixture-bearer"))
    with accounts.http() as oauth_client, OPENAI_SIWC.responses_client(
        accounts, "registration", "fixture-bearer", 1,
    ) as sdk:
        responses = sdk._client
        for client, url in ((oauth_client, PROVIDER.discovery_url), (responses, PROVIDER.resource + "/responses")):
            assert client.trust_env is not injected
            assert client.follow_redirects is False
            selected = client._transport_for_url(httpx2.URL(url))
            if injected:
                assert selected is transport
            else:
                assert selected is not client._transport
                direct = client._transport_for_url(httpx2.URL("https://direct.example.test"))
                assert direct is client._transport
        if injected:
            assert oauth_client.get(PROVIDER.discovery_url).status_code == 302
            assert responses.post(PROVIDER.resource + "/responses", headers={
                "OpenAI-Organization": "fixture-org", "OpenAI-Project": "fixture-project",
            }).status_code == 302
            with pytest.raises(httpx2.RequestError, match="scoped to Responses"):
                responses.post("https://elsewhere.example.test/v1/responses")
            with pytest.raises(httpx2.RequestError, match="scoped to Responses"):
                responses.get(PROVIDER.resource + "/responses")
            assert requested == [PROVIDER.discovery_url, PROVIDER.resource + "/responses"]


def test_discovery_rejects_foreign_origins_and_refresh_survives_rotated_jwks(paths):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    keys = provider_keys(key, "rotated")
    renewals = []
    jwks_reads = 0

    def provider(request):
        nonlocal jwks_reads
        url = str(request.url)
        if url == PROVIDER.discovery_url:
            return httpx2.Response(200, json={})
        if url == PROVIDER.default_endpoints["jwks_uri"]:
            jwks_reads += 1
            if jwks_reads == 1:
                return httpx2.Response(503)
            return httpx2.Response(200, json={"keys": []} if jwks_reads == 2 else keys)
        assert url == PROVIDER.default_endpoints["token_endpoint"]
        renewals.append(parse_qs(request.content.decode())["refresh_token"][0])
        return httpx2.Response(200, json={
            "access_token": "renewed-bearer", "refresh_token": f"rotated-{len(renewals)}",
            "id_token": identity(key, kid="rotated"), "expires_in": 3600,
        })

    accounts = make_kernel(transport=httpx2.MockTransport(provider))
    registration_id = install_account(accounts, seconds=3600)
    expire_bearer_for(accounts, registration_id)
    with pytest.raises(SignInError, match="could not reach"):
        accounts.access()
    assert accounts.store.get_secret(account_ref(accounts, registration_id))["refresh_token"] == "rotated-1"
    assert accounts.access() == (registration_id, "renewed-bearer")
    assert renewals == ["fixture-refresh", "rotated-1"] and jwks_reads == 3
    foreign = make_kernel(transport=httpx2.MockTransport(
        lambda request: httpx2.Response(200, json={"token_endpoint": "https://other.test/token"})))
    with pytest.raises(SignInError, match="untrusted endpoint"):
        foreign.discovery()


def refresh_provider(request, count):
    if str(request.url) == PROVIDER.discovery_url:
        return httpx2.Response(200, json={})
    assert str(request.url) == PROVIDER.default_endpoints["token_endpoint"]
    assert parse_qs(request.content.decode())["refresh_token"] == ["fixture-refresh"]
    with Path(count).open("ab") as stream:
        stream.write(b"refresh\n")
    return httpx2.Response(200, json={
        "access_token": "renewed-bearer", "refresh_token": "rotated", "expires_in": 3600,
    })


def test_headless_reboot_refresh_is_single_flight_across_two_processes(paths):
    count = paths.home / "renewals"
    original = make_kernel()
    registration_id = install_account(original)
    expire_bearer_for(original, registration_id)
    assert (original.store.directory / "auth.local.json").stat().st_mode & 0o777 == 0o600
    del original

    src = Path(__file__).resolve().parents[3]
    env = {**os.environ, "ZERO_HOME": str(paths.home),
           "PYTHONPATH": os.pathsep.join((str(src), str(Path(__file__).parent)))}
    script = """
from test_siwc import make_kernel, refresh_provider
import httpx2
import json
import sys

kernel = make_kernel(transport=httpx2.MockTransport(lambda request: refresh_provider(request, sys.argv[1])))
assert kernel.require_ready() == sys.argv[2]
print("ready", flush=True)
assert input() == "go"
print(json.dumps(kernel.access()), flush=True)
"""
    processes = [subprocess.Popen([sys.executable, "-B", "-c", script, str(count), registration_id],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env)
                 for _ in range(2)]
    try:
        for process in processes:
            assert select.select([process.stdout], [], [], 5)[0]
            assert process.stdout.readline().strip() == "ready"
        for process in processes:
            process.stdin.write("go\n")
            process.stdin.flush()
        for process in processes:
            output, _ = process.communicate(timeout=5)
            assert process.returncode == 0
            assert json.loads(output) == [registration_id, "renewed-bearer"]
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
                process.wait()
    assert count.read_text() == "refresh\n"


def test_logout_fences_refresh_and_revokes_the_rotated_token(paths):
    refreshing = threading.Event()
    rotated = threading.Event()
    revoked = []

    def provider(request):
        url = str(request.url)
        if url == PROVIDER.discovery_url:
            return httpx2.Response(200, json={"revocation_endpoint": REVOKE})
        if url == REVOKE:
            assert accounts.summary()["account"] is None
            assert account_entry(accounts, registration_id)["slot_id"] is None
            revoked.append(parse_qs(request.content.decode())["token"])
            return httpx2.Response(200)
        assert url == PROVIDER.default_endpoints["token_endpoint"]
        refreshing.set()
        assert rotated.wait(2)
        return httpx2.Response(200, json={
            "access_token": "late-bearer", "refresh_token": "rotated-grant", "expires_in": 3600,
        })

    accounts = make_kernel(transport=httpx2.MockTransport(provider))
    registration_id = install_account(accounts)
    expire_bearer_for(accounts, registration_id)
    with ThreadPoolExecutor(max_workers=2) as workers:
        access = workers.submit(accounts.access)
        assert refreshing.wait(1)
        logout = workers.submit(accounts.logout)
        try:
            deadline = time.monotonic() + 1
            while accounts.summary()["account"]["signed_in"]:
                assert time.monotonic() < deadline
                time.sleep(0.001)
            with pytest.raises(SignInError, match="Sign in with ChatGPT"):
                accounts.access()
        finally:
            rotated.set()
        with pytest.raises(SignInError, match="active ChatGPT account changed"):
            access.result(timeout=2)
        assert logout.result(timeout=2) == "revoked"
    assert revoked == [["rotated-grant"]]


def event_stream(*events):
    return httpx2.Response(200, headers={"Content-Type": "text/event-stream"}, content="".join(
        f"data: {json.dumps(event)}\n\n"
        for event in ({"sequence_number": index, **item} for index, item in enumerate(events))
    ).encode())


def completed(text=None, output=None):
    result = {"type": "response.completed", "response": {
        "id": "res_1", "output": output or [], "usage": {
            "input_tokens": 50, "output_tokens": 5, "total_tokens": 55,
        },
    }}
    if text is None:
        return event_stream(result)
    return event_stream({
        "type": "response.output_text.delta", "delta": text,
        "content_index": 0, "output_index": 0, "item_id": "msg_1",
    }, result)


def response_message(text):
    return {
        "type": "message", "id": "msg_1", "role": "assistant", "status": "completed",
        "content": [{"type": "output_text", "text": text, "annotations": []}],
    }


def test_astra_literal_effort_executes_and_replays_a_local_namespaced_call(paths, tmp_path, monkeypatch):
    (tmp_path / "note.txt").write_text("Fixture read through ZERO.")
    requests = []
    calls = []
    roster = {"models": [
        {"slug": "hidden", "visibility": "hidden"},
        {"slug": "prism-pro", "display_name": "Astra", "visibility": "list",
         "supported_reasoning_levels": [{"effort": "xhigh"}, {"effort": "high"}]},
        {"slug": "prism-small", "visibility": "list"},
    ]}

    def provider(request):
        requests.append(str(request.url))
        assert request.headers["authorization"] == "Bearer fixture-bearer"
        if str(request.url) == PROVIDER.resource + "/models":
            return httpx2.Response(200, json=roster)
        assert str(request.url) == PROVIDER.resource + "/responses"
        assert request.headers["x-openai-chatpass-test"] == "codex-direct"
        body = json.loads(request.content)
        calls.append(body)
        assert body["reasoning"]["effort"] == "xhigh"
        assert body["store"] is False and body["stream"] is True
        assert not body.keys() & servers.APIS["responses"].SUBSCRIPTION_FIELDS_OMITTED
        assert len(body["tools"]) == 1 and body["tools"][0]["name"] == "zero"
        assert body["tools"][0]["description"] == "ZERO local tools."
        assert any(tool["name"] == "read_file" for tool in body["tools"][0]["tools"])
        if len(calls) == 1:
            return completed(output=[{
                "type": "reasoning", "id": "rs_1", "summary": [],
                "encrypted_content": "fixture-reasoning",
            }, {
                "type": "function_call", "name": "read_file", "namespace": "zero",
                "id": "fc_1", "call_id": "call_1", "arguments": '{"path":"note.txt"}',
            }])
        call, result = [item for item in body["input"] if item["type"].startswith("function_call")]
        assert call["call_id"] == result["call_id"] == "call_1"
        assert call["namespace"] == result["namespace"] == "zero"
        assert "Fixture read through ZERO." in result["output"]
        assert any(item.get("encrypted_content") == "fixture-reasoning" for item in body["input"])
        return completed("Observed the note.")

    accounts = make_kernel(transport=httpx2.MockTransport(provider))
    use_kernel(monkeypatch, accounts)
    install_account(accounts)
    runtime = build_runtime(paths, model=MODEL, mcp_servers=None)
    try:
        zero = Server(runtime, paths)
        assert zero.answer({"message": "model/list", "server": OPENAI_SIWC.server_name})["servers"][0]["models"] == [
            MODEL, "openai_chatgpt/prism-small"]
        session = zero.answer({
            "message": "session/submit", "text": "Read note.txt.", "id": "namespaced-turn",
            "source": "cli", "mode": "full", "workspace": str(tmp_path),
            "thinking_effort": "xhigh",
        })["session"]
        runtime.start()
        assert runtime.wait(timeout=3)
        records = zero.answer({"message": "session/read", "session": session})["records"]
        assert records[-1]["entry"]["fields"]["outcome"] == "answered", (
            runtime.read_branch(session)[-1].entry.get("error")
        )
        assert records[-1]["entry"]["fields"]["answer"] == "Observed the note."
        assert len(calls) == 2
        assert requests.count(PROVIDER.resource + "/models") >= 1
        assert not any("input_tokens" in url or "api/show" in url for url in requests)
        model_server, _ = servers.resolve(MODEL, refresh=False)
        assert features.effort_capability(MODEL, model_server, tools=True)["values"] == ["xhigh", "high"]
        assert model_server.context_window == 1_050_000
        assert model_server.price is None and model_server.reference_price is None
    finally:
        runtime.stop()
        runtime.store.close()


def test_switch_to_subscription_namespaces_saved_tool_calls_and_results(paths, tmp_path, monkeypatch):
    (tmp_path / "note.txt").write_text("Prior tool result.")
    paid_model = "openai/prism-small"
    paid_requests, subscription_requests = [], []

    def paid_provider(request):
        if request.url.path == "/v1/responses/input_tokens":
            return httpx2.Response(200, json={"input_tokens": 150})
        assert request.url.path == "/v1/responses"
        paid_requests.append(json.loads(request.content))
        if len(paid_requests) == 1:
            return completed(output=[{
                "type": "function_call", "name": "read_file", "id": "fc_1", "call_id": "call_1",
                "arguments": '{"path":"note.txt"}',
            }])
        return completed("Read the note.")

    def subscription_provider(request):
        if request.url.path == "/v1/models":
            return httpx2.Response(200, json={"models": []})
        assert request.url.path == "/v1/responses"
        subscription_requests.append(json.loads(request.content))
        return completed("I remember the note.")

    accounts = make_kernel(transport=httpx2.MockTransport(subscription_provider))
    use_kernel(monkeypatch, accounts)
    # Keep this offline mock-transport test from probing live /tokenize endpoints.
    monkeypatch.setattr(servers.Model, "_ask_count", lambda *a, **k: servers.NONE)
    install_account(accounts)
    http = httpx2.Client(transport=httpx2.MockTransport(paid_provider))
    with openai.OpenAI(api_key="fixture-paid", http_client=http, max_retries=0) as paid:
        def make_client(name, timeout, *, server):
            assert name == paid_model
            return paid

        monkeypatch.setattr(servers, "make_client", make_client)
        runtime = build_runtime(paths, model=paid_model, mcp_servers=None)
        try:
            zero = Server(runtime, paths)
            before = zero.answer({
                "message": "session/submit", "id": "before-switch", "text": "Read note.txt.",
                "source": "cli", "mode": "full", "workspace": str(tmp_path),
            })
            assert before["ok"] and before["admitted"], before
            session = before["session"]
            # Run each committed turn in order so worker scheduling cannot affect replay.
            row = runtime.store.next_queued(session)
            assert row is not None and row["id"] == "before-switch"
            runtime.run_turn(session, row)
            assert len(paid_requests) == 2
            assert zero.answer({"message": "session/set", "session": session, "model": MODEL})["ok"]
            after = zero.answer({
                "message": "session/submit", "session": session, "id": "after-switch",
                "text": "What did the note say?", "source": "cli",
            })
            assert after["ok"] and after["admitted"], after
            row = runtime.store.next_queued(session)
            assert row is not None and row["id"] == "after-switch"
            runtime.run_turn(session, row)
            body, = subscription_requests
            call, result = [item for item in body["input"]
                            if item["type"] in ("function_call", "function_call_output")]
            assert call["call_id"] == result["call_id"] == "call_1"
            assert call["namespace"] == result["namespace"] == "zero"
            assert "Prior tool result." in result["output"]
            records = zero.answer({"message": "session/read", "session": session})["records"]
            assert records[-1]["entry"]["fields"]["answer"] == "I remember the note."
        finally:
            runtime.stop()
            runtime.store.close()


def test_account_effort_aliases_are_normalized_before_selection_and_wire(paths, monkeypatch):
    roster = {"models": [{"slug": "prism-pro", "visibility": "list",
                          "supported_reasoning_levels": [
                              {"effort": "persistent"}, "ultra", "disabled", "high",
                          ]}]}
    accounts = make_kernel(transport=httpx2.MockTransport(
        lambda request: httpx2.Response(200, json=roster)))
    use_kernel(monkeypatch, accounts)
    install_account(accounts)
    server, _ = servers.resolve(MODEL, refresh=False)
    servers.subscription_directory(server)
    assert server.reported_efforts() == ["disabled", "high"]
    assert features.effort_capability(MODEL, server, tools=True)["values"] == ["disabled", "high"]
    assert features.request_effort(MODEL, server, None, tools=True) == "disabled"
    for value in ("ultra", "persistent"):
        assert not features.effort_support(MODEL, server, value, tools=True)
    roster["models"][0]["supported_reasoning_levels"] = ["high"]
    servers.subscription_directory(server)
    assert features.request_effort(MODEL, server, None, tools=True) is None


def test_account_directory_keeps_empty_reports_and_data_fallback(paths, monkeypatch):
    roster = {}
    accounts = make_kernel(transport=httpx2.MockTransport(
        lambda request: httpx2.Response(200, json=roster)))
    use_kernel(monkeypatch, accounts)
    first = install_account(accounts)
    server, _ = servers.resolve(MODEL, refresh=False)
    roster.update(models=[{"slug": "prism-pro", "visibility": "list",
                           "supported_reasoning_levels": []}])
    servers.read_directory(OPENAI_SIWC.server_name, servers.table()[OPENAI_SIWC.server_name])
    assert server.reported_efforts() == []
    roster.update(models=[], data=[{"id": "unlisted"}])
    assert servers.subscription_directory(server) == []
    assert server.reported_efforts() is None
    assert server.reasoning_efforts is None
    roster.clear()
    roster.update(data=[{"id": "prism-pro", "supported_reasoning_levels": ["high"]}])
    second = install_account(accounts, client_id="oaiapp_other", subject="other")
    assert first != second
    assert servers.subscription_directory(server)[0]["id"] == "prism-pro"
    assert server.reported_efforts() == ["high"]
    paid = servers.ModelServer("openai", servers.table()["openai"], "prism-pro", refresh=False)
    assert paid.reported_efforts() is None
    assert directory.connection_key(server.url, server.name, None, registration_id=first) != (
        directory.connection_key(server.url, server.name, None, registration_id=second))
    assert not any(svc.name == OPENAI_SIWC.server_name for svc in servers.utility_services(
        "search",
    ).values())


@pytest.mark.parametrize("fields", [{"namespace": "foreign"}, {"namespace": "zero", "async": True}])
def test_siwc_rejects_undeclared_conditions(paths, monkeypatch, fields):
    def provider(request):
        return completed(output=[{"type": "function_call", "call_id": "call_1",
                                  "name": "sample", "arguments": "{}", **fields}])

    accounts = make_kernel(transport=httpx2.MockTransport(provider))
    use_kernel(monkeypatch, accounts)
    install_account(accounts)
    server, served = servers.resolve(MODEL, refresh=False)
    schema = {"type": "function", "function": {"name": "sample"}}
    with servers.make_client(MODEL, 1, server=server) as client:
        with pytest.raises(UnsupportedExecutionCondition, match="wire_fields"):
            complete(server.api, client, served, (entries.root("text", "user", text="Hello"),),
                     tools=[schema], silence=1, **server.request_options())


@pytest.mark.parametrize("fields", [{}, {"namespace": None}, {"namespace": ""}],
                         ids=["absent", "null", "empty"])
def test_siwc_completed_call_requires_a_namespace(paths, tmp_path, monkeypatch, fields):
    def provider(request):
        if request.url.path == "/v1/models":
            return httpx2.Response(200, json={"models": []})
        call = {"type": "function_call", "name": "read_file", "arguments": '{"path":"note.txt"}',
                "id": "fc_1", "call_id": "call_1"}
        return event_stream(
            {"type": "response.output_item.added", "output_index": 0,
             "item": {**call, "namespace": "zero"}},
            {"type": "response.completed", "response": {"output": [{**call, **fields}]}},
        )

    accounts = make_kernel(transport=httpx2.MockTransport(provider))
    use_kernel(monkeypatch, accounts)
    install_account(accounts)
    executed = []
    run = tools.run

    def track(name, *args, **kwargs):
        executed.append(name)
        return run(name, *args, **kwargs)

    monkeypatch.setattr(tools, "run", track)
    runtime = build_runtime(paths, model=MODEL, mcp_servers=None)
    try:
        reply = Server(runtime, paths).answer({
            "message": "session/submit", "id": "missing-namespace", "text": "Read note.txt.",
            "source": "cli", "mode": "full", "workspace": str(tmp_path),
        })
        runtime.start()
        assert runtime.wait(timeout=3)
        records = runtime.read_branch(reply["session"])
        assert records[-1].entry.get("outcome") == "model_error"
        assert "namespace" in records[-1].entry.get("detail")
        assert executed == []
    finally:
        runtime.stop()
        runtime.store.close()


@pytest.mark.parametrize("request_kind", ["call_only", "mixed", "prepared"])
def test_siwc_without_tools_rejects_an_unsolicited_call(paths, monkeypatch, request_kind):
    bodies = []
    output = [{
        "type": "function_call", "name": "read_file", "namespace": "zero",
        "id": "fc_1", "call_id": "call_1", "arguments": '{"path":"note.txt"}',
    }]
    if request_kind != "call_only":
        output.insert(0, response_message("I read the file."))

    def provider(request):
        bodies.append(json.loads(request.content))
        assert not bodies[-1].get("tools")
        return completed(output=output)

    accounts = make_kernel(transport=httpx2.MockTransport(provider))
    use_kernel(monkeypatch, accounts)
    install_account(accounts)
    resolved = servers.resolve(MODEL, refresh=False)
    model = servers.Model(MODEL, resolved=resolved, timeout=1)
    conversation = (entries.root("text", "user", text="Read the file."),)
    prepared = model.prepare_request(conversation, []) if request_kind == "prepared" else None
    with pytest.raises(UnsupportedExecutionCondition, match="called a tool when tool calls were disabled"):
        model.call(conversation, [], prepared=prepared)
    assert len(bodies) == 1


@pytest.mark.parametrize("with_prepared_body", [False, True], ids=["direct", "prepared"])
@pytest.mark.parametrize("mixed", [False, True], ids=["call_only", "mixed"])
def test_siwc_tool_choice_none_rejects_calls_and_cannot_certify(
    paths, monkeypatch, with_prepared_body, mixed,
):
    output = [{
        "type": "function_call", "name": "read_probe", "namespace": "zero",
        "id": "fc_probe", "call_id": "call_probe", "arguments": "{}",
    }]
    if mixed:
        output.insert(0, response_message("391"))
    bodies = []

    def provider(request):
        if request.url.path == "/v1/models":
            return httpx2.Response(200, json={"models": []})
        body = json.loads(request.content)
        bodies.append(body)
        assert body["tool_choice"] == "none"
        assert body["tools"][0]["name"] == "zero"
        return completed(output=output)

    accounts = make_kernel(transport=httpx2.MockTransport(provider))
    use_kernel(monkeypatch, accounts)
    install_account(accounts)
    model = servers.Model(MODEL, resolved=servers.resolve(MODEL, refresh=False), timeout=1)
    question = (entries.root("text", "user", text="What is 23 times 17?"),)
    schemas = [features.probe_tool()]
    prepared = model.prepare_request(question, schemas, tool_choice="none") if with_prepared_body else None
    with pytest.raises(UnsupportedExecutionCondition, match="called a tool when tool calls were disabled"):
        model.call(question, schemas, tool_choice="none", prepared=prepared)

    service = ModelService()
    settings = {"model": MODEL, "tools": True}
    failed = service.features_message({**settings, "test": True, "thinking_effort": "xhigh"})
    assert not failed["ok"] and "called a tool when tool calls were disabled" in failed["error"]
    current = service.features_message({**settings, "cached_only": True})
    assert current["thinking_effort"]["evidence"] == {}
    server = model.server
    row = features.record(MODEL, server.api, route=server.feature_route(server.connection_key()))
    assert row["effort_revocations"] == {"tool_efforts": {"xhigh": 1}}
    assert len(bodies) == 2


def test_prepared_request_stays_with_its_registration_through_refresh(paths, monkeypatch):
    sent = []
    refreshes = []

    def provider(request):
        if str(request.url) == PROVIDER.discovery_url:
            return httpx2.Response(200, json={})
        if str(request.url) == PROVIDER.default_endpoints["token_endpoint"]:
            refreshes.append(parse_qs(request.content.decode())["client_id"])
            return httpx2.Response(200, json={"access_token": "bearer-renewed", "expires_in": 3600})
        assert str(request.url) == PROVIDER.resource + "/responses"
        bearer = request.headers["Authorization"]
        sent.append((bearer, json.loads(request.content)))
        if len(sent) == 1:
            return completed("Initial reply.", output=[{
                "type": "reasoning", "id": "rs_1", "summary": [],
                "encrypted_content": "registration-private-reasoning",
            }])
        return completed("Continued.")

    accounts = make_kernel(transport=httpx2.MockTransport(provider))
    use_kernel(monkeypatch, accounts)
    first = install_account(accounts, bearer="bearer-a")
    model = servers.Model(MODEL, resolved=servers.resolve(MODEL, refresh=False), timeout=1)
    question = entries.root("text", "user", text="Begin.")
    reply = model.call((question,), [])
    conversation = (question, reply.entry, entries.root("text", "user", text="Continue."))
    prepared = model.prepare_request(conversation, [])
    assert any(item.get("encrypted_content") == "registration-private-reasoning"
               for item in prepared.body["input"])

    second = install_account(accounts, client_id="oaiapp_b", subject="other", bearer="bearer-b")
    assert first != second
    with pytest.raises(UnsupportedModelRequest, match="connection changed"):
        model.call(conversation, [], prepared=prepared)
    assert [bearer for bearer, _ in sent] == ["Bearer bearer-a"]
    safe = model.prepare_request(conversation, [])
    assert model.call(conversation, [], prepared=safe).content == "Continued."
    assert not any("encrypted_content" in item for item in sent[-1][1]["input"])

    activate_account(accounts, first)
    expire_bearer_for(accounts, first)
    assert model.call(conversation, [], prepared=prepared).content == "Continued."
    assert sent[-1] == ("Bearer bearer-renewed", prepared.body)
    assert refreshes == [[CLIENT_ID]]


@pytest.mark.parametrize("fallback", [None, FALLBACK_MODEL])
@pytest.mark.parametrize("status, code", [
    (401, "invalid_client"), (400, "invalid_grant"), (410, "invalid_client"),
])
def test_cold_expired_grant_is_rejected_once(paths, tmp_path, monkeypatch, fallback, status, code):
    token_requests, inference_requests = [], []

    def provider(request):
        url = str(request.url)
        if url == PROVIDER.discovery_url:
            return httpx2.Response(200, json={})
        if url == PROVIDER.default_endpoints["token_endpoint"]:
            token_requests.append(parse_qs(request.content.decode()))
            return httpx2.Response(status, json={"error": code})
        assert url == PROVIDER.resource + "/responses"
        inference_requests.append(url)
        return completed("Unexpected reply.")

    accounts = make_kernel(transport=httpx2.MockTransport(provider))
    use_kernel(monkeypatch, accounts)
    registration = install_account(accounts)
    expire_bearer_for(accounts, registration)

    runtime = build_runtime(paths, model=MODEL, limits={"fallback_model": fallback},
                            mcp_servers=None)
    try:
        submitted = Server(runtime, paths).answer({
            "message": "session/submit", "id": "turn", "text": "Give the result.",
            "source": "cli", "workspace": str(tmp_path),
        })
        assert submitted["admitted"], submitted
        runtime.start()
        assert runtime.wait(timeout=3)
        records = runtime.read_branch(submitted["session"])
        end = records[-1].entry
        assert entries.has(end, "turn_end") and end.get("outcome") == "failed"
        assert end.get("detail") == PROVIDER.sign_in_again
        assert not any(r.entry.get("kind") == "fallback" for r in records)

        reopened = make_kernel(transport=accounts.transport)
        use_kernel(monkeypatch, reopened)
        assert reopened.not_ready_reason() == PROVIDER.sign_in_again
        with pytest.raises(UnsupportedModelRequest, match="Sign in again"):
            servers.subscription_client(servers.find(OPENAI_SIWC.server_name), None, 1, None)
        assert len(token_requests) == 1
        assert token_requests[0]["grant_type"] == ["refresh_token"]
        assert inference_requests == []
    finally:
        runtime.stop()
        runtime.store.close()


@pytest.mark.parametrize("first_failure, phase, switch", [
    pytest.param(503, "authorize", False, id="http_503"),
    pytest.param("timeout", "authorize", False, id="timeout"),
    pytest.param(408, "authorize", False, id="http_408"),
    pytest.param(429, "authorize", False, id="http_429"),
    pytest.param(503, "authorize", True, id="switch_after_client_acquisition"),
    pytest.param(503, "acquire", True, id="switch_before_client_acquisition"),
    pytest.param(503, "attachment", False, id="attachment_http_503"),
    pytest.param("timeout", "attachment", False, id="attachment_timeout"),
    pytest.param(503, "attachment", True, id="attachment_switch_during_backoff"),
    pytest.param(400, "authorize", False, id="bad_request"),
    pytest.param(401, "authorize", False, id="invalid_client"),
    pytest.param(403, "acquire", False, id="forbidden"),
])
def test_refresh_retries_keep_the_initial_registration(
    paths, tmp_path, monkeypatch, first_failure, phase, switch,
):
    refreshes, sent = [], []
    terminal = first_failure in (400, 401, 403)
    with_attachment = phase == "attachment"

    def provider(request):
        if request.url.path == "/v1/models":
            return httpx2.Response(200, json={"models": []})
        if str(request.url) == PROVIDER.discovery_url:
            return httpx2.Response(200, json={})
        if str(request.url) == PROVIDER.default_endpoints["token_endpoint"]:
            refreshes.append(parse_qs(request.content.decode())["client_id"])
            if len(refreshes) == 1:
                if first_failure == "timeout":
                    raise httpx2.ReadTimeout("Fixture timeout.", request=request)
                code = "invalid_client" if first_failure == 401 else "refresh_failed"
                return httpx2.Response(first_failure, json={"error": code})
            return httpx2.Response(200, json={"access_token": "bearer-renewed", "expires_in": 3600})
        assert str(request.url) == PROVIDER.resource + "/responses"
        if with_attachment:
            assert b"observation.txt" in request.content
        sent.append(request.headers["Authorization"])
        return completed("Continued on the same account.")

    accounts = make_kernel(transport=httpx2.MockTransport(provider))
    use_kernel(monkeypatch, accounts)
    registration = install_account(accounts)

    def expire_bearer():
        expire_bearer_for(accounts, registration)

    bound_client = auth_providers.ModelAuthAdapter.responses_client
    acquire_client = servers.subscription_client
    prepare_request = servers.Model.prepare_request

    def expire_at_authorization(adapter, kernel, registration_id, bearer, timeout_seconds):
        client = bound_client(adapter, kernel, registration_id, bearer, timeout_seconds)
        if not refreshes:
            assert registration_id == registration
            expire_bearer()
        return client

    def expire_at_acquisition(*args, **kwargs):
        if not refreshes:
            expire_bearer()
        return acquire_client(*args, **kwargs)

    def expire_at_preparation(model, *args, **kwargs):
        if not refreshes:
            expire_bearer()
        return prepare_request(model, *args, **kwargs)

    if phase == "authorize":
        monkeypatch.setattr(auth_providers.ModelAuthAdapter, "responses_client", expire_at_authorization)
    elif with_attachment:
        monkeypatch.setattr(servers.Model, "prepare_request", expire_at_preparation)
    else:
        monkeypatch.setattr(servers, "subscription_client", expire_at_acquisition)

    append = Log.append

    def switch_during_backoff(log, kind, /, **fields):
        record = append(log, kind, **fields)
        if kind == "retry":
            install_account(accounts, client_id="oaiapp_other", subject="other",
                            bearer="other-bearer", seconds=1)
        return record

    if switch:
        monkeypatch.setattr(Log, "append", switch_during_backoff)

    def session(sid, info, log=None, ask=PARK):
        return assembly.server_session(
            paths, sid, info, log=log, ask=ask,
            fallback_model=FALLBACK_MODEL,
            limits={"model_retries": 1, "model_retry_seconds": 0},
        )

    runtime = build_runtime(paths, session, model=MODEL, mcp_servers=None)
    try:
        zero = Server(runtime, paths)
        request = {
            "message": "session/submit", "id": "refresh-turn", "text": "Continue.",
            "source": "cli", "workspace": str(tmp_path),
        }
        if with_attachment:
            staged = zero.answer({
                "message": "attachment/upload", "name": "observation.txt", "source": "cli",
                "data": base64.b64encode(b"Attachment evidence.").decode("ascii"), "final": True,
            })
            assert staged["ok"], staged
            request.update(message="session/submit_with_attachments",
                           attachments=[staged["attachment"]["attachment_id"]])
        submitted = zero.answer(request)
        assert submitted["admitted"], submitted
        runtime.start()
        assert runtime.wait(timeout=3)
        records = runtime.read_branch(submitted["session"])
        retries = [r.entry for r in records if entries.has(r.entry, "retry")]
        assert [entry.get("retry") for entry in retries] == ([] if terminal else [1])
        assert not any(r.entry.get("kind") == "fallback" for r in records)
        end = records[-1].entry
        assert not end.get("hook_errors")
        if terminal or switch:
            assert end.get("outcome") == "failed"
            assert end.get("disposition") == timeline.AUTHORIZATION_DENIED
            assert refreshes == [[CLIENT_ID]]
            assert sent == []
            detail = end.get("detail")
            if switch:
                assert accounts.active_id() != registration
                assert detail.startswith(f"{ModelAuthorizationError.__name__}:")
                assert "The active ChatGPT account changed." in detail
            else:
                assert detail.startswith(("AuthorizationError:", f"{ModelAuthorizationError.__name__}:"))
                assert f"ChatGPT refused the sign-in request (HTTP {first_failure})." in detail
        else:
            assert end.get("answer") == "Continued on the same account."
            assert end.get("outcome") == "answered"
            assert refreshes == [[CLIENT_ID], [CLIENT_ID]]
            assert accounts.active_id() == registration
            assert sent == ["Bearer bearer-renewed"]
    finally:
        runtime.stop()
        runtime.store.close()


def test_feature_probe_keeps_the_registration_that_answered(paths, monkeypatch):
    probed = []
    switched = False

    def provider(request):
        nonlocal switched
        if request.url.path == "/v1/models":
            return httpx2.Response(200, json={"models": []})
        body = json.loads(request.content)
        bearer = request.headers["Authorization"]
        if body.get("tools"):
            probed.append((bearer, body["reasoning"]["effort"]))
        response_format = body.get("text", {}).get("format", {}).get("type")
        if bearer == "Bearer bearer-a" and response_format == "json_object":
            install_account(accounts, client_id="oaiapp_b", subject="other", bearer="bearer-b")
            switched = True
        return completed('{"colour":"blue"}')

    accounts = make_kernel(transport=httpx2.MockTransport(provider))
    use_kernel(monkeypatch, accounts)
    first = install_account(accounts, bearer="bearer-a")
    service = ModelService()
    request = {"model": MODEL, "tools": True}
    certified = service.features_message({**request, "test": True, "thinking_effort": "xhigh"})
    assert certified["thinking_effort"]["evidence"] == {"xhigh": True}
    assert certified["registration_id"] == first
    assert "registration_id" in certified
    assert switched and accounts.active_id() != first
    current = service.features_message(request)
    assert current["thinking_effort"]["evidence"] == {}
    assert current["registration_id"] == accounts.active_id()
    assert service.features_message({**request, "test": True, "thinking_effort": "high"})[
        "thinking_effort"]["evidence"] == {"high": True}
    assert service.features_message(request)["thinking_effort"]["evidence"] == {"high": True}
    activate_account(accounts, first)
    assert service.features_message(request)["thinking_effort"]["evidence"] == {"xhigh": True}
    assert probed == [("Bearer bearer-a", "xhigh"), ("Bearer bearer-b", "high")]


def _install_server_transport(monkeypatch, zero, runtime, *, on_request=None, on_reply=None):
    """Route real `Connection` wire requests straight to in-process `Server` without custom send() shims."""
    from client import connection as client_conn
    from protocol import version as proto_version

    def transport(path, payload, timeout=30):
        req = dict(payload)
        if on_request is not None:
            on_request(req)
        msg = req["message"]
        proto = req.get("protocol", proto_version.PROTOCOL)
        if msg == "session/wait_sessions":
            assert runtime.wait(timeout=3)
            reply = zero.reply_to(msg, {**req, "timeout_seconds": 0}, proto)
        else:
            reply = zero.reply_to(msg, req, proto)
        if on_reply is not None:
            on_reply(req, reply)
        return reply

    monkeypatch.setattr(client_conn, "request", transport)


@pytest.mark.parametrize("switch_at", ["never", "after_features", "submission", "after_admission"])
@pytest.mark.parametrize("door", ["timeline", "agent"])
def test_bridge_fences_a_council_brief_to_the_certified_registration(
    paths, tmp_path, monkeypatch, switch_at, door,
):
    from client.connection import Connection, ProtocolError
    from client.timeline import Timeline

    brief = tmp_path / "brief.md"
    private_text = "Discuss the sealed Council brief."
    brief.write_text(private_text)
    effort = "xhigh"
    brief_bearers = []

    def provider(request):
        if request.url.path == "/v1/models":
            return httpx2.Response(200, json={"models": [{
                "slug": MODEL.split("/", 1)[1], "supported_reasoning_levels": ["high", effort],
            }]})
        body = json.loads(request.content)
        if private_text in json.dumps(body["input"]):
            brief_bearers.append(request.headers["Authorization"])
            assert body["tools"] and body["reasoning"]["effort"] == effort
            return completed(
                "[POSITION]\n"
                f"[PARTY_STATUS: party=zero | head={MODEL} ({effort}) | "
                "members=0 (single-mind)]\n\nRead the brief."
            )
        return completed('{"colour":"blue"}')

    accounts = make_kernel(transport=httpx2.MockTransport(provider))
    use_kernel(monkeypatch, accounts)
    first = install_account(accounts, bearer="bearer-a")

    def switch_account():
        install_account(accounts, client_id="oaiapp_b", subject="other", bearer="bearer-b")

    runtime = build_runtime(paths, model=MODEL, mcp_servers=None)
    monkeypatch.setattr(runtime.services["sandbox"], "confinement_error", lambda: None)
    zero = Server(runtime, paths)

    recorded = {"submission": None, "admission": None}

    def on_request(req):
        if req["message"] in ("session/send", "session/submit", "agent/start"):
            assert req["require_registration_id"] == first
            recorded["submission"] = dict(req)
            if switch_at == "submission":
                switch_account()

    def on_reply(req, reply):
        if req["message"] == "model/features" and req.get("test"):
            assert reply["registration_id"] == first
            if switch_at == "after_features":
                switch_account()
        if req["message"] in ("session/send", "session/submit", "agent/start"):
            recorded["admission"] = dict(reply)
            if reply["ok"]:
                if switch_at == "after_admission":
                    switch_account()
                runtime.start()

    _install_server_transport(
        monkeypatch, zero, runtime, on_request=on_request, on_reply=on_reply,
    )
    conn = Connection(paths, source="mcp")
    client = Timeline(connection=conn)
    try:
        if door == "agent":
            from client.zero_client import ZeroClient

            agents = ZeroClient(connection=conn)
            kwargs = dict(workspace=str(tmp_path), model=MODEL, effort=effort,
                          mode="readOnly", network="off", wait_seconds=0)
            if switch_at in ("after_features", "submission"):
                with pytest.raises(ProtocolError, match="ChatGPT account changed"):
                    agents.start_agent(private_text, **kwargs)
                assert recorded["admission"]["ok"] is False
                assert brief_bearers == []
            else:
                queued = agents.start_agent(private_text, **kwargs)
                assert recorded["admission"]["ok"] is True
                assert runtime.wait(timeout=5)
                receipt = agents.agents("read", queued["agent_id"])
                if switch_at == "never":
                    assert receipt["state"] == "idle", receipt
                    assert "Read the brief." in receipt["reply"]["answer"]
                    assert brief_bearers == ["Bearer bearer-a"]
                else:
                    assert receipt["state"] == "failed"
                    assert "ChatGPT account changed" in str(receipt["events"])
                    assert brief_bearers == []
            return
        if switch_at == "never":
            # Exercise the pinned timeline through the real local connection.
            receipt = client.submit(
                prompt=private_text,
                workspace=str(tmp_path.resolve()),
                model=MODEL,
                effort=effort,
                mode="readOnly",
                network="off",
                wait=True,
            )
            assert receipt["status"] == "answered"
            assert "Read the brief." in (receipt["reply"] or {}).get("answer", "")
            assert brief_bearers == ["Bearer bearer-a"]

            # Idempotent strict OAuth retry after cursor advance preserves identical
            # wire payload / request_hash and returns original settled turn receipt.
            retry_req_id = "strict-oauth-retry-1"
            sid = receipt["session_id"]
            pre_seq = receipt["seq"]
            first_cont = client.submit(
                private_text,
                session_id=sid,
                model=MODEL,
                effort=effort,
                expected_seq=pre_seq,
                request_id=retry_req_id,
                wait=True,
            )
            assert first_cont["status"] == "answered"
            assert first_cont["seq"] > pre_seq
            replayed = client.submit(
                private_text,
                session_id=sid,
                model=MODEL,
                effort=effort,
                expected_seq=pre_seq,
                request_id=retry_req_id,
                wait=True,
            )
            assert replayed["status"] == "answered"
            assert replayed["seq"] == first_cont["seq"]
            assert len(brief_bearers) == 2

            # An effort explicitly absent from the advertised list fails closed.
            with pytest.raises(ProtocolError):
                client.submit(
                    prompt="bad effort",
                    workspace=str(tmp_path.resolve()),
                    model=MODEL,
                    effort="bogus_effort",
                    mode="readOnly",
                    network="off",
                    wait=True,
                )

            # OAuth route with missing registration_id fails closed immediately.
            monkeypatch.setattr(
                conn, "features",
                lambda *_a, **_kw: {
                    "ok": True, "uses_oauth": True, "registration_id": None,
                    "thinking_effort": {"values": ["xhigh"], "evidence": {"xhigh": True}},
                },
            )
            with pytest.raises(ProtocolError, match="OAuth account registration"):
                client._certify_selection(MODEL, effort)
        elif switch_at in ("after_features", "submission"):
            with pytest.raises(ProtocolError, match="ChatGPT account changed"):
                client.submit(
                    prompt=private_text,
                    workspace=str(tmp_path.resolve()),
                    model=MODEL,
                    effort=effort,
                    mode="readOnly",
                    network="off",
                    wait=True,
                )
            assert brief_bearers == []
            assert recorded["admission"]["ok"] is False
        else:
            receipt = client.submit(
                prompt=private_text,
                workspace=str(tmp_path.resolve()),
                model=MODEL,
                effort=effort,
                mode="readOnly",
                network="off",
                wait=True,
            )
            assert receipt["status"] == "failed"
            end_details = [
                (ev.get("entry") or {}).get("fields", {}).get("detail", "")
                for ev in receipt["events"]
                if (ev.get("entry") or {}).get("type") == "sessions/turn_end"
            ]
            assert any("ChatGPT account changed" in d for d in end_details)
            assert brief_bearers == []
            assert recorded["admission"]["ok"] is True

        if switch_at != "never":
            pins = {
                "model": MODEL, "thinking_effort": effort, "mode": "readOnly",
                "network": "off", "workspace": str(tmp_path.resolve()),
                "confinement": "read-only",
            }
            confined_sid = zero.answer({
                "message": "session/start", "source": "council", "title": "Council", **pins,
            })["session"]
            submission = {
                "message": "session/submit", "id": "uncertified-turn",
                "session": confined_sid, "text": private_text, "source": "council",
                "require_settings": pins, "require_registration_id": first,
            }
            second = accounts.active_id()
            assert second != first
            missing = {name: value for name, value in submission.items()
                       if name != "require_registration_id"}
            assert "needs the account" in zero.answer(missing)["error"]
            unverified = zero.answer({**submission, "require_registration_id": second})
            assert "no verified xhigh effort with tools" in unverified["error"]
            assert "protocols 15 to 15" in zero.answer(submission, protocol=8)["error"]
            assert runtime.store.deliveries(confined_sid, ["uncertified-turn"]) == {}

            request = {"message": "model/features", "model": MODEL, "tools": True,
                       "cached_only": True}
            current = zero.answer(request)
            assert current["registration_id"] == second
            assert current["thinking_effort"]["evidence"] == {}
            activate_account(accounts, first)
            prior = zero.answer(request)
            assert prior["registration_id"] == first
            assert prior["thinking_effort"]["evidence"] == {"xhigh": True}
    finally:
        runtime.stop()
        runtime.store.close()


def test_strict_oauth_busy_steer_matches_or_refuses_on_rotation(paths, tmp_path, monkeypatch):
    """Busy-session strict OAuth steer succeeds when account matches and refuses on account rotation."""
    from client.connection import Connection, ProtocolError
    from client.timeline import Timeline

    started = threading.Event()
    release = threading.Event()
    seen_texts = []

    def provider(request):
        if request.url.path == "/v1/models":
            return httpx2.Response(200, json={"models": []})
        body = json.loads(request.content)
        serialized = json.dumps(body["input"])
        if "slow oauth turn" in serialized:
            seen_texts.append((request.headers["Authorization"], serialized))
            if not started.is_set():
                started.set()
                release.wait(timeout=5)
                return completed(output=[{
                    "type": "function_call", "name": "read_file",
                    "id": "fc_1", "call_id": "call_1",
                    "arguments": json.dumps({"path": str(tmp_path / "note.txt")}),
                }])
            return completed("steered oauth done")
        return completed('{"colour":"blue"}')

    (tmp_path / "note.txt").write_text("hello")
    accounts = make_kernel(transport=httpx2.MockTransport(provider))
    use_kernel(monkeypatch, accounts)
    first = install_account(accounts, bearer="bearer-a")

    runtime = build_runtime(paths, model=MODEL, mcp_servers=None)
    monkeypatch.setattr(runtime.services["sandbox"], "confinement_error", lambda: None)
    zero = Server(runtime, paths)
    _install_server_transport(monkeypatch, zero, runtime)
    runtime.start()
    try:
        client = Timeline(connection=Connection(paths, source="mcp"))
        first_run = client.submit(
            "slow oauth turn",
            workspace=str(tmp_path.resolve()),
            model=MODEL,
            effort="xhigh",
            mode="readOnly",
            network="off",
            wait=False,
        )
        sid = first_run["session_id"]
        assert started.wait(timeout=3)

        # Matching certified account can steer the busy turn cleanly.
        steer_ok = client.submit(
            "matching steer",
            session_id=sid,
            model=MODEL,
            effort="xhigh",
            wait=False,
        )
        assert steer_ok["status"] == "running"

        # Rotating to a second certified account refuses steering into first's running turn.
        second = install_account(accounts, client_id="oaiapp_b", subject="other", bearer="bearer-b")
        assert second != first
        assert zero.answer({
            "message": "model/features", "model": MODEL, "tools": True,
            "test": True, "thinking_effort": "xhigh",
        })["ok"]
        with pytest.raises(ProtocolError, match="ChatGPT account changed"):
            client.submit(
                "rotated steer",
                session_id=sid,
                model=MODEL,
                effort="xhigh",
                wait=False,
            )
    finally:
        release.set()
        runtime.wait(timeout=5)
        runtime.stop()
        runtime.store.close()


def test_strict_oauth_a1_configured_effort_confined_continue_and_busy_effort_queue(
    paths, tmp_path, monkeypatch,
):
    """A1 #4, #5, #7: omitted-effort fresh strict OAuth certifies configured non-default effort,
    explicitly confined OAuth sessions continue cleanly via Timeline, and busy strict
    continuations requesting a different effort queue a new turn instead of steering."""
    from client.connection import Connection
    from client.timeline import Timeline

    started = threading.Event()
    release = threading.Event()
    observed_efforts = []

    def provider(request):
        if request.url.path == "/v1/models":
            return httpx2.Response(200, json={"models": []})
        body = json.loads(request.content)
        serialized = json.dumps(body["input"])
        if "configured effort check" in serialized or "confined follow-up" in serialized:
            observed_efforts.append(("sync", body["reasoning"]["effort"]))
            return completed("certified reply")
        if "busy xhigh turn" in serialized and "different high effort" not in serialized:
            observed_efforts.append(("busy-first", body["reasoning"]["effort"]))
            started.set()
            release.wait(timeout=5)
            return completed("xhigh turn finished")
        if "different high effort" in serialized:
            observed_efforts.append(("queued-second", body["reasoning"]["effort"]))
            return completed("high turn finished")
        return completed('{"colour":"blue"}')

    accounts = make_kernel(transport=httpx2.MockTransport(provider))
    use_kernel(monkeypatch, accounts)
    install_account(accounts, bearer="bearer-a")

    # Configure non-default thinking_effort="xhigh" in server config.
    runtime = build_runtime(
        paths, model=MODEL, mcp_servers=None,
        config=lambda: {"thinking_effort": "xhigh", "mode": "readOnly", "network": "off"},
    )
    monkeypatch.setattr(runtime.services["sandbox"], "confinement_error", lambda: None)
    zero = Server(runtime, paths)
    _install_server_transport(monkeypatch, zero, runtime)
    runtime.start()
    try:
        client = Timeline(connection=Connection(paths, source="mcp"))

        # A1 #4: Omitted effort on fresh strict OAuth session certifies configured "xhigh".
        r_cfg = client.submit(
            "configured effort check",
            workspace=str(tmp_path.resolve()),
            model=MODEL,
            mode="readOnly",
            network="off",
            wait=True,
        )
        assert r_cfg["status"] == "answered"
        assert ("sync", "xhigh") in observed_efforts

        # A1 #5: Explicitly confined OAuth session continues cleanly via Timeline SDK.
        pins = {
            "model": MODEL, "thinking_effort": "xhigh", "mode": "readOnly",
            "network": "off", "workspace": str(tmp_path.resolve()), "confinement": "read-only",
        }
        confined_sid = zero.answer({
            "message": "session/start", "source": "council", "title": "Confined", **pins,
        })["session"]
        r_conf = client.submit(
            "confined follow-up",
            session_id=confined_sid,
            model=MODEL,
            effort="xhigh",
            wait=True,
        )
        assert r_conf["status"] == "answered"

        # A1 #7: Busy strict continuation requesting a different effort ("high" vs active "xhigh")
        # is forced to handled_as="queued" and runs its own turn with effort="high".
        busy_run = client.submit(
            "busy xhigh turn",
            workspace=str(tmp_path.resolve()),
            model=MODEL,
            effort="xhigh",
            mode="readOnly",
            network="off",
            wait=False,
        )
        bsid = busy_run["session_id"]
        assert started.wait(timeout=3)
        queued_receipt, queued_ack = client.submit_with_ack(
            "different high effort",
            session_id=bsid,
            model=MODEL,
            effort="high",
            wait=False,
        )
        assert queued_ack["handled_as"] == "queued"
        assert queued_receipt["status"] == "running"
        release.set()
        assert runtime.wait(timeout=5)
        assert ("busy-first", "xhigh") in observed_efforts
        assert ("queued-second", "high") in observed_efforts
    finally:
        release.set()
        runtime.stop()
        runtime.store.close()


class TurnInterrupted(BaseException):
    """Leave a turn at the selected write boundary."""


def start_pinned_session(runtime, paths, workspace, monkeypatch):
    monkeypatch.setattr(runtime.services["sandbox"], "confinement_error", lambda: None)
    zero = Server(runtime, paths)
    pins = {
        "model": MODEL, "thinking_effort": "xhigh", "mode": "readOnly",
        "workspace": str(workspace), "confinement": "read-only",
    }
    certification = zero.answer({
        "message": "model/features", "test": True, "tools": True,
        "model": MODEL, "thinking_effort": "xhigh",
    })
    assert certification["ok"], certification
    assert certification["thinking_effort"]["evidence"] == {"xhigh": True}
    sid = zero.answer({
        "message": "session/start", "source": "council", "title": "Council", **pins,
    })["session"]
    return zero, sid, pins, certification["registration_id"]


@pytest.mark.parametrize("overlap, rejection_status, fails_json", [
    pytest.param(False, None, False, id="sequential"),
    pytest.param(True, None, False, id="overlapping"),
    pytest.param(True, 400, False, id="overlapping_400"),
    pytest.param(True, 422, False, id="overlapping_422"),
    pytest.param(True, 400, True, id="overlapping_400_then_503"),
    pytest.param(True, 422, True, id="overlapping_422_then_503"),
])
def test_violating_reprobe_revokes_cached_council_certification(
    paths, tmp_path, monkeypatch, overlap, rejection_status, fails_json,
):
    violates_probe = False
    pause_json = threading.Event()
    writing_json = threading.Event()
    release_json = threading.Event()

    def provider(request):
        if request.url.path == "/v1/models":
            return httpx2.Response(200, json={"models": []})
        body = json.loads(request.content)
        if body.get("text", {}).get("format", {}).get("type") == "json_schema":
            if pause_json.is_set() and not writing_json.is_set():
                writing_json.set()
                assert release_json.wait(3)
                return completed('{"colour":"blue"}')
            if fails_json and violates_probe:
                assert zero.answer(cached)["thinking_effort"]["evidence"] == remaining
                return httpx2.Response(503, json={"error": {"message": "Fixture unavailable."}})
        if (violates_probe and request.headers["Authorization"] == "Bearer bearer-a"
                and body.get("tools") and body["reasoning"]["effort"] == "xhigh"):
            assert body["tool_choice"] == "none"
            if rejection_status is not None:
                return httpx2.Response(rejection_status, json={"error": {
                    "param": "reasoning.effort", "message": "Unsupported reasoning effort.",
                }})
            return completed(output=[response_message("391"), {
                "type": "function_call", "name": "read_probe", "namespace": "zero",
                "id": "fc_probe", "call_id": "call_probe", "arguments": "{}",
            }])
        return completed('{"colour":"blue"}')

    accounts = make_kernel(transport=httpx2.MockTransport(provider))
    use_kernel(monkeypatch, accounts)
    first = install_account(accounts, bearer="bearer-a")

    def activate(registration_id):
        activate_account(accounts, registration_id)

    from client.connection import Connection, ProtocolError
    from client.timeline import Timeline

    runtime = build_runtime(paths, model=MODEL, mcp_servers=None)
    try:
        zero, sid, pins, registration_id = start_pinned_session(runtime, paths, tmp_path, monkeypatch)
        assert registration_id == first
        calls = []

        def on_request(req):
            if req["message"] == "model/features":
                calls.append(("model/features", req.get("cached_only"), req.get("test")))

        _install_server_transport(monkeypatch, zero, runtime, on_request=on_request)
        client = Timeline(connection=Connection(paths, source="council"))
        request = {"message": "model/features", "model": MODEL}
        probe = {**request, "test": True, "tools": True, "thinking_effort": "xhigh"}
        assert zero.answer({**probe, "tools": False})["ok"]
        assert zero.answer({**probe, "thinking_effort": "high"})["ok"]
        second = install_account(accounts, client_id="oaiapp_b", subject="other", bearer="bearer-b")
        assert zero.answer(probe)["ok"]
        activate(first)
        cached = {**request, "tools": True, "cached_only": True}
        assert client._certify_selection(MODEL, "xhigh") == first
        assert calls == [("model/features", True, None)]
        remaining = {"high": True}
        if rejection_status is not None:
            remaining["xhigh"] = False

        with ThreadPoolExecutor(max_workers=2) as requests:
            if overlap:
                pause_json.set()
            older = requests.submit(zero.answer, probe) if overlap else None
            try:
                if older is not None:
                    assert writing_json.wait(2)
                violates_probe = True
                rejected = requests.submit(zero.answer, probe).result(timeout=2)
            finally:
                release_json.set()
            if older is not None:
                measured = older.result(timeout=2)
                assert measured["ok"], measured
                assert measured["thinking_effort"]["evidence"] == remaining
        if fails_json:
            assert not rejected["ok"] and "HTTP 503" in rejected["error"]
        elif rejection_status is not None:
            assert rejected["ok"] and rejected["thinking_effort"]["evidence"] == remaining
        else:
            assert not rejected["ok"] and "tool calls were disabled" in rejected["error"]
        assert zero.answer(cached)["thinking_effort"]["evidence"] == remaining
        assert zero.answer({**cached, "tools": False})["thinking_effort"]["evidence"] == {"xhigh": True}
        activate(second)
        assert zero.answer(cached)["thinking_effort"]["evidence"] == {"xhigh": True}
        activate(first)

        submission = {
            "message": "session/submit", "id": "council-brief", "session": sid,
            "text": "Read the Council brief.", "source": "council",
            "require_settings": pins, "require_registration_id": first,
        }
        stale = zero.answer(submission)
        assert not stale["ok"] and "no verified xhigh effort with tools" in stale["error"]
        calls.clear()
        error = "tool calls were disabled"
        if fails_json:
            error = "HTTP 503"
        elif rejection_status is not None:
            error = "no verified xhigh effort with tools"
        with pytest.raises(ProtocolError, match=error):
            client.submit(
                "Read the Council brief.",
                session_id=sid,
                model=MODEL,
                effort="xhigh",
                mode="readOnly",
                network="off",
                wait=True,
            )
        assert calls == [("model/features", True, None), ("model/features", None, True)]
        assert runtime.store.rows(sid) == []

        violates_probe = False
        assert client._certify_selection(MODEL, "xhigh") == first
        assert zero.answer(submission)["admitted"]
    finally:
        runtime.stop()
        runtime.store.close()


@pytest.mark.parametrize("rejected_format, status", [("json_schema", 400), ("json_object", 422)])
def test_json_probe_retries_at_default_after_quiet_effort_rejection(
    paths, monkeypatch, rejected_format, status,
):
    reject_quiet = False
    json_calls = []
    service = ModelService()
    highest = {"model": MODEL, "tools": True, "thinking_effort": "xhigh"}
    lowest = {"model": MODEL, "tools": False, "thinking_effort": "low"}

    def provider(request):
        if request.url.path == "/v1/models":
            return httpx2.Response(200, json={"models": []})
        body = json.loads(request.content)
        if reject_quiet and (kind := body.get("text", {}).get("format", {}).get("type")):
            effort = body.get("reasoning", {}).get("effort")
            assert not body.get("tools")
            json_calls.append((kind, effort))
            if kind == rejected_format:
                if effort == "low":
                    return httpx2.Response(status, json={"error": {
                        "param": "reasoning.effort", "message": "Unsupported reasoning effort.",
                    }})
                cached = service.features_message({**lowest, "cached_only": True})
                assert effort is None and cached["thinking_effort"]["evidence"] == {"low": False}
        return completed('{"colour":"blue"}')

    accounts = make_kernel(transport=httpx2.MockTransport(provider))
    use_kernel(monkeypatch, accounts)
    install_account(accounts)
    for request in (highest, lowest):
        measured = service.features_message({**request, "test": True})
        assert measured["ok"]
        assert measured["thinking_effort"]["evidence"] == {request["thinking_effort"]: True}

    reject_quiet = True
    measured = service.features_message({**highest, "test": True})
    assert measured["ok"], measured
    assert measured["features"]["strict_json"] is measured["features"]["json_mode"] is True
    assert measured["thinking_effort"]["evidence"] == {"xhigh": True}
    assert json_calls == (
        [("json_schema", "low"), ("json_schema", None), ("json_object", None)]
        if rejected_format == "json_schema" else
        [("json_schema", "low"), ("json_object", "low"), ("json_object", None)]
    )
    cached = service.features_message({**lowest, "cached_only": True})
    assert cached["thinking_effort"]["evidence"] == {"low": False}


def test_probe_revokes_only_the_effort_and_tools_of_the_violating_request(paths, monkeypatch):
    violates_json = False
    subrequests = []

    def provider(request):
        if request.url.path == "/v1/models":
            return httpx2.Response(200, json={"models": []})
        body = json.loads(request.content)
        if violates_json:
            effort = body.get("reasoning", {}).get("effort")
            tool_schema = bool(body.get("tools"))
            strict_json = body.get("text", {}).get("format", {}).get("type") == "json_schema"
            subrequests.append((effort, tool_schema, strict_json))
            if strict_json:
                return completed(output=[response_message('{"colour":"blue"}'), {
                    "type": "function_call", "name": "read_probe", "namespace": "zero",
                    "id": "fc_probe", "call_id": "call_probe", "arguments": "{}",
                }])
        return completed('{"colour":"blue"}')

    accounts = make_kernel(transport=httpx2.MockTransport(provider))
    use_kernel(monkeypatch, accounts)
    install_account(accounts)
    service = ModelService()
    highest = {"model": MODEL, "tools": True, "thinking_effort": "xhigh"}
    lowest = {"model": MODEL, "tools": False, "thinking_effort": "low"}
    for request in (highest, lowest):
        measured = service.features_message({**request, "test": True})
        assert measured["thinking_effort"]["evidence"] == {request["thinking_effort"]: True}
    violates_json = True
    failed = service.features_message({**highest, "test": True})
    assert not failed["ok"] and "tool calls were disabled" in failed["error"]
    assert subrequests == [("xhigh", True, False), ("low", False, True)]
    assert service.features_message({**highest, "cached_only": True})[
        "thinking_effort"
    ]["evidence"] == {"xhigh": True}
    assert service.features_message({**lowest, "cached_only": True})[
        "thinking_effort"
    ]["evidence"] == {}


@pytest.mark.parametrize("recovery", [
    "same_account", "switched_account", "invalid_pin", "conflicting_pin", "missing_pin", "interactive",
])
def test_registration_survives_log_only_recovery(paths, tmp_path, monkeypatch, recovery):
    brief = "Discuss the sealed Council brief."
    brief_bearers = []
    interactive = recovery == "interactive"

    def provider(request):
        if request.url.path == "/v1/models":
            return httpx2.Response(200, json={"models": []})
        body = json.loads(request.content)
        if brief in json.dumps(body["input"]):
            brief_bearers.append(request.headers["Authorization"])
            return completed("Council reply.")
        return completed('{"colour":"blue"}')

    accounts = make_kernel(transport=httpx2.MockTransport(provider))
    use_kernel(monkeypatch, accounts)
    first = install_account(accounts, bearer="bearer-a")
    runtime = build_runtime(paths, model=MODEL, mcp_servers=None)
    try:
        request = {"message": "session/submit", "id": "brief", "text": brief}
        if interactive:
            submitted = Server(runtime, paths).answer({
                **request, "source": "cli", "workspace": str(tmp_path),
            })
        else:
            zero, sid, pins, registration_id = start_pinned_session(runtime, paths, tmp_path, monkeypatch)
            assert registration_id == first
            submitted = zero.answer({
                **request, "session": sid, "source": "council",
                "require_settings": pins, "require_registration_id": first,
            })
        assert submitted["admitted"]
        sid = submitted["session"]

        def interrupt(*args):
            raise TurnInterrupted

        with monkeypatch.context() as cut:
            cut.setattr(runtime.store, "begin", interrupt)
            row, = runtime.store.rows(sid)
            with pytest.raises(TurnInterrupted):
                runtime.run_turn(sid, row)
        log = runtime.read_log(sid)
        user = log.unfinished_turn()[0].entry
        assert user.get("require_registration_id") == (None if interactive else first)
        assert brief_bearers == []

        if recovery in ("switched_account", "conflicting_pin", "missing_pin", "interactive"):
            second = install_account(accounts, client_id="oaiapp_b", subject="other", bearer="bearer-b")
            assert first != second
        if recovery == "conflicting_pin":
            runtime.store.write(lambda db: db.execute(
                "UPDATE inbox SET payload = json_set(payload, '$.require_registration_id', ?) "
                "WHERE id = ?", (second, "brief"),
            ))
        else:
            runtime.store.write(lambda db: db.execute("DELETE FROM inbox WHERE id = ?", ("brief",)))
        if recovery in ("invalid_pin", "missing_pin"):
            records = [json.loads(line) for line in log.path.read_text().splitlines()]
            fields = records[-1]["entry"]["fields"]
            if recovery == "missing_pin":
                del fields["require_registration_id"]
            else:
                fields["require_registration_id"] = None
            log.path.write_text("".join(json.dumps(record) + "\n" for record in records))
    finally:
        runtime.stop()
        runtime.store.close()

    again = build_runtime(paths, model=MODEL, mcp_servers=None)
    try:
        again.start()
        assert again.wait(timeout=3)
        end = again.read_branch(sid)[-1].entry
        row, = again.store.rows(sid)
        assert row["status"] == "done"
        if recovery in ("same_account", "interactive"):
            assert end.get("answer") == "Council reply."
            assert brief_bearers == ["Bearer bearer-b" if interactive else "Bearer bearer-a"]
        else:
            assert brief_bearers == []
            if recovery == "switched_account":
                assert end.get("outcome") == "failed"
                assert end.get("disposition") == timeline.AUTHORIZATION_DENIED
                assert "ChatGPT account changed" in end.get("detail")
            else:
                assert end.get("outcome") == "failed"
                detail = "Submit a new pinned turn" if recovery == "missing_pin" else "could not be verified"
                assert detail in end.get("detail")
        if recovery in ("same_account", "switched_account"):
            assert json.loads(row["payload"])["require_registration_id"] == first
        if recovery == "missing_pin":
            zero = Server(again, paths)
            unpinned = zero.answered({
                "message": "session/continue", "session": sid, "id": "unpinned", "source": "cli",
            }, version.PROTOCOL)
            assert "Submit a new pinned turn" in unpinned["error"]
            assert brief_bearers == []
            activate_account(accounts, first)
            fresh = zero.answer({
                "message": "session/submit", "session": sid, "id": "fresh-brief",
                "text": brief, "source": "council",
                "require_settings": pins, "require_registration_id": first,
            })
            assert fresh["admitted"]
            assert again.wait(timeout=3)
            assert again.read_branch(sid)[-1].entry.get("answer") == "Council reply."
            assert brief_bearers == ["Bearer bearer-a"]
    finally:
        again.stop()
        again.store.close()


def test_attachment_submission_checks_both_pins_and_v8(paths, tmp_path, monkeypatch):
    def provider(request):
        if request.url.path == "/v1/models":
            return httpx2.Response(200, json={"models": []})
        return completed('{"colour":"blue"}')

    accounts = make_kernel(transport=httpx2.MockTransport(provider))
    use_kernel(monkeypatch, accounts)
    install_account(accounts)
    runtime = build_runtime(paths, model=MODEL, mcp_servers=None)
    try:
        zero, sid, pins, registration_id = start_pinned_session(runtime, paths, tmp_path, monkeypatch)
        staged = zero.answer({
            "message": "attachment/upload", "name": "brief.txt", "source": "council",
            "data": base64.b64encode(b"Council evidence.").decode("ascii"), "final": True,
        })
        assert staged["ok"], staged
        attachment_id = staged["attachment"]["attachment_id"]
        request = {
            "message": "session/submit_with_attachments", "session": sid, "text": "Read the brief.",
            "source": "council", "attachments": [attachment_id],
        }
        settings_only = zero.answer({
            **request, "id": "settings-only", "require_settings": {**pins, "thinking_effort": "high"},
        })
        assert "pins changed" in settings_only["error"]
        pinned = {**request, "require_settings": pins, "require_registration_id": registration_id}
        wrong_settings = zero.answer({
            **pinned, "id": "wrong-settings", "require_settings": {**pins, "thinking_effort": "high"},
        })
        assert "pins changed" in wrong_settings["error"]
        wrong_account = zero.answer({
            **pinned, "id": "wrong-account", "require_registration_id": "other-account",
        })
        assert "ChatGPT account changed" in wrong_account["error"]
        v8 = zero.answer({**pinned, "id": "v8-pinned"}, protocol=8)
        assert "protocols 15 to 15" in v8["error"]
        assert runtime.store.rows(sid) == []

        reply = zero.answer({**pinned, "id": "pinned-attachment"})
        assert reply["ok"] and reply["handled_as"] == "started", reply
        row, = runtime.store.rows(sid)
        payload = json.loads(row["payload"])
        assert payload["require_settings"] == pins
        assert payload["require_registration_id"] == registration_id
        assert payload["entries"][0]["fields"]["attachment_id"] == attachment_id
    finally:
        runtime.stop()
        runtime.store.close()


CUSTOM_PAID_MODEL = "custom_paid/fixture-model"
CUSTOM_PAID_CONFIG = (
    '[openai_chatgpt]\ncontext_window = 1050000\n'
    '[custom_paid]\nurl = "https://provider.example.test/v1"\napi = "responses"\n'
    'key_env = "OPENAI_API_KEY"\n'
)
CUSTOM_PAID_WINDOW = "context_window = 65536\n"


@pytest.mark.parametrize("restart, author, namespace, approval_kind", [
    pytest.param(False, "fallback", "zero", "choice", id="warm"),
    pytest.param(True, "fallback", "zero", "choice", id="restart"),
    pytest.param(False, "fallback", "zero", "signed_out", id="warm_signed_out_yes"),
    pytest.param(True, "fallback", "zero", "signed_out", id="restart_signed_out_yes"),
    pytest.param(False, "fallback", "zero", "removed_key", id="warm_without_primary_key"),
    pytest.param(True, "fallback", "zero", "removed_key", id="restart_without_primary_key"),
    pytest.param(False, "fallback", "zero", "removed_key_signed_out", id="warm_no_key_signed_out"),
    pytest.param(True, "fallback", "zero", "removed_key_signed_out", id="restart_no_key_signed_out"),
    pytest.param(False, "fallback", "zero", "removed_window", id="warm_without_primary_window"),
    pytest.param(True, "fallback", "zero", "removed_window", id="restart_without_primary_window"),
    pytest.param(False, "fallback", "zero", "removed_window_signed_out", id="warm_no_window_signed_out"),
    pytest.param(True, "fallback", "zero", "removed_window_signed_out", id="restart_no_window_signed_out"),
    pytest.param(True, "fallback", "zero", "optional_compaction", id="restart_after_optional_compaction_quota"),
    pytest.param(False, "fallback", "zero", "free_text", id="warm_free_text"),
    pytest.param(True, "fallback", "zero", "free_text", id="restart_free_text"),
    pytest.param(False, "fallback", "zero", "http_quota", id="warm_consent_quota"),
    pytest.param(True, "fallback", "zero", "stream_quota", id="restart_consent_quota"),
    pytest.param(False, "fallback", "zero", "answer", id="cut_after_quota_receipt"),
    pytest.param(False, "fallback", "zero", "tool", id="cut_after_quota_tool_result"),
    pytest.param(False, "fallback", "zero", "turn_end", id="cut_after_quota_turn_end"),
    pytest.param(True, "fallback", "other", "choice", id="foreign_namespace"),
    pytest.param(True, "paid", "zero", "choice", id="paid"),
])
def test_approval_keeps_the_fallback_on_the_turn_and_checks_its_namespace(
    paths, tmp_path, monkeypatch, restart, author, namespace, approval_kind,
):
    removed_window = approval_kind.startswith("removed_window")
    paid_model = CUSTOM_PAID_MODEL if removed_window else "openai/prism-small"
    models = paths.home / "models.toml"
    if removed_window:
        models.write_text(CUSTOM_PAID_CONFIG + CUSTOM_PAID_WINDOW)
        monkeypatch.setattr(servers, "read_directory", lambda *args: None)
    arguments = {"command": "echo reviewed", "outside_sandbox": True}
    call_id = "call_review_plan"
    valid = author == "fallback" and namespace == "zero"
    optional_compaction = approval_kind == "optional_compaction"
    removed_key = approval_kind.startswith("removed_key")
    signed_out = approval_kind.endswith("signed_out")
    use_free_text = not (
        signed_out or removed_key or removed_window or optional_compaction or approval_kind == "choice"
    )
    cut_after = approval_kind if approval_kind in ("answer", "tool", "turn_end") else None
    quota_error = cut_after is not None or approval_kind in ("http_quota", "stream_quota")
    executed, paid_requests, subscription_requests = [], [], []
    paid_constructions, paid_paths = [], []
    consent_requests, consent_calls, reply_steps = [], [], []
    rebuild_attempts = 0
    run = tools.run

    def track(name, *args, **kwargs):
        executed.append(name)
        return run(name, *args, **kwargs)

    monkeypatch.setattr(tools, "run", track)

    def paid_provider(request):
        paid_paths.append(request.url.path)
        if request.url.path == "/v1/responses/input_tokens":
            return httpx2.Response(200, json={"input_tokens": 150})
        body = json.loads(request.content)
        paid_requests.append(body)
        if len(paid_requests) == 1:
            return httpx2.Response(503, json={"error": {"message": "Fixture unavailable."}})
        replayed = [item for item in body["input"] if item["type"].startswith("function_call")]
        assert len(replayed) == 2 and all(item["call_id"] == call_id for item in replayed)
        assert all("namespace" not in item for item in replayed)
        assert any(item.get("role") == "user" and "What next?" in json.dumps(item)
                   for item in body["input"])
        return completed("Back on the primary.")

    def subscription_provider(request):
        if str(request.url) == PROVIDER.discovery_url:
            return httpx2.Response(200, json={"revocation_endpoint": REVOKE})
        if str(request.url) == REVOKE:
            return httpx2.Response(200, json={})
        if request.url.path == "/v1/models":
            return httpx2.Response(200, json={"models": []})
        body = json.loads(request.content)
        if not body.get("tools"):
            consent_requests.append(body)
            assert use_free_text and "go ahead" in json.dumps(body["input"])
            if quota_error and len(consent_requests) == 1:
                error = {"code": "usage_limit_reached", "message": "Limited fixture-bearer",
                         "resets_in_seconds": 42}
                if approval_kind == "http_quota":
                    return httpx2.Response(429, json={"error": error})
                return event_stream({"type": "response.failed", "response": {"error": error}})
            return completed('{"yes":true,"choice":"yes","reason":"The user approved the plan."}')
        subscription_requests.append(body)
        if len(subscription_requests) > 1:
            replayed = [item for item in body["input"]
                        if item["type"].startswith("function_call")]
            assert [item["type"] for item in replayed] == ["function_call", "function_call_output"]
            assert all(item["call_id"] == call_id and item["namespace"] == "zero"
                       for item in replayed)
            return completed("Plan approved.")
        return completed(output=[{
            "type": "function_call", "name": "run_command", "namespace": "zero",
            "id": "fc_review_plan", "call_id": call_id, "arguments": json.dumps(arguments),
        }])

    accounts = make_kernel(transport=httpx2.MockTransport(subscription_provider))
    use_kernel(monkeypatch, accounts)
    # Keep this offline mock-transport test from probing live /tokenize endpoints.
    monkeypatch.setattr(servers.Model, "_ask_count", lambda *a, **k: servers.NONE)
    install_account(accounts)
    monkeypatch.setenv("OPENAI_API_KEY", "fixture-paid")
    http = httpx2.Client(transport=httpx2.MockTransport(paid_provider))
    with openai.OpenAI(api_key="fixture-paid", http_client=http, max_retries=0) as paid:
        fallback_model = MODEL
        make_client = servers.make_client

        def clients(name, timeout, *, server):
            if name == paid_model:
                paid_constructions.append(name)
                assert servers.api_key(server) == "fixture-paid"
                return paid
            return make_client(name, timeout, server=server)

        monkeypatch.setattr(servers, "make_client", clients)

        def session(sid, info, log=None, ask=PARK):
            return assembly.server_session(
                paths, sid, info, log=log, ask=ask,
                fallback_model=fallback_model, limits={"model_retries": 0},
            )

        runtime = build_runtime(paths, session, model=paid_model, mcp_servers=None)
        try:
            reply = Server(runtime, paths).answer({
                "message": "session/submit", "id": "request-plan", "text": "Propose a plan.",
                "source": "cli", "workspace": str(tmp_path),
            })
            assert reply["ok"], reply
            sid = reply["session"]
            append = Log.append

            def record_optional_failure(log, kind, /, **fields):
                if kind == "assistant":
                    assert fields["fallback"] == MODEL
                    append(log, "context/compaction_failed", reason="line",
                           error="Optional compaction reached quota.",
                           model_failure={"provider_code": "insufficient_quota"})
                return append(log, kind, **fields)

            with monkeypatch.context() as during_turn:
                if optional_compaction:
                    during_turn.setattr(Log, "append", record_optional_failure)
                runtime.start()
                assert runtime.wait(timeout=3)
            ask = runtime.store.open_ask(sid)
            assert ask is not None, runtime.read_branch(sid)[-1].entry.fields
            assert ask["tool"] == "run_command"
            assert executed == []
            assert len(paid_requests) == len(subscription_requests) == 1
            paid_before_reply = (len(paid_constructions), len(paid_paths))
            if removed_key:
                monkeypatch.delenv("OPENAI_API_KEY")
            if removed_window:
                models.write_text(CUSTOM_PAID_CONFIG)
                with pytest.raises(servers.ModelServerError, match="no context window"):
                    servers.resolve(paid_model, refresh=False)
            parked_at = runtime.read_branch(sid)[-1].time
            if signed_out:
                assert runtime.live[sid].model.name == MODEL
                assert accounts.logout() == "revoked"
            if restart:
                log = runtime.read_log(sid).path
                runtime.stop()
                runtime.store.close()
                if not valid:
                    records = [json.loads(line) for line in log.read_text().splitlines()]
                    assistant, = [record["entry"] for record in records
                                  if record["entry"]["type"] == "chat/assistant_reply"]
                    assert assistant["fields"]["fallback"] == MODEL
                    if author == "paid":
                        del assistant["fields"]["fallback"]
                    else:
                        tool_call, = assistant["entries"]
                        tool_call["fields"]["namespace"] = namespace
                    log.write_text("".join(json.dumps(record) + "\n" for record in records))
                fallback_model = None
                runtime = build_runtime(paths, session, model=paid_model, mcp_servers=None)
                runtime.start()
                if optional_compaction:
                    assert runtime.wait(timeout=3)
                    assert runtime.read_branch(sid)[0].log_format == timeline.LOG_FORMAT
                    parked = runtime.store.open_ask(sid)
                    assert parked is not None and parked["id"] == ask["id"]
                    assert parked["call"] == ask["call"] == call_id
                    assert len(paid_requests) == len(subscription_requests) == 1
                    assert executed == []

            if signed_out:
                reply_step = runtime.reply_step
                permissions = runtime.services["permissions"]
                consent = permissions.consent

                def count_reply_step(*args, **kwargs):
                    reply_steps.append(kwargs["model"])
                    return reply_step(*args, **kwargs)

                def count_consent(*args, **kwargs):
                    consent_calls.append(args[0])
                    return consent(*args, **kwargs)

                monkeypatch.setattr(runtime, "reply_step", count_reply_step)
                monkeypatch.setattr(permissions, "consent", count_consent)
            approval = {"text": "go ahead"} if use_free_text else {"text": "yes", "choice": "yes"}
            request = {
                "message": "session/submit", "session": sid, "id": "approve-plan",
                "reply_to": ask["id"], "source": "cli", **approval,
            }
            attachment_id = None
            if cut_after == "answer":
                staged = Server(runtime, paths).answer({
                    "message": "attachment/upload", "name": "approval.txt", "source": "cli",
                    "data": base64.b64encode(b"Approval details.").decode("ascii"), "final": True,
                })
                assert staged["ok"], staged
                attachment_id = staged["attachment"]["attachment_id"]
                request.update(message="session/submit_with_attachments",
                               attachments=[attachment_id])
            if cut_after is None:
                reply = Server(runtime, paths).answer(request)
                assert reply["ok"], reply
            else:
                append = Log.append

                def interrupt(log, kind, /, **fields):
                    record = append(log, kind, **fields)
                    if kind == cut_after:
                        raise TurnInterrupted
                    return record

                with monkeypatch.context() as cut:
                    cut.setattr(Log, "append", interrupt)
                    cut.setattr(runtime, "dispatch", lambda *_args: None)
                    reply = Server(runtime, paths).answer(request)
                    assert reply["ok"], reply
                    with pytest.raises(TurnInterrupted):
                        runtime.run_turn(sid, runtime.store.next_queued(sid))
                last = runtime.read_branch(sid)[-1].entry
                assert entries.has(last, "tool_result" if cut_after == "tool" else cut_after)
                if attachment_id is not None:
                    attached, = last.entries
                    assert attached.get("attachment_id") == attachment_id
                    runtime.store.write(lambda db: db.execute(
                        "DELETE FROM session_attachments WHERE session = ?", (sid,),
                    ))
                runtime.stop()
                runtime.store.close()

                def no_model(*_args, **_fields):
                    pytest.fail("finishing a logged quota stop built a model")

                runtime = build_runtime(paths, no_model, model=paid_model, mcp_servers=None)
                with monkeypatch.context() as recovery:
                    if cut_after == "tool":
                        subagents = runtime.services["subagents"]
                        rebuild = subagents.rebuild

                        def fail_first_rebuild(*args):
                            nonlocal rebuild_attempts
                            rebuild_attempts += 1
                            if rebuild_attempts == 1:
                                raise OSError("The fixture lost its first recovery write.")
                            return rebuild(*args)

                        recovery.setattr(subagents, "rebuild", fail_first_rebuild)
                    runtime.start()
                if cut_after == "tool":
                    assert runtime.blocked == {sid} and rebuild_attempts == 1
                    assert not any(entries.has(r.entry, "turn_end") for r in runtime.read_branch(sid))
                    runtime.stop()
                    runtime.store.close()
                    runtime = build_runtime(paths, no_model, model=paid_model, mcp_servers=None)
                    runtime.start()
            assert runtime.wait(timeout=3)
            records = [record.entry for record in runtime.read_branch(sid)]
            results = [entry for entry in records if entries.has(entry, "tool_result")]
            answers = [entry for entry in records if entries.has(entry, "answer")]
            assert len(paid_requests) == 1
            if removed_key or removed_window:
                assert (len(paid_constructions), len(paid_paths)) == paid_before_reply
            if removed_key:
                monkeypatch.setenv("OPENAI_API_KEY", "fixture-paid")
            if removed_window:
                models.write_text(CUSTOM_PAID_CONFIG + CUSTOM_PAID_WINDOW)
            assert len(consent_requests) == int(use_free_text)
            if signed_out:
                end = runtime.read_branch(sid)[-1]
                assert end.time == parked_at and end.entry.get("inbox") == "request-plan"
                assert end.entry.get("outcome") == "failed"
                assert end.entry.get("disposition") == timeline.AUTHORIZATION_DENIED
                assert PROVIDER.signed_out in end.entry.get("detail")
                assert executed == answers == reply_steps == consent_calls == consent_requests == []
                assert len(subscription_requests) == len(paid_requests) == 1
                cancelled, = runtime.store.query("SELECT * FROM asks WHERE id = ?", ask["id"])
                assert cancelled["status"] == "cancelled" and cancelled["reply"] is None
                assert cancelled["closed_at"] == datetime.fromisoformat(parked_at).timestamp()
                assert runtime.store.deliveries(sid, ["request-plan", "approve-plan"]) == {
                    "request-plan": "done", "approve-plan": "done",
                }
                assert not runtime.blocked
                lock = runtime.session_lock(sid)
                lock.acquire()
                lock.release()
                assert Server(runtime, paths).answer({
                    "message": "session/submit", "session": sid, "id": "next-turn",
                    "text": "What next?", "source": "cli",
                })["ok"]
                assert runtime.wait(timeout=3)
                assert runtime.read_branch(sid)[-1].entry.get("answer") == "Back on the primary."
                assert len(paid_requests) == 2 and executed == []
                runtime.store.update_session(sid, log_seq=end.seq)
                runtime.rebuild_ahead()
                rebuilt, = runtime.store.query("SELECT * FROM asks WHERE id = ?", ask["id"])
                assert rebuilt == cancelled
            elif quota_error:
                end, = [entry for entry in records if entries.has(entry, "turn_end")]
                assert end is records[-1] and end.get("outcome") == "quota_exhausted"
                report = end.get("model_failure")
                assert report["provider_code"] == "usage_limit_reached"
                assert report["reset_hint"] == "Resets in 42 seconds"
                assert report["next_action"] == "stop"
                assert "Resets in 42 seconds" in end.get("detail")
                assert end.get("model_failure")["provider_message"] == "Limited fixture-bearer"
                assert len(subscription_requests) == 1
                result, = results
                assert entries.linked_to(result, "answers") == call_id
                assert result.get("ran") is False and result.get("closed") == "not_started"
                assert executed == []
                receipt, = answers
                assert entries.linked_to(receipt, "answers") == ask["id"]
                assert receipt.get("inbox") == "approve-plan"
                assert receipt.get("outcome") == "quota_exhausted"
                assert receipt.get("model_failure") == report
                if attachment_id is not None:
                    attached, = receipt.entries
                    assert attached.get("attachment_id") == attachment_id
                    rows = runtime.store.query(
                        "SELECT attachment_id FROM session_attachments WHERE session = ?", sid,
                    )
                    assert rows == [{"attachment_id": attachment_id}]
                assert runtime.store.open_ask(sid) is None
                assert runtime.store.session(sid)["state"] == "failed"
                assert runtime.store.deliveries(sid, ["request-plan", "approve-plan"]) == {
                    "request-plan": "done", "approve-plan": "done",
                }
            elif valid:
                assert executed == ["run_command"] and len(answers) == 1
                if use_free_text:
                    assert answers[0].get("consent")["model"] == MODEL
                result, = results
                assert entries.linked_to(result, "answers") == call_id and result.get("ran")
                assert records[-1].get("answer") == "Plan approved."
                assert len(subscription_requests) == 2
                assert Server(runtime, paths).answer({
                    "message": "session/submit", "session": sid, "id": "next-turn",
                    "text": "What next?", "source": "cli",
                })["ok"]
                assert runtime.wait(timeout=3)
                assert runtime.read_branch(sid)[-1].entry.get("answer") == "Back on the primary."
                assert len(paid_requests) == len(subscription_requests) == 2
                assert executed == ["run_command"]
            else:
                assert executed == results == answers == []
                assert len(subscription_requests) == 1
                assert sid in runtime.blocked
        finally:
            runtime.stop()
            runtime.store.close()


@pytest.mark.parametrize("recovery, quota_wire", [
    pytest.param("queued_steer", None, id="queued_steer"),
    pytest.param("signed_out", None, id="signed_out"),
    ("signout_before_client", None),
    ("signout_at_authorization", None),
    ("switch_at_authorization", None),
    ("before_end", "http"),
    ("after_end", "http"),
    ("before_end", "sse"),
    ("after_end", "sse"),
])
def test_restart_after_saved_fallback_answer(paths, tmp_path, monkeypatch, recovery, quota_wire):
    paid_model = "openai/prism-small"
    with_steer = recovery == "queued_steer"
    compact = recovery not in ("queued_steer", "signed_out")
    signout_after_restore = recovery == "signout_before_client"
    account_changed = recovery == "switch_at_authorization"
    fail_authorization = account_changed or recovery == "signout_at_authorization"
    expected_outcome = "quota_exhausted" if quota_wire else "failed" if compact else "answered"
    expected_subscription_requests = 2 if with_steer or quota_wire else 1
    handoff_error = None
    steer = "Include the second observation."
    paid_requests, subscription_requests = [], []
    authorization_checks, auth_errors = [], []

    def paid_provider(request):
        paid_requests.append(json.loads(request.content))
        if len(paid_requests) == 1:
            return httpx2.Response(503, json={"error": {"message": "Fixture unavailable."}})
        return completed("Back on the primary.")

    def subscription_provider(request):
        if request.url.path == "/v1/models":
            return httpx2.Response(200, json={"models": []})
        if str(request.url) == PROVIDER.discovery_url:
            return httpx2.Response(200, json={"revocation_endpoint": REVOKE})
        if str(request.url) == REVOKE:
            return httpx2.Response(200, json={})
        body = json.loads(request.content)
        subscription_requests.append(body)
        if len(subscription_requests) == 1:
            return completed("The first observation.")
        if quota_wire:
            assert len(subscription_requests) == 2
            error = {"code": "usage_limit_reached", "message": "Fixture quota reached.",
                     "resets_in_seconds": 42}
            if quota_wire == "http":
                return httpx2.Response(429, json={"error": error})
            return event_stream({"type": "response.failed", "response": {"error": error}})
        assert steer in json.dumps(body["input"])
        return completed("Both observations.")

    accounts = make_kernel(transport=httpx2.MockTransport(subscription_provider))
    use_kernel(monkeypatch, accounts)
    registration_id = install_account(accounts)
    http = httpx2.Client(transport=httpx2.MockTransport(paid_provider))
    with openai.OpenAI(api_key="fixture-paid", http_client=http, max_retries=0) as paid:
        def session(sid, info, log=None, ask=PARK):
            return assembly.server_session(
                paths, sid, info, log=log, ask=ask, client=paid,
                fallback_model=MODEL, limits={"model_retries": 0},
            )

        first = build_runtime(paths, session, model=paid_model, mcp_servers=None)
        try:
            reply = Server(first, paths).answer({
                "message": "session/submit", "id": "first", "text": "Give the first observation.",
                "source": "cli", "workspace": str(tmp_path),
            })
            assert reply["ok"], reply
            sid = reply["session"]
            append = Log.append

            def interrupt(log, kind, /, **fields):
                if kind == "turn_end":
                    assert fields["answer"] == "The first observation."
                    if with_steer:
                        first.store.admit("steer", sid, "user", "cli",
                                          {"text": steer, "handled_as": "steered"})
                    raise TurnInterrupted
                return append(log, kind, **fields)

            with monkeypatch.context() as cut:
                cut.setattr(Log, "append", interrupt)
                row, = first.store.rows(sid)
                with pytest.raises(TurnInterrupted):
                    first.run_turn(sid, row)
            assert len(paid_requests) == len(subscription_requests) == 1
            expected = {"first": "delivered", **({"steer": "queued"} if with_steer else {})}
            assert first.store.deliveries(sid, ["first", "steer"]) == expected
        finally:
            first.stop()
            first.store.close()

        if not (with_steer or signout_after_restore or fail_authorization or quota_wire):
            assert accounts.logout() == "revoked"
            assert accounts.not_ready_reason() == PROVIDER.signed_out
        if recovery == "signed_out":
            def no_subscription_model(server):
                pytest.fail(f"the saved answer tried to construct {server.name}")

            monkeypatch.setattr(servers, "subscription_ready", no_subscription_model)
        if signout_after_restore:
            acquire = servers.subscription_client

            def sign_out_before_acquiring(client, *args, **kwargs):
                assert again.state(sid).harness.model.name == MODEL
                assert accounts.not_ready_reason() is None
                assert accounts.logout() == "revoked"
                return acquire(client, *args, **kwargs)

            monkeypatch.setattr(servers, "subscription_client", sign_out_before_acquiring)
        if fail_authorization:
            access = accounts.access
            send = servers.complete
            dispatching = False

            def change_account_at_authorization(*, registration_id=None):
                if dispatching and registration_id is not None:
                    authorization_checks.append(registration_id)
                    assert again.state(sid).harness.model.name == MODEL
                    if account_changed:
                        install_account(accounts, client_id="oaiapp_other", subject="other")
                    else:
                        assert accounts.logout() == "revoked"
                return access(registration_id=registration_id)

            def track_authorization_error(*args, **kwargs):
                nonlocal dispatching
                dispatching = True
                try:
                    return send(*args, **kwargs)
                except UnsupportedModelRequest as error:
                    auth_errors.append(str(error))
                    raise
                finally:
                    dispatching = False

            monkeypatch.setattr(accounts, "access", change_account_at_authorization)
            monkeypatch.setattr(servers, "complete", track_authorization_error)
        again = build_runtime(paths, session, model=paid_model, mcp_servers=None)
        try:
            if compact:
                harness = again.harness(sid)
                if quota_wire:
                    with pytest.raises(QuotaExhausted):
                        harness.compact("user", fresh=True)
                else:
                    assert not harness.compact("user", fresh=True)
                last = again.read_branch(sid)[-1].entry
                assert entries.has(last, "durable_boundary")
                assert entries.has(last, "compaction_failed")
                assert last.get("stop_outcome") == expected_outcome
                if quota_wire:
                    def interrupt_end(log, kind, /, **fields):
                        nonlocal handoff_error
                        if kind == "turn_end":
                            assert fields["outcome"] == expected_outcome
                            handoff_error = fields["detail"]
                            if recovery == "after_end":
                                append(log, kind, **fields)
                            raise TurnInterrupted
                        return append(log, kind, **fields)

                    with monkeypatch.context() as cut:
                        cut.setattr(Log, "append", interrupt_end)
                        with pytest.raises(TurnInterrupted):
                            again.run_turn(sid, again.store.rows(sid)[0])
                assert len(paid_requests) == 1
                assert len(subscription_requests) == expected_subscription_requests
                again.stop()
                again.store.close()
                again = build_runtime(paths, session, model=paid_model, mcp_servers=None)
            again.start()
            assert again.wait(timeout=3)
            records = [record.entry for record in again.read_branch(sid)]
            steers = [entry for entry in records if entry.get("inbox") == "steer"]
            if with_steer:
                steered, = steers
                assert steered.get("steer") and steered.get("turn_inbox") == "first"
                assert again.store.deliveries(sid, ["steer"]) == {"steer": "done"}
            else:
                assert steers == []
            end, = [entry for entry in records if entries.has(entry, "turn_end")]
            assert end is records[-1]
            assert end.get("outcome") == expected_outcome
            assert records[-1].get("inbox") == "first"
            assert end.get("answer") == ("Both observations." if with_steer else "The first observation.")
            assert len(paid_requests) == 1
            assert len(subscription_requests) == expected_subscription_requests
            if compact:
                failed, = [entry for entry in records if entries.has(entry, "compaction_failed")]
                assert entries.has(failed, "durable_boundary")
                assert failed.get("stop_outcome") == expected_outcome
                detail = end.get("detail")
                if quota_wire:
                    report = end.get("model_failure")
                    assert report == failed.get("model_failure")
                    assert report["provider_code"] == "usage_limit_reached"
                    assert report["reset_hint"] == "Resets in 42 seconds"
                    assert report["reset_hint"] in detail
                else:
                    expected = ("The active ChatGPT account changed. Try again."
                                if account_changed else PROVIDER.signed_out)
                    assert "handoff" in detail and expected in detail
                    if fail_authorization:
                        assert auth_errors == [expected]
                        assert authorization_checks == [registration_id]
                if quota_wire:
                    assert end.get("detail") == handoff_error
                assert not end.get("hook_errors")

            assert Server(again, paths).answer({
                "message": "session/submit", "session": sid, "id": "next",
                "text": "What next?", "source": "cli",
            })["ok"]
            assert again.wait(timeout=3)
            assert again.read_branch(sid)[-1].entry.get("answer") == "Back on the primary."
            assert len(paid_requests) == 2
            assert len(subscription_requests) == expected_subscription_requests
        finally:
            again.stop()
            again.store.close()


@pytest.mark.parametrize("deny", [False, True], ids=["unsent_answer", "authorization_denial"])
@pytest.mark.parametrize("after_commit", [False, True], ids=["before_commit", "after_commit"])
def test_live_subagent_finish_commits_parent_notice_before_wakeup(paths, tmp_path, monkeypatch, deny, after_commit):
    primary = "openai/prism-small"
    refreshes, inferences = [], []

    def provider(request):
        url = str(request.url)
        if request.url.path == "/v1/models":
            return httpx2.Response(200, json={"models": []})
        if url == PROVIDER.discovery_url:
            return httpx2.Response(200, json={})
        if url == PROVIDER.default_endpoints["token_endpoint"]:
            refreshes.append(request)
            return httpx2.Response(401, json={"error": "invalid_client"})
        assert url == PROVIDER.resource + "/responses"
        inferences.append(request)
        return completed("An unsent observation.")

    accounts = make_kernel(transport=httpx2.MockTransport(provider))
    use_kernel(monkeypatch, accounts)
    registration_id = install_account(accounts)
    if deny:
        expire_bearer_for(accounts, registration_id)
    monkeypatch.setattr(servers, "read_directory", lambda *args: None)

    def runtime_for(paid):
        def build(sid, info, log=None, ask=PARK):
            return assembly.server_session(
                paths, sid, info, log=log, ask=ask,
                client=paid if info["model"] == primary else None, limits={"model_retries": 0},
            )

        runtime = build_runtime(paths, build, model=primary, mcp_servers=None)
        runtime.services["mcp_servers"].door = None
        return runtime

    paid = ScriptedModel([{"content": "Parent is ready."}])
    seed = runtime_for(paid)
    try:
        admitted = Server(seed, paths).answer({
            "message": "session/submit", "id": "opening", "text": "Parent task.",
            "mode": "workspace", "source": "cli", "workspace": str(tmp_path),
        })
        assert admitted["admitted"], admitted
        parent = admitted["session"]
        seed.start()
        assert seed.wait(timeout=3) and len(paid.calls) == 1
        row = {"parent": parent, "context": "fresh", "depth": 1,
               "started_from_seq": seed.read_records(parent)[-1].seq, "estimate_minutes": 5,
               "estimate_weighted_tokens": 1000, "estimate_dollars": 0.0}
        with monkeypatch.context() as cut:
            cut.setattr(seed, "wake", lambda *_: None)
            child, problem = seed.services["subagents"].create(
                "Child", "Collect an observation.", row, model=MODEL,
            )
            assert problem is None
            finish = seed.store.finish

            def lose_wakeup(*args, **kwargs):
                if after_commit:
                    finish(*args, **kwargs)
                raise TurnInterrupted

            cut.setattr(seed.store, "finish", lose_wakeup)
            task = seed.store.next_queued(child)
            with pytest.raises(TurnInterrupted):
                seed.run_turn(child, task)
        end = seed.read_records(child)[-1]
        assert end.entry.get("outcome") == ("failed" if deny else "answered")
        assert end.entry.get("disposition") == (timeline.AUTHORIZATION_DENIED if deny else None)
        notice = f"subagent:{child}:{end.entry.id}"
        assert (seed.store.session(child)["log_seq"] == end.seq) == after_commit
        assert seed.store.deliveries(child, [task["id"]]) == {
            task["id"]: "done" if after_commit else "delivered",
        }
        assert seed.store.deliveries(parent, [notice]) == ({notice: "queued"} if after_commit else {})
    finally:
        seed.stop()
        seed.store.close()

    paid = ScriptedModel([{"content": "I received the report."}])
    for _ in range(2):
        boot = runtime_for(paid)
        try:
            boot.start()
            assert boot.wait(timeout=3) and not boot.blocked
            assert boot.store.deliveries(parent, [notice]) == {notice: "done"}
            assert [r.entry.get("inbox") for r in boot.read_records(parent)
                    if entries.has(r.entry, "turn_end")] == ["opening", notice]
            assert boot.read_records(child)[-1] == end and len(paid.calls) == 1
            assert boot.store.deliveries(child, [task["id"]]) == {task["id"]: "done"}
            assert (len(refreshes), len(inferences)) == ((1, 0) if deny else (0, 1))
        finally:
            boot.stop()
            boot.store.close()


@pytest.mark.parametrize("removed_window", [False, True])
def test_refresh_denial_during_fallback_resume_stops_the_turn(paths, tmp_path, monkeypatch, removed_window):
    primary = CUSTOM_PAID_MODEL if removed_window else "openai/prism-small"
    models = paths.home / "models.toml"
    if removed_window:
        models.write_text(CUSTOM_PAID_CONFIG + CUSTOM_PAID_WINDOW)
        monkeypatch.setattr(servers, "read_directory", lambda *args: None)
    paid = ScriptedModel([{"raise": openai.APIConnectionError(
        request=httpx2.Request("POST", "https://api.openai.com/v1/responses"),
    )}])
    refreshes, inference = [], []

    def provider(request):
        url = str(request.url)
        if request.url.path == "/v1/models":
            return httpx2.Response(200, json={"models": []})
        if url == PROVIDER.discovery_url:
            return httpx2.Response(200, json={})
        if url == PROVIDER.default_endpoints["token_endpoint"]:
            refreshes.append((request.method, parse_qs(request.content.decode())["grant_type"]))
            return httpx2.Response(401, json={"error": "invalid_client"})
        assert url == PROVIDER.resource + "/responses"
        inference.append(request)
        return completed(output=[{
            "type": "function_call", "name": "usage", "namespace": "zero",
            "id": "fc_start", "call_id": "call_start", "arguments": "{}",
        }])

    accounts = make_kernel(transport=httpx2.MockTransport(provider))
    use_kernel(monkeypatch, accounts)
    registration_id = install_account(accounts)

    def make_session(sid, info, log=None, ask=PARK):
        return assembly.server_session(
            paths, sid, info, log=log, ask=ask, client=paid,
            fallback_model=MODEL, limits={"model_retries": 0},
        )

    first = build_runtime(paths, make_session, model=primary, mcp_servers=None)
    append = Log.append

    def cut_after_step(log, kind, /, **fields):
        record = append(log, kind, **fields)
        if kind in ("step", "turn_end"):
            raise TurnInterrupted
        return record

    def cut_before_end(_hook, _turn):
        raise TurnInterrupted

    try:
        submitted = Server(first, paths).answer({
            "message": "session/submit", "id": "first", "text": "Collect observations.",
            "source": "cli", "mode": "full", "workspace": str(tmp_path),
        })
        assert submitted["admitted"], submitted
        sid = submitted["session"]
        with monkeypatch.context() as cut:
            cut.setattr(Log, "append", cut_after_step)
            cut.setattr(BudgetLimit, "turn_end", cut_before_end)
            with pytest.raises(TurnInterrupted):
                first.run_turn(sid, first.store.next_queued(sid))
        result, = [r.entry for r in first.read_branch(sid) if entries.has(r.entry, "tool_result")]
        assert result.get("ran")
        assert len(paid.calls) == len(inference) == 1 and refreshes == []
    finally:
        first.stop()
        first.store.close()

    if removed_window:
        models.write_text(CUSTOM_PAID_CONFIG)
    expire_bearer_for(accounts, registration_id)
    assert accounts.require_ready() == registration_id
    again = build_runtime(paths, make_session, model=primary, mcp_servers=None)
    try:
        again.start()
        assert again.wait(timeout=3)
        branch = again.read_branch(sid)
        end = branch[-1]
        assert entries.has(end.entry, "turn_end") and end.entry.get("outcome") == "failed"
        assert end.entry.get("disposition") == timeline.AUTHORIZATION_DENIED
        assert "ChatGPT refused the sign-in request (HTTP 401)" in end.entry.get("detail")
        assert [r.entry for r in branch if entries.has(r.entry, "tool_result")] == [result]
        assert [row["id"] for row in again.store.rows(sid)] == ["first"]
        assert refreshes == [("POST", ["refresh_token"])]
        assert len(paid.calls) == len(inference) == 1
    finally:
        again.stop()
        again.store.close()


@pytest.mark.parametrize("failure", [
    "signed_out", "missing_workspace", "resume_limit", "queued_signed_out", "queued_refused",
])
def test_non_hook_failure_settles_the_turn(paths, tmp_path, monkeypatch, failure):
    inference = []
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cut_at = datetime.now().astimezone().replace(microsecond=0) - timedelta(hours=6)
    started_at = cut_at - timedelta(seconds=90)
    queued = failure.startswith("queued")
    inbox = "followup" if queued else "parent"

    def provider(request):
        url = str(request.url)
        if request.url.path == "/v1/models":
            return httpx2.Response(200, json={"models": []})
        if url == PROVIDER.discovery_url:
            return httpx2.Response(200, json={"revocation_endpoint": REVOKE})
        if url == REVOKE:
            return httpx2.Response(200, json={})
        assert url == PROVIDER.resource + "/responses"
        inference.append(url)
        return completed("Unexpected inference.")

    accounts = make_kernel(transport=httpx2.MockTransport(provider))
    use_kernel(monkeypatch, accounts)
    install_account(accounts)
    append = Log.append

    def append_before_crash(log, kind, /, **fields):
        if kind == "user":
            fields["time"] = started_at.isoformat()
        return append(log, kind, **fields)

    first = build_runtime(paths, model=MODEL, mcp_servers=None)
    try:
        submitted = Server(first, paths).answer({
            "message": "session/submit", "id": "parent", "text": "Collect observations.",
            "source": "cli", "workspace": str(workspace),
        })
        assert submitted["admitted"], submitted
        sid = submitted["session"]
        session = first.harness(sid)
        with monkeypatch.context() as clock:
            clock.setattr(Log, "append", append_before_crash)
            session.open_turn("Collect observations.", inbox="parent", source="cli")
        row, = first.store.rows(sid)
        first.store.begin(row["arrival"], sid)
        if queued:
            session.write("turn_end", inbox="parent", outcome="answered", answer="First observation saved.",
                          time=cut_at.isoformat(), seconds=90.0, agent_seconds=90.0, wait_seconds=0.0)
            first_turn, = timeline.turns(session.log.branch())
            first.store.finish(row["arrival"], sid, "idle", session.log.last_seq)
            first.store.admit(inbox, sid, "user", "cli", {"text": "Collect the next observation."})
        else:
            call = entries.make("tool_call", id="call-observe", origin="model", fields={
                "call_id": "call-observe", "name": "read_file", "arguments": '{"path":"note.txt"}',
                "namespace": "zero",
            })
            session.write("assistant", step=1, entries=(call,), prompt_tokens=100,
                          cached_tokens=10, completion_tokens=20, time=cut_at.isoformat())
            use = turn_use(session.log.unfinished_turn(), session.settings, now=cut_at.isoformat())
            assert use.seconds == 90 and use.weighted_tokens > 0
        if failure == "queued_refused":
            first.store.update_session(sid, confinement="read-only")
        if failure == "resume_limit":
            first.store.write(lambda db: db.execute(
                "UPDATE inbox SET resume_count = ? WHERE id = ?", (MAX_RESUMES, inbox),
            ))
    finally:
        first.stop()
        first.store.close()

    if "signed_out" in failure:
        assert accounts.logout() == "revoked"
    elif failure == "missing_workspace":
        workspace.rmdir()
    again = build_runtime(paths, model=MODEL, mcp_servers=None)
    try:
        again.start()
        assert again.wait(timeout=3)
        records = again.read_branch(sid)
        end = records[-1]
        assert entries.has(end.entry, "turn_end")
        assert end.entry.get("inbox") == inbox and end.entry.get("outcome") == "failed"
        detail = end.entry.get("detail")
        assert {
            "signed_out": PROVIDER.signed_out,
            "queued_signed_out": PROVIDER.signed_out,
            "queued_refused": "Submit a new pinned turn",
            "missing_workspace": "workspace",
            "resume_limit": "cut off after 3 resumes",
        }[failure] in detail
        turns = timeline.turns(records)
        assert [turn["outcome"] for turn in turns] == (["answered", "failed"] if queued else ["failed"])
        if queued:
            assert turns[0] == first_turn
        else:
            assert records[0].log_format == timeline.LOG_FORMAT
            assert end.time == cut_at.isoformat()
            assert end.entry.get("agent_seconds") == 90.0
            assert log_use(again.log(sid).path).weighted_tokens == use.weighted_tokens
            closed, = [result for record in again.read_branch(sid)
                       for result in replay.result_entries(record.entry)]
            assert closed.created_at == cut_at.isoformat() and closed.get("closed") == "unknown"
        assert again.store.deliveries(sid, [inbox]) == {inbox: "done"}
        assert inference == []
    finally:
        again.stop()
        again.store.close()


@pytest.mark.parametrize("recovery", ["primary_reply", "fallback_reply", "fallback_resume"])
def test_signed_out_recovery_settles_the_turn_at_the_cut(paths, tmp_path, monkeypatch, recovery):
    cut_at = datetime.now().astimezone().replace(microsecond=0) - timedelta(hours=6)
    started_at = cut_at - timedelta(seconds=90)
    fallback = recovery.startswith("fallback")
    parked = recovery.endswith("reply")
    primary = "openai/prism-small" if fallback else MODEL
    paid = ScriptedModel([{"raise": openai.APIConnectionError(
        request=httpx2.Request("POST", "https://api.openai.com/v1/responses"),
    )}])

    def make_session(sid, info, log=None, ask=PARK):
        return assembly.server_session(
            paths, sid, info, log=log, ask=ask, client=paid if fallback else None,
            fallback_model=MODEL if fallback else None, limits={"model_retries": 0},
        )

    calls = [
        ("usage", {}),
        ("ask", {"question": "Which observation should go first?"}),
    ]
    inference = []

    def provider(request):
        url = str(request.url)
        if request.url.path == "/v1/models":
            return httpx2.Response(200, json={"models": []})
        if url == PROVIDER.discovery_url:
            return httpx2.Response(200, json={"revocation_endpoint": REVOKE})
        if url == REVOKE:
            return httpx2.Response(200, json={})
        assert url == PROVIDER.resource + "/responses"
        inference.append(url)
        name, arguments = calls[len(inference) - 1]
        count = len(inference)
        return completed(output=[{
            "type": "function_call", "name": name, "namespace": "zero", "id": f"fc_{count}",
            "call_id": f"call_{count}", "arguments": json.dumps(arguments),
        }])

    accounts = make_kernel(transport=httpx2.MockTransport(provider))
    use_kernel(monkeypatch, accounts)
    install_account(accounts)
    append = Log.append

    def append_before_crash(log, kind, /, **fields):
        recorded_at = started_at if kind in ("session", "user") else cut_at
        record = append(log, kind, **{**fields, "time": recorded_at.isoformat()})
        if not parked and kind == "step":
            raise TurnInterrupted
        return record

    def interrupt_end(_hook, _turn):
        raise TurnInterrupted

    first = build_runtime(paths, make_session, model=primary, mcp_servers=None)
    try:
        sent = Server(first, paths).answer({
            "message": "session/submit", "id": "parent", "text": "Collect observations.",
            "source": "cli", "workspace": str(tmp_path), "mode": "full",
        })
        assert sent["ok"], sent
        sid = sent["session"]
        with monkeypatch.context() as clock:
            clock.setattr(Log, "append", append_before_crash)
            if parked:
                first.start()
                assert first.wait(timeout=3)
            else:
                clock.setattr(BudgetLimit, "turn_end", interrupt_end)
                with pytest.raises(TurnInterrupted):
                    first.run_turn(sid, first.store.next_queued(sid))
        ask = first.store.open_ask(sid)
        assert (ask is not None and ask["kind"] == "question") if parked else ask is None
        assert len(inference) == (2 if parked else 1)
        session = first.live[sid]
        pending = session.log.unfinished_turn()
        assert pending[-1].time == cut_at.isoformat()
        assert timeline.final_answer(pending) is None
        if fallback:
            assert len(paid.calls) == 1
            assert any(r.entry.get("fallback") == MODEL for r in pending)
        use = turn_use(pending, session.settings, now=cut_at.isoformat())
        assert use.seconds == 90.0 and use.weighted_tokens > 0
    finally:
        first.stop()
        first.store.close()

    assert accounts.logout() == "revoked"
    inference.clear()
    paid.calls.clear()
    again = build_runtime(paths, make_session, model=primary, mcp_servers=None)
    try:
        again.start()
        if parked:
            assert again.store.open_ask(sid)["id"] == ask["id"]
            replied = Server(again, paths).answer({
                "message": "session/submit", "id": "reply", "session": sid, "reply_to": ask["id"],
                "text": "Start with the second observation.", "source": "cli",
            })
            assert replied["ok"], replied
        assert again.wait(timeout=3)
        end = again.read_branch(sid)[-1]
        assert entries.has(end.entry, "turn_end") and end.entry.get("inbox") == "parent"
        assert end.entry.get("outcome") == "failed" and PROVIDER.signed_out in end.entry.get("detail")
        assert end.time == cut_at.isoformat() and end.entry.get("agent_seconds") == 90.0
        assert again.store.open_ask(sid) is None
        deliveries = {"parent": "done"}
        if parked:
            cancelled, = again.store.query("SELECT status FROM asks WHERE id = ?", ask["id"])
            assert cancelled["status"] == "cancelled"
            deliveries["reply"] = "done"
        assert again.store.deliveries(sid, list(deliveries)) == deliveries
        assert log_use(again.log(sid).path).weighted_tokens == use.weighted_tokens
        assert not again.blocked and inference == paid.calls == []
    finally:
        again.stop()
        again.store.close()


@pytest.mark.parametrize("after_hook", [False, True])
def test_signed_out_fallback_with_saved_answer_and_queued_steer(
    paths, tmp_path, monkeypatch, after_hook,
):
    inference, requests = [], []
    paid_model = "openai/prism-small"
    paid = ScriptedModel([
        {"raise": openai.APIConnectionError(
            request=httpx2.Request("POST", "https://api.openai.com/v1/responses"),
        )},
        {"content": "Follow-up answered."},
    ])
    answer = "The saved closing answer."
    steer = "One more observation."

    def provider(request):
        url = str(request.url)
        requests.append(url)
        if request.url.path == "/v1/models":
            return httpx2.Response(200, json={"models": []})
        if url == PROVIDER.discovery_url:
            return httpx2.Response(200, json={"revocation_endpoint": REVOKE})
        if url == REVOKE:
            return httpx2.Response(200, json={})
        assert url == PROVIDER.resource + "/responses"
        inference.append(url)
        assert len(inference) == 1
        return completed(answer)

    accounts = make_kernel(transport=httpx2.MockTransport(provider))
    use_kernel(monkeypatch, accounts)
    install_account(accounts)

    def session(sid, info, log=None, ask=PARK):
        return assembly.server_session(
            paths, sid, info, log=log, ask=ask, client=paid, fallback_model=MODEL,
            limits={"model_retries": 0},
        )

    first = build_runtime(paths, session, model=paid_model, mcp_servers=None)
    try:
        submitted = Server(first, paths).answer({
            "message": "session/submit", "id": "turn", "text": "Close the task.",
            "source": "cli", "workspace": str(tmp_path), "mode": "full",
        })
        assert submitted["admitted"], submitted
        sid = submitted["session"]

        def interrupt_at_end(_hook, turn):
            assert turn.answer == answer
            raise TurnInterrupted

        append = Log.append

        def interrupt_after_hook(log, kind, /, **fields):
            if kind == "turn_end":
                assert fields["answer"] == answer
                raise TurnInterrupted
            return append(log, kind, **fields)

        with monkeypatch.context() as cut:
            if after_hook:
                cut.setattr(Log, "append", interrupt_after_hook)
            else:
                cut.setattr(BudgetLimit, "turn_end", interrupt_at_end)
            row, = first.store.rows(sid)
            with pytest.raises(TurnInterrupted):
                first.run_turn(sid, row)
        first.store.admit("steer", sid, "user", "cli", {"text": steer, "handled_as": "steered"})
        pending = first.read_log(sid).unfinished_turn()
        cutoff_at = pending[-1].time
        assert timeline.final_answer(pending) == answer
        assert len(paid.calls) == len(inference) == 1
    finally:
        first.stop()
        first.store.close()
    assert accounts.logout() == "revoked"
    requests_before_boot = requests.copy()
    again = build_runtime(paths, session, model=paid_model, mcp_servers=None)
    try:
        with monkeypatch.context() as boot:
            boot.setattr(again, "dispatch", lambda *_args: None)
            again.start()
            again.run_turn(sid, again.store.next_queued(sid))
        records = again.read_branch(sid)
        receipt, = [r for r in records if entries.has(r.entry, "turn_end")]
        end = receipt.entry
        assert end.get("answer") == answer and receipt.time == cutoff_at
        assert end.get("outcome") == "answered"
        assert end.get("inbox") == "turn"
        assert again.store.deliveries(sid, ["turn", "steer"]) == {
            "turn": "done", "steer": "queued",
        }
        assert not any(r.entry.get("kind") == "restarted" for r in records)
        assert end.get("disposition") == timeline.AUTHORIZATION_DENIED
        assert len(paid.calls) == 1 and requests == requests_before_boot

        again.dispatch()
        assert again.wait(timeout=3)
        records = again.read_branch(sid)
        delivered, = [r.entry for r in records if entries.has(r.entry, "user_message")
                      and r.entry.get("inbox") == "steer"]
        assert not delivered.get("steer")
        last = records[-1].entry
        assert last.get("inbox") == "steer" and last.get("answer") == "Follow-up answered."
        assert again.store.deliveries(sid, ["steer"]) == {"steer": "done"}
        assert len(paid.calls) == 2 and requests == requests_before_boot
    finally:
        again.stop()
        again.store.close()


@pytest.mark.parametrize("cut_at", [
    "saved_answer", "before_end", "saved_with_steer", "recovery_receipt", "recovery_end",
])
def test_primary_siwc_settles_the_log_while_signed_out(paths, tmp_path, monkeypatch, cut_at):
    requests = []

    def provider(request):
        url = str(request.url)
        requests.append(url)
        if request.url.path == "/v1/models":
            return httpx2.Response(200, json={"models": []})
        if url == PROVIDER.discovery_url:
            return httpx2.Response(200, json={"revocation_endpoint": REVOKE})
        if url == REVOKE:
            return httpx2.Response(200, json={})
        assert url == PROVIDER.resource + "/responses" and requests.count(url) == 1
        assert accounts.logout() == "revoked"
        return completed("Saved answer.")

    accounts = make_kernel(transport=httpx2.MockTransport(provider))
    use_kernel(monkeypatch, accounts)
    install_account(accounts)
    with_steer = cut_at == "saved_with_steer"
    before_end = cut_at in ("before_end", "recovery_receipt", "recovery_end") or with_steer
    turn_started_at = datetime.now().astimezone().replace(microsecond=0) - timedelta(hours=6)
    turn_cut_at = turn_started_at + timedelta(seconds=90)

    first = build_runtime(paths, model=MODEL, mcp_servers=None)
    try:
        submitted = Server(first, paths).answer({
            "message": "session/submit", "id": "turn", "model": MODEL,
            "text": "Give the result.", "source": "cli", "workspace": str(tmp_path),
        })
        assert submitted["admitted"], submitted
        sid = submitted["session"]
        append = Log.append
        def interrupt_handoff(_hook, turn):
            assert turn.answer == "Saved answer."
            raise TurnInterrupted

        def write_before_restart(log, kind, /, **fields):
            when = turn_started_at if kind in ("session", "user") else turn_cut_at
            return append(log, kind, **{**fields, "time": when.isoformat()})

        def interrupt_end(log, kind, /, **fields):
            if kind == "assistant":
                # An older optional compaction could record this without ending the turn.
                append(log, "context/compaction_failed", reason="line", stop_outcome="failed",
                       error="Fixture compaction unavailable.", detail="Compaction unavailable.")
            if kind == "turn_end":
                assert fields["answer"] == "Saved answer."
                assert fields["outcome"] == "answered"
                raise TurnInterrupted
            return append(log, kind, **fields)

        with monkeypatch.context() as cut:
            if before_end:
                cut.setattr(BudgetLimit, "turn_end", interrupt_handoff)
                cut.setattr(Log, "append", write_before_restart)
            else:
                cut.setattr(Log, "append", interrupt_end)
            row, = first.store.rows(sid)
            with pytest.raises(TurnInterrupted):
                first.run_turn(sid, row)
        assert accounts.not_ready_reason() == PROVIDER.signed_out
        failures = [r.entry for r in first.read_branch(sid)
                    if entries.has(r.entry, "compaction_failed")]
        if before_end:
            assert failures == []
            if with_steer:
                first.store.admit("steer", sid, "user", "cli", {"text": "Follow up."})
        else:
            first.store.write(lambda db: db.execute(
                "UPDATE inbox SET resume_count = ? WHERE id = ?", (MAX_RESUMES, "turn"),
            ))
    finally:
        first.stop()
        first.store.close()

    def no_model(*_args, **_fields):
        pytest.fail("finishing the saved turn built a model")

    recorded_requests = requests.copy()
    if cut_at in ("recovery_receipt", "recovery_end"):
        interrupted = build_runtime(paths, model=MODEL, mcp_servers=None)
        try:
            def interrupt_recovery(log, kind, /, **fields):
                record = append(log, kind, **fields)
                if kind == "turn_end":
                    raise TurnInterrupted
                return record

            publish = interrupted.publish

            def interrupt_notification(sid, event):
                if ((record := event.get("record")) is not None
                        and entries.has(record.entry, "turn_end")):
                    raise TurnInterrupted
                return publish(sid, event)

            with monkeypatch.context() as cut:
                if cut_at == "recovery_end":
                    cut.setattr(Log, "append", interrupt_recovery)
                else:
                    cut.setattr(interrupted, "publish", interrupt_notification)
                row, = interrupted.store.rows(sid)
                with pytest.raises(TurnInterrupted):
                    interrupted.run_turn(sid, row)
        finally:
            interrupted.stop()
            interrupted.store.close()

    session = None if with_steer else no_model
    again = build_runtime(paths, session, model=MODEL, mcp_servers=None)
    try:
        again.start()
        assert again.wait(timeout=3)
        records = [r.entry for r in again.read_branch(sid)]
        end, = [entry for entry in records
                if entries.has(entry, "turn_end") and entry.get("inbox") == "turn"]
        assert end.get("answer") == "Saved answer."
        assert end.get("outcome") == "answered"
        assert requests == recorded_requests
        assert accounts.not_ready_reason() == PROVIDER.signed_out
        if with_steer:
            delivered, = [entry for entry in records if entries.has(entry, "user_message")
                          and entry.get("inbox") == "steer"]
            assert not delivered.get("steer")
            assert records[-1].get("inbox") == "steer"
            assert records[-1].get("detail") == PROVIDER.signed_out
            assert again.store.deliveries(sid, ["turn", "steer"]) == {
                "turn": "done", "steer": "done",
            }
        if before_end:
            assert end.created_at == turn_cut_at.isoformat()
            assert end.get("agent_seconds") == 90.0
    finally:
        again.stop()
        again.store.close()


def test_prepared_send_and_feature_probe_keep_route_owned_fields(paths, monkeypatch):
    sent = []

    def provider(request):
        assert str(request.url) == PROVIDER.resource + "/responses"
        assert request.headers["x-openai-chatpass-test"] == "codex-direct"
        body = json.loads(request.content)
        sent.append(body)
        assert not body.keys() & servers.APIS["responses"].SUBSCRIPTION_FIELDS_OMITTED
        assert body["store"] is False and body["stream"] is True
        return completed('{"colour":"blue"}')

    accounts = make_kernel(transport=httpx2.MockTransport(provider))
    use_kernel(monkeypatch, accounts)
    install_account(accounts)
    resolved = servers.resolve(MODEL, refresh=False)
    route, served = resolved
    model = servers.Model(MODEL, resolved=resolved, timeout=1, effort="xhigh")
    messages = (
        entries.root("system_prompt", "system", text="Initial instructions."),
        entries.root("text", "user", text="Hello"),
        entries.root("text", "system", text="Later instructions."),
    )
    prepared = model.prepare_request(messages, [])
    assert prepared.body["instructions"] == "Initial instructions."
    assert prepared.body["input"][-1]["role"] == "developer"
    body = {**prepared.body, **dict.fromkeys(route.api.SUBSCRIPTION_FIELDS_OMITTED, "unsupported"),
            "store": True, "stream": False}
    model.call(messages, [], prepared=replace(prepared, body=body), max_output_tokens=64)
    assert sent[0]["reasoning"]["effort"] == "xhigh"
    with servers.make_client(MODEL, 1, server=route) as client:
        found = features.measure(MODEL, route.api, client, served, 1, server=route,
                                 tools=True, effort="xhigh")
    assert found["tool_efforts"]["xhigh"] is True
    probe = sent[1]
    assert probe["tool_choice"] == "none"
    assert probe["tools"][0]["type"] == "namespace" and probe["tools"][0]["name"] == "zero"


def test_paid_responses_keep_output_cap_and_ordinary_function_tools(discovered):
    def provider(request):
        assert "x-openai-chatpass-test" not in request.headers
        body = json.loads(request.content)
        assert body["max_output_tokens"] == 99
        assert body["tools"][0]["type"] == "function"
        return completed("Ready.")

    with httpx2.Client(transport=httpx2.MockTransport(provider)) as http:
        with openai.OpenAI(api_key="fixture-paid", http_client=http, max_retries=0) as client:
            model = servers.Model("openai/prism-small", client, timeout=1)
            conversation = (entries.root("text", "user", text="Hello."),)
            tools = [{"type": "function", "function": {"name": "sample"}}]
            assert model.call(conversation, tools, max_output_tokens=99).content == "Ready."
