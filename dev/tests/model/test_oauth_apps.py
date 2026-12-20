"""Provider-generic sign-in and account control across ZERO's app clients."""

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from io import StringIO
from urllib.parse import parse_qs

import httpx2
import pytest

from apps.cli import commands
from apps.tui.app import ZeroApp
from apps.tui.connect_view import LoginView, ServersView
from client.connection import Connection
from components.model import auth_providers, connect, features, servers
from components.model.auth_providers import OPENAI_SIWC, ModelAuthAdapter
from custody import AuthProvider, oauth
from protocol import version
from server import peers
from server.main import build_runtime
from server.server import Server
from test_auth_custody_oauth import callback_url, signing_key
from test_connect_view import pick
from test_credentials_wire import door_request, wire_request
from test_siwc import (
    CLIENT_ID, GRANT_SCOPES, MODEL, PROVIDER, REVOKE, Listener, identity,
    install_account, make_kernel, provider_keys, use_kernel,
)
from test_tui import FakeZeroServer, drive, row, shown, until


@pytest.fixture
def app_clients(paths, monkeypatch):
    runtime = build_runtime(paths)
    server = Server(runtime, paths)
    server.app_token.make()
    monkeypatch.setattr(peers, "peer_of", lambda connection: (None, None))
    monkeypatch.setattr("client.connection.request", lambda path, payload, timeout: wire_request(server, payload))
    monkeypatch.setattr("apps.tui.app.desktop_theme", lambda: "zero-dark")
    monkeypatch.setattr(oauth, "CallbackServer", Listener)
    browser = Connection(paths, source="web", relayed=True)

    def post(message, **fields):
        return door_request(browser, {"message": message, **fields})

    try:
        yield runtime, Connection(paths, source="cli"), Connection(paths, source="tui"), post
    finally:
        runtime.stop()
        runtime.store.close()


def test_manual_cli_callback_reaches_rpc_once_and_never_enters_message_replies(
    app_clients, paths, monkeypatch, signing_key, capsys,
):
    runtime, cli, tui, web = app_clients
    exchanged = []
    code = "synthetic-private-callback-code"
    name = OPENAI_SIWC.server_name
    manager = None

    def provider(request):
        if str(request.url) == PROVIDER.discovery_url:
            return httpx2.Response(200, json={"issuer": PROVIDER.issuer})
        if str(request.url) == PROVIDER.default_endpoints["jwks_uri"]:
            return httpx2.Response(200, json=provider_keys(signing_key, "current"))
        assert str(request.url) == PROVIDER.default_endpoints["token_endpoint"]
        fields = parse_qs(request.content.decode())
        attempt = manager.find(manager.pending_login()["login_id"])
        exchanged.append(fields["code"])
        return httpx2.Response(200, json={
            "id_token": identity(signing_key, nonce=attempt.nonce),
            "access_token": "fixture-bearer", "scope": GRANT_SCOPES, "expires_in": 3600,
        })

    kernel = make_kernel(transport=httpx2.MockTransport(provider))
    use_kernel(monkeypatch, kernel)
    manager = runtime.services["models"].login_manager(OPENAI_SIWC)
    sent = []
    complete = cli.login_complete

    def record(server, login_id, url):
        sent.append((server, login_id, url))
        return complete(server, login_id, url)

    monkeypatch.setattr(cli, "login_complete", record)

    class CallbackInput(StringIO):
        def readline(self):
            listing = web("model/server/list")
            pending = next(item["pending_login"] for item in listing["servers"] if item["name"] == name)
            attempt = manager.find(pending["login_id"])
            assert tui.login_status(attempt.login_id, name)["status"] == "pending"
            assert "Proof device" in parse_qs(attempt.auth_url.split("?", 1)[1])["agent_name_hint"][0]
            forged = web("model/server/login_complete", name=name, login_id=attempt.login_id,
                         callback_url=callback_url(attempt, client_id=CLIENT_ID, code=code).replace(
                             "127.0.0.1", "invalid.example.test",
                         ))
            assert forged == {"ok": False, "error": "Invalid sign-in callback."}
            assert not exchanged
            return callback_url(attempt, code=code, client_id=CLIENT_ID) + "\n"

    output = []
    argv = ["model", "login", name, "--manual", "--no-browser", "--device-name", "Proof device"]
    assert commands.run(argv, cli, out=output.append, stdin=CallbackInput()) == 0
    assert exchanged == [[code]] and len(sent) == 1
    assert code not in repr((argv, output, capsys.readouterr()))
    login_id = sent[0][1]
    attempt = manager.find(login_id)
    assert attempt.listener.closed.is_set()
    message_id = attempt.remote_message_id
    assert message_id
    payload = {"name": name, "login_id": login_id, "callback_url": sent[0][2], "id": message_id}
    assert web("model/server/login_complete", **payload) == {
        "ok": True, "login_id": login_id, "status": "completed",
    }
    assert exchanged == [[code]]
    assert not runtime.store.query("SELECT id FROM message_replies WHERE message = ?", "model/server/login_complete")
    assert paths.db.is_file()
    for database in paths.db.parent.glob("state.sqlite*"):
        assert code.encode() not in database.read_bytes()
    assert tui.account_list(name)["accounts"][0]["active"]
    accounts_out = []
    assert commands.run(["model", "accounts", name], cli, out=accounts_out.append) == 0
    assert "Proof device" in accounts_out[0]


def test_account_switch_and_fenced_disconnect_are_shared_across_clients(app_clients, monkeypatch):
    runtime, cli, tui, web = app_clients
    requests = []
    name = OPENAI_SIWC.server_name

    def provider(request):
        if str(request.url) == PROVIDER.discovery_url:
            return httpx2.Response(200, json={"issuer": PROVIDER.issuer, "revocation_endpoint": REVOKE})
        if str(request.url) == REVOKE:
            requests.append(("disconnect", parse_qs(request.content.decode())["token"][0]))
            return httpx2.Response(503)
        assert str(request.url) == PROVIDER.resource + "/models"
        bearer = request.headers["Authorization"].split()[-1]
        requests.append(("directory", bearer))
        return httpx2.Response(200, json={"data": [{"id": bearer}]})

    kernel = make_kernel(transport=httpx2.MockTransport(provider))
    use_kernel(monkeypatch, kernel)
    first = install_account(kernel, subject="first", client_id="oaiapp_first", bearer="fixture-first")
    second = install_account(kernel, subject="second", client_id="oaiapp_second",
                             bearer="fixture-second", refresh="fixture-second-refresh")
    initial = tui.models(server=name, cached=True)
    assert initial["servers"][0]["models"] == [name + "/fixture-second"]
    model, _ = servers.resolve(MODEL, refresh=False)
    features.save_record(MODEL, {"api": model.api.NAME, "route": model.feature_route(model.connection_key()),
                                 "features": {"strict_json": True}})
    assert tui.features(MODEL, cached_only=True)["features"]["strict_json"] is True

    output = []
    assert commands.run(["model", "accounts", name, "--use", first, "--json"], cli, out=output.append) == 0
    assert json.loads(output[-1])["account"]["registration_id"] == first
    assert name not in runtime.services["models"].directories
    assert features.features_file() not in features.CACHE
    assert tui.features(MODEL, cached_only=True)["registration_id"] == first
    assert tui.features(MODEL, cached_only=True)["features"]["strict_json"] is None
    assert tui.models(server=name, cached=True)["servers"][0]["models"] == [name + "/fixture-first"]
    assert [request for request in requests if request[0] == "directory"] == [
        ("directory", "fixture-second"), ("directory", "fixture-first"),
    ]

    # Simulate a crash after the durable fence but before moving the token.
    kernel._fence_disconnect(second)
    accounts = web("model/server/account/list", name=name)["accounts"]
    fenced = next(account for account in accounts if account["registration_id"] == second)
    assert fenced["disconnect_pending"] and fenced["revocation_status"] == "pending"
    assert not fenced["signed_in"] and not fenced["inference_ready"]
    assert tui.credentials_status()["pending_disconnects"] == 1
    assert commands.run(["model", "accounts", "--retry-disconnect", "--json"], cli, out=output.append) == 0
    assert json.loads(output[-1])["revocation"] == "pending_remote_confirmation"
    assert requests[-1] == ("disconnect", "fixture-second-refresh")
    cleared = web("model/server/logout", name=name, registration_id=second, force_local=True)
    assert cleared["revocation"] == "local_only_forced"
    assert cleared["account"]["registration_id"] == first
    assert next(account for account in tui.account_list(name)["accounts"]
                if account["registration_id"] == second)["disconnect_pending"] is False
    assert tui.credentials_status()["pending_disconnects"] == 0

    third = install_account(kernel, subject="third", client_id="oaiapp_third")
    fourth = install_account(kernel, subject="fourth", client_id="oaiapp_fourth")
    assert cli.account_use(name, first)["account"]["registration_id"] == first
    kernel._fence_disconnect(third)
    kernel._fence_disconnect(fourth)
    count = len(requests)
    assert commands.run(["model", "accounts", "--retry-disconnect"], cli, out=output.append) == 1
    assert len(requests) == count and kernel.active_id() == first
    assert commands.run(["model", "accounts", "--retry-disconnect", third, "--force-local", "--json"],
                        cli, out=output.append) == 0
    assert json.loads(output[-1])["revocation"] == "local_only_forced"
    assert tui.credentials_status()["pending_disconnects"] == 1 and kernel.active_id() == first


def test_tui_retries_and_clears_the_fenced_registration(app_clients, monkeypatch, tmp_path):
    _, cli, tui, web = app_clients
    name = OPENAI_SIWC.server_name
    kernel = make_kernel(transport=httpx2.MockTransport(lambda request: httpx2.Response(503)))
    use_kernel(monkeypatch, kernel)
    pending = install_account(kernel, subject="pending", client_id="oaiapp_pending",
                              agent_name_hint="ZERO (workstation-a)")
    active = install_account(kernel, subject="active", client_id="oaiapp_active",
                             agent_name_hint="ZERO (workstation-b)")
    kernel._fence_disconnect(pending)
    account = next(row for row in tui.account_list(name)["accounts"] if row["registration_id"] == pending)
    calls = []
    fake = FakeZeroServer([row("s")], {})
    fake.servers = tui.servers

    def disconnect(server, identifier, force_local):
        reply = tui.logout(server, identifier, force_local)
        calls.append((server, identifier, force_local, reply["revocation"]))
        return reply

    fake.logout = disconnect
    app = ZeroApp(fake, str(tmp_path), session="s")

    async def steps(pilot):
        view = ServersView(app)
        app.push_screen(view)
        await until(pilot, lambda: any(view.rows))
        view.selected = next(i for i, item in enumerate(view.rows) if item and item["name"] == name)
        view.draw()
        assert "Disconnect pending" in shown(view.query_one("#rows"))
        assert "ZERO (workstation-b)" in shown(view.query_one("#rows"))
        assert "ZERO (workstation-b)" in shown(view.query_one("#preview"))
        await pilot.resize_terminal(46, 17)
        selected = view.selected
        view.selected = 0
        view.draw()
        await pilot.pause()
        lines = shown(view.query_one("#rows")).splitlines()
        active_line = next(i for i, line in enumerate(lines) if "ZERO (workstation-b)" in line)
        assert "Disconnect pending" in lines[active_line - 1]
        await pilot.click("#rows", offset=(4, active_line))
        assert view.selected == selected
        assert "ZERO (workstation-b)" in shown(view.query_one("#preview"))
        await pilot.resize_terminal(126, 35)
        assert "ZERO (workstation-b)" in shown(view.query_one("#rows"))
        pending_label = f"{account['account_label']} · ZERO (workstation-a)"
        await pilot.press("enter")
        await pick(pilot, app, f"Retry disconnect · {pending_label}")
        await until(pilot, lambda: len(calls) == 1)
        assert calls[0] == (name, pending, False, "pending_remote_confirmation")
        await pilot.press("enter")
        await pick(pilot, app, f"Clear locally · {pending_label}")
        await until(pilot, lambda: len(calls) == 2)
        assert calls[1] == (name, pending, True, "local_only_forced")
        assert web("model/server/account/list", name=name)["accounts"] == cli.account_list(name)["accounts"]
        assert kernel.active_id() == active

    drive(app, steps)


def test_public_client_device_code_reaches_cli_tui_and_http(app_clients, monkeypatch, tmp_path):
    runtime, cli, tui, web = app_clients
    token_allowed = threading.Event()
    display_ready = threading.Event()
    output = []
    issuer = "https://device.example.test"
    provider = AuthProvider(
        "fixture_device", "Fixture Device", "device_code", issuer, "https://device-models.example.test/v1",
        issuer + "/discovery", ("invoke",), client_id="public-fixture", identity_mode="userinfo",
        inference_scopes=frozenset({"invoke"}),
    )
    adapter = ModelAuthAdapter(provider, "fixture_device_server")
    name = adapter.server_name
    monkeypatch.setitem(auth_providers.PROVIDERS, adapter.auth_id, adapter)
    connect.save_server(name, {"url": provider.resource, "auth": adapter.auth_id,
                              "reply_api": "responses", "billing": "subscription"})
    exchanges = []

    def exchange(request):
        if request.url.path == "/discovery":
            return httpx2.Response(200, json={"issuer": issuer, "device_authorization_endpoint": issuer + "/device",
                                             "token_endpoint": issuer + "/token", "userinfo_endpoint": issuer + "/user"})
        if request.url.path == "/device":
            assert parse_qs(request.content.decode())["client_id"] == ["public-fixture"]
            return httpx2.Response(200, json={
                "device_code": "private-device-code", "user_code": "SHOW-THIS",
                "verification_uri": issuer + "/verify", "verification_uri_complete": None,
                "expires_in": 180, "interval": 1,
            })
        if request.url.path == "/token":
            assert token_allowed.wait(15)
            exchanges.append(parse_qs(request.content.decode())["device_code"])
            return httpx2.Response(200, json={"access_token": "fixture-device-bearer", "expires_in": 3600,
                                             "scope": "invoke"})
        assert request.url.path == "/user"
        return httpx2.Response(200, json={"sub": "fixture", "email": "device@example.test"})

    use_kernel(monkeypatch, make_kernel(transport=httpx2.MockTransport(exchange), adapter=adapter), adapter)
    refused = web("model/server/login_start", name=name, protocol=11)
    assert refused["ok"] is False and refused["error"] == f"Update the client to protocol {version.PROTOCOL}."
    assert not runtime.services["models"].login_manager(adapter).pending_ids()
    fake = FakeZeroServer([row("s")], {})
    for method in ("servers", "login_start", "login_status", "login_cancel"):
        monkeypatch.setattr(fake, method, getattr(tui, method), raising=False)
    app = ZeroApp(fake, str(tmp_path), session="s")

    def printed(line):
        output.append(line)
        if "SHOW-THIS" in line:
            display_ready.set()

    async def show_in_tui(pilot):
        view = ServersView(app)
        app.push_screen(view)
        await until(pilot, lambda: any(item and item["name"] == name for item in view.rows))
        view.selected = next(i for i, item in enumerate(view.rows) if item and item["name"] == name)
        await pilot.press("enter")
        await until(pilot, lambda: isinstance(app.screen, LoginView))
        assert shown(app.screen.query_one("#sign-in-link")) == issuer + "/verify"
        assert "SHOW-THIS" in shown(app.screen.query_one("#user-code"))
        assert not app.screen.query("#paste-callback")
        token_allowed.set()
        await until(pilot, lambda: app.screen is view)
        assert web("model/server/account/list", name=name)["accounts"][0]["inference_ready"]

    with ThreadPoolExecutor(max_workers=1) as pool:
        pending_cli = pool.submit(commands.run, ["model", "login", name, "--no-browser"], cli, printed)
        try:
            assert display_ready.wait(6)
            listed = web("model/server/list")
            pending = next(item["pending_login"] for item in listed["servers"] if item["name"] == name)
            assert pending["flow"] == "device_code" and pending["user_code"] == "SHOW-THIS"
            assert pending["verification_uri_complete"] is None and "private-device-code" not in repr(listed)
            drive(app, show_in_tui)
        finally:
            token_allowed.set()
        assert pending_cli.result(timeout=6) == 0
    assert exchanges == [["private-device-code"]]
    assert issuer + "/verify" in output[0] and "private-device-code" not in repr(output)
