"""Custody v3 and its OAuth lifecycle across hosts and independent peers."""

import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import SimpleNamespace
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import uuid4

import httpx2
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from jsonschema import Draft202012Validator

import paths
from components.model import auth_providers, connect, servers
from components.model.auth_providers import OPENAI_SIWC, ModelAuthAdapter
from components.model.service import ModelService
from custody import (
    AuthProvider, CustodyError, CustodyLockedError, CustodyStore, DeviceCodeLoginAttempt,
    LoginManager, SignInError, oauth,
)
from dev.tests.test_custody import Crash, MemoryKeyring, labels
from protocol import schema
from test_siwc import (
    CLIENT_ID, GRANT_SCOPES, PROVIDER, REVOKE, Listener, account_entry, account_ref, expire_bearer_for,
    identity, install_account, make_kernel, provider_keys, status_until_done, use_kernel,
)


def retry_slot(store, row):
    from custody.store import revocations_for

    registry = store.registry()
    pending = revocations_for(registry, row)
    if pending:
        item, = pending
        return registry["revocable_tokens"][item["revocation_id"]]["slot_id"]
    return None


def callback_url(attempt, **fields):
    return attempt.redirect_uri + "?" + urlencode({"state": attempt.state, **fields})


def provider_state(kernel):
    return kernel.store.registry()["providers"][kernel.provider.provider_id]


def service_reply(message, reply):
    document = json.loads(schema.PATH.read_bytes())
    Draft202012Validator({
        "$defs": document["$defs"], "$ref": f"#/$defs/{schema.key(message)}.reply",
    }).validate(reply)
    return reply


@pytest.fixture(scope="module")
def signing_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def listener(monkeypatch):
    monkeypatch.setattr(oauth, "CallbackServer", Listener)


def test_models_directory_preserves_authorization_error_for_wrong_target(monkeypatch):
    wrong_target = httpx2.URL("https://elsewhere.example.test/v1/models")

    def unexpected_send(_request):
        pytest.fail("The unauthorized directory request reached the transport.")

    kernel = make_kernel(transport=httpx2.MockTransport(unexpected_send))
    open_client = kernel.http

    def change_target(request):
        request.url = wrong_target

    def client_with_wrong_target(*, event_hooks):
        return open_client(event_hooks={"request": [change_target, *event_hooks["request"]]})

    monkeypatch.setattr(kernel, "http", client_with_wrong_target)
    with pytest.raises(auth_providers.AuthorizationError, match="scoped to its model directory") as refused:
        OPENAI_SIWC.models_directory(kernel, "fixture-registration")
    assert refused.value.request.url == wrong_target


@pytest.mark.parametrize("failure", ["offline", "no_endpoint", "timeout", 204, 403, 503])
def test_disconnect_retry_survives_restart_and_refuses_directory_and_cached_client(failure, monkeypatch):
    sent = []
    failure_active = True

    def provider(request):
        url = str(request.url)
        sent.append(url)
        if url == PROVIDER.discovery_url:
            if failure_active and failure == "offline":
                raise httpx2.ConnectError("unreachable", request=request)
            if failure_active and failure == "no_endpoint":
                return httpx2.Response(200, json={})
            return httpx2.Response(200, json={"revocation_endpoint": REVOKE})
        if url == REVOKE:
            assert parse_qs(request.content.decode()) == {
                "token_type_hint": ["refresh_token"], "token": ["fixture-refresh"], "client_id": [CLIENT_ID],
            }
            if failure_active and failure == "timeout":
                raise httpx2.ReadTimeout("may have reached the provider", request=request)
            return httpx2.Response(failure if failure_active else 200)
        if request.url.path == "/v1/models":
            return httpx2.Response(200, json={"data": [{"id": "studio-fixture"}]})
        pytest.fail("An unavailable account sent an inference request")

    kernel = make_kernel(transport=httpx2.MockTransport(provider))
    use_kernel(monkeypatch, kernel)
    identifier = install_account(kernel)
    ref = account_ref(kernel, identifier)
    service, server = ModelService(), servers.find(OPENAI_SIWC.server_name)
    assert service.models_message({"server": server.name})["servers"][0]["models"] == [server.name + "/studio-fixture"]
    with servers.make_client(server.name, 1, server=server) as cached:
        reply = service_reply("model/server/logout", service.logout({"name": server.name}))
        assert reply["revocation"] == "pending_remote_confirmation"
        assert reply["account"] is None and reply["accounts"][0]["signed_in"] is False
        assert "revocation_slot_id" not in repr(reply) and reply["accounts"][0]["disconnect_pending"]
        if failure in ("offline", "no_endpoint"):
            assert REVOKE not in sent
        count = len(sent)
        with pytest.raises(auth_providers.AuthorizationError, match="Sign in with ChatGPT"):
            cached._client.post(PROVIDER.resource + "/responses")
        with pytest.raises(servers.ModelServerError, match="Sign in with ChatGPT"):
            servers.subscription_directory(server)
        denied = service.models_message({"server": server.name, "cached": True})["servers"][0]
        assert not denied["models"] and "Sign in with ChatGPT" in denied["error"]
        assert len(sent) == count

    reopened = make_kernel(transport=kernel.transport)
    pending = account_entry(reopened, identifier)
    assert pending["slot_id"] is None and pending["parts"] == []
    assert pending["auth_state"]["disconnect_pending"] is True
    assert pending["auth_state"]["revocation_status"] == "pending"
    assert pending["auth_state"]["revocation_error"]
    assert "fixture-refresh" not in repr(pending)
    assert len(retry_slot(reopened.store, pending)) == 32
    raw_slots = json.loads((reopened.store.directory / "auth.local.json").read_bytes())
    assert raw_slots == {retry_slot(reopened.store, pending): {"refresh_token": "fixture-refresh"}}
    assert reopened.store.get_credential(ref) is reopened.store.get_secret(ref) is None
    reopened.store.save("add", labels(), {"token": "unrelated-key"})
    raw_slots = json.loads((reopened.store.directory / "auth.local.json").read_bytes())
    assert raw_slots[retry_slot(reopened.store, pending)] == {"refresh_token": "fixture-refresh"}
    for operation in (reopened.access, reopened.require_ready):
        with pytest.raises(SignInError, match="Sign in with ChatGPT"):
            operation()
    with pytest.raises(SignInError, match="Finish disconnecting"):
        reopened.start_registration()
    with pytest.raises(SignInError, match="Finish disconnecting"):
        reopened.start_registration(identifier)

    # A retry of a named registration leaves another signed-in account active.
    other = install_account(reopened, client_id="oaiapp_another", subject="another")
    failure_active = False
    assert reopened.logout(registration_id=identifier) == "revoked"
    assert reopened.active_id() == other
    row = account_entry(reopened, identifier)
    assert retry_slot(reopened.store, row) is None and row["auth_state"]["revocation_error"] is None
    assert row["auth_state"]["revocation_status"] == "revoked"
    assert reopened.store.get_secret(ref) is None


def test_locked_keyring_fences_logout_without_destroying_sealed_grant(tmp_path, monkeypatch):
    keyring = MemoryKeyring()
    directory = tmp_path / "custody"
    first = make_kernel(store=CustodyStore(directory, keyring=keyring))
    identifier = install_account(first)
    sealed = directory / "auth.sealed"
    before = sealed.read_bytes()
    keyring.locked = True
    kernel = make_kernel(store=CustodyStore(directory, keyring=keyring))
    use_kernel(monkeypatch, kernel)
    with pytest.raises(CustodyLockedError):
        kernel.access()
    with pytest.raises(CustodyLockedError):
        kernel.require_ready()
    with pytest.raises(CustodyLockedError):
        kernel.logout()
    row = account_entry(kernel, identifier)
    assert row["auth_state"]["signing_out_generation"] == provider_state(kernel)["logout_generation"]
    account = kernel.summary()["account"]
    assert account["disconnect_pending"] and account["revocation_status"] == "pending"
    assert not account["signed_in"] and not account["inference_ready"]
    assert sealed.read_bytes() == before and not (directory / "auth.local.json").exists()
    with pytest.raises(SignInError, match="Sign in with ChatGPT"):
        kernel.access()
    keyring.locked = False
    reopened = make_kernel(store=CustodyStore(directory, keyring=keyring))
    assert reopened.logout(force_local=True) == "local_only_forced"
    assert account_entry(reopened, identifier)["slot_id"] is None


def test_disconnect_without_a_grant_is_already_complete(tmp_path):
    def no_provider_call(request):
        pytest.fail("A signed-out account cannot send a revocation request")

    kernel = make_kernel(transport=httpx2.MockTransport(no_provider_call))
    assert kernel.logout() == "revoked"
    identifier = install_account(kernel)
    assert kernel.logout(force_local=True) == "local_only_forced"
    assert kernel.logout(registration_id=identifier) == "local_only_forced"
    assert not kernel.summary()["accounts"][0]["disconnect_pending"]


@pytest.mark.parametrize("damage", ["duplicate_access", "duplicate_revocation", "both_slots", "pending_false",
                                    "invalid_retry_type", "missing_retry", "missing_file", "inactive_parts"])
def test_oauth_state_matrix_rejects_invalid_slots_and_pending_states(damage):
    kernel = make_kernel(transport=httpx2.MockTransport(lambda _: httpx2.Response(200, json={})))
    active = install_account(kernel, subject="active")
    pending = install_account(kernel, client_id="oaiapp_pending", subject="pending")
    assert kernel.logout(registration_id=pending) == "pending_remote_confirmation"
    registry_path = kernel.store.directory / "auth.json"
    secret_path = kernel.store.directory / "auth.local.json"
    data = json.loads(registry_path.read_bytes())
    first, second = (data["entries"][account_ref(kernel, ident)] for ident in (active, pending))
    item, = data["pending_revocations"]
    binding = data["revocable_tokens"][item["revocation_id"]]
    if damage == "duplicate_access":
        other = install_account(kernel, client_id="oaiapp_other", subject="other")
        data = kernel.store.registry()
        data["entries"][account_ref(kernel, other)]["slot_id"] = first["slot_id"]
    elif damage == "duplicate_revocation":
        binding["slot_id"] = first["slot_id"]
    elif damage == "both_slots":
        second["slot_id"] = binding["slot_id"]
    elif damage == "pending_false":
        second["auth_state"]["disconnect_pending"] = False
    elif damage == "invalid_retry_type":
        item["token_hint"] = "id_token"
    elif damage == "missing_retry":
        slots = json.loads(secret_path.read_bytes())
        slots[binding["slot_id"]] = {"access_token": "wrong-type"}
        secret_path.write_text(json.dumps(slots))
    elif damage == "missing_file":
        secret_path.unlink()
    elif damage == "inactive_parts":
        second["parts"] = ["access_token"]
    registry_path.write_text(json.dumps(data))
    with pytest.raises(CustodyError):
        kernel.store.status()
    if damage != "missing_retry":
        with pytest.raises(CustodyError):
            kernel.store.get_credential("absent")


def test_disconnect_can_retry_after_provider_confirmation_precedes_registry_commit(monkeypatch):
    revoked = []

    def provider(request):
        if str(request.url) == PROVIDER.discovery_url:
            return httpx2.Response(200, json={"revocation_endpoint": REVOKE})
        assert str(request.url) == REVOKE
        revoked.append(parse_qs(request.content.decode())["token"][0])
        return httpx2.Response(200)

    kernel = make_kernel(transport=httpx2.MockTransport(provider))
    identifier = install_account(kernel)
    commit = kernel._disconnect_state

    def crash_before_confirmation(change, row, status, **options):
        if status == "revoked":
            raise Crash()
        return commit(change, row, status, **options)

    monkeypatch.setattr(kernel, "_disconnect_state", crash_before_confirmation)
    with pytest.raises(Crash):
        kernel.logout()
    cold = make_kernel(transport=kernel.transport)
    row = account_entry(cold, identifier)
    assert row["auth_state"]["disconnect_pending"] is True
    assert retry_slot(cold.store, row) is not None and row["slot_id"] is None
    assert cold.logout() == "revoked"
    assert revoked == ["fixture-refresh", "fixture-refresh"]
    assert json.loads((cold.store.directory / "auth.local.json").read_bytes()) == {}


def test_disconnect_crash_before_pending_commit_can_be_cleared_locally(monkeypatch):
    def unexpected_request(_request):
        pytest.fail("Force-local disconnect must not contact the provider")

    kernel = make_kernel(transport=httpx2.MockTransport(unexpected_request))
    identifier = install_account(kernel)
    move_to_pending = kernel._disconnect_state
    replace_file = os.replace

    def crash_at_registry(source, destination, **options):
        if destination == "auth.json":
            raise Crash()
        return replace_file(source, destination, **options)

    def interrupt(change, row, status, **options):
        assert status == "pending"
        with monkeypatch.context() as fault:
            fault.setattr(os, "replace", crash_at_registry)
            return move_to_pending(change, row, status, **options)

    monkeypatch.setattr(kernel, "_disconnect_state", interrupt)
    with pytest.raises(Crash):
        kernel.logout()
    cold = make_kernel(transport=kernel.transport)
    row = account_entry(cold, identifier)
    assert row["slot_id"] is not None and retry_slot(cold.store, row) is None
    assert row["auth_state"]["signing_out_generation"] is not None
    account = cold.summary()["account"]
    assert account["disconnect_pending"] and account["revocation_status"] == "pending"
    with pytest.raises(SignInError, match="Sign in with ChatGPT"):
        cold.access()
    secret = cold.store.directory / "auth.local.json"
    assert len(json.loads(secret.read_bytes())) == 2
    assert cold.logout(force_local=True) == "local_only_forced"
    assert json.loads(secret.read_bytes()) == {}


def test_shared_peers_refresh_once_and_observe_prelock_fence_and_pending(tmp_path, monkeypatch):
    shared = tmp_path / "shared" / "custody"
    monkeypatch.setenv(paths.CUSTODY_DIR_ENV, str(shared))
    started = threading.Event()
    release = threading.Event()
    admitted = threading.Barrier(3)
    mode = "peers"
    refreshes, revoked = [], []

    def provider(request):
        url = str(request.url)
        if url == PROVIDER.discovery_url:
            return httpx2.Response(200, json={"revocation_endpoint": REVOKE})
        fields = parse_qs(request.content.decode())
        if url == REVOKE:
            revoked.extend(fields["token"])
            return httpx2.Response(200 if mode == "confirm" else 503)
        assert url == PROVIDER.default_endpoints["token_endpoint"]
        refreshes.extend(fields["refresh_token"])
        started.set()
        assert release.wait(5)
        return httpx2.Response(200, json={
            "access_token": f"bearer-{mode}", "refresh_token": f"refresh-{mode}", "expires_in": 3600,
        })

    monkeypatch.setenv(paths.APP_NAME_ENV, "ZERO")
    zero = make_kernel(transport=httpx2.MockTransport(provider))
    identifier = install_account(zero)
    expire_bearer_for(zero, identifier)
    monkeypatch.setenv(paths.APP_NAME_ENV, "O.N.E.")
    one = make_kernel(transport=zero.transport)
    assert one.store is not zero.store and one.store.directory == zero.store.directory == shared

    def access(peer):
        admitted.wait(timeout=3)
        return peer.access()

    with ThreadPoolExecutor(max_workers=3) as workers:
        callers = [workers.submit(access, peer) for peer in (one, zero)]
        try:
            admitted.wait(timeout=3)
            assert started.wait(3)
        finally:
            release.set()
        assert [call.result(timeout=3) for call in callers] == [(identifier, "bearer-peers")] * 2
        assert refreshes == ["fixture-refresh"]

        expire_bearer_for(zero, identifier)
        mode = "racing"
        started.clear()
        release.clear()
        refreshing = workers.submit(zero.access)
        try:
            assert started.wait(3)
            fenced = threading.Event()
            fence = one._fence_disconnect

            def notify_fence(*args):
                result = fence(*args)
                fenced.set()
                return result

            monkeypatch.setattr(one, "_fence_disconnect", notify_fence)
            disconnect = workers.submit(one.logout)
            assert fenced.wait(3)
            assert account_entry(zero, identifier)["auth_state"]["signing_out_generation"] is not None
            with pytest.raises(SignInError, match="Sign in with ChatGPT"):
                workers.submit(zero.access).result(timeout=1)
        finally:
            release.set()
        with pytest.raises(SignInError, match="account changed"):
            refreshing.result(timeout=3)
        assert disconnect.result(timeout=3) == "pending_remote_confirmation"
    assert refreshes == ["fixture-refresh", "refresh-peers"]
    assert revoked == ["refresh-racing"]
    assert zero.summary()["accounts"][0]["disconnect_pending"]
    assert one.summary() == zero.summary()
    mode = "confirm"
    assert zero.logout(registration_id=identifier) == "revoked"
    assert revoked == ["refresh-racing"] * 2
    assert one.summary()["accounts"][0]["revocation_status"] == "revoked"


@pytest.mark.parametrize("force_local", [False, True])
def test_pending_registration_collision_does_not_replace_retry_token(tmp_path, listener, force_local):
    directory = tmp_path / "destination"
    attempt = None

    def provider(request):
        if str(request.url) == PROVIDER.discovery_url:
            return httpx2.Response(200, json={})
        if str(request.url) == PROVIDER.default_endpoints["jwks_uri"]:
            return httpx2.Response(200, json=provider_keys(key, "current"))
        assert str(request.url) == PROVIDER.default_endpoints["token_endpoint"]
        return httpx2.Response(200, json={"id_token": identity(key, nonce=attempt.nonce),
                                         "access_token": "replacement", "expires_in": 3600})

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    destination = make_kernel(store=CustodyStore(directory), transport=httpx2.MockTransport(provider))
    identifier = install_account(destination, bearer="destination-bearer")
    row = account_entry(destination, identifier)
    assert destination.store.get_secret(row["ref_id"])["access_token"] == "destination-bearer"
    assert destination.logout() == "pending_remote_confirmation"
    pending = account_entry(destination, identifier)
    generation = provider_state(destination)["logout_generation"]
    assert generation > 0
    assert account_entry(destination, identifier) == pending
    assert "fixture-refresh" not in repr(destination.store.registry())
    assert provider_state(destination)["logout_generation"] == generation
    assert destination.active_id() is None
    assert destination.store.delete(labels()["ref_id"]) is False
    with pytest.raises(CustodyError, match="sign-out flow"):
        destination.store.delete(pending["ref_id"])

    logins = LoginManager(destination)
    try:
        attempt = logins.find(logins.start(new_account=True)["login_id"])
        rejected = attempt.complete_callback_url(callback_url(attempt, client_id=CLIENT_ID, code="synthetic"),
                                                 message_id="pending-collision")
        assert rejected["status"] == "failed" and "Finish disconnecting" in rejected["login_error"]
    finally:
        logins.cancel_all()
    assert account_entry(destination, identifier) == pending
    registry = destination.store.registry()
    queued = registry["pending_revocations"]
    assert len(queued) == 2
    assert {item["registration_id"] for item in queued} == {identifier}
    assert "replacement" not in json.dumps(registry)
    seen = []

    def online(request):
        if str(request.url) == PROVIDER.discovery_url:
            return httpx2.Response(200, json={"revocation_endpoint": REVOKE})
        token, = parse_qs(request.content.decode())["token"]
        seen.append(token)
        return httpx2.Response(200)

    cold = make_kernel(store=CustodyStore(directory), transport=httpx2.MockTransport(online))
    if force_local:
        assert cold.logout(force_local=True) == "local_only_forced"
        assert seen == []
    else:
        assert cold.logout(registration_id=identifier) == "revoked"
        assert sorted(seen) == ["fixture-refresh", "replacement"]
    assert retry_slot(destination.store, account_entry(destination, identifier)) is None
    assert json.loads((directory / "auth.local.json").read_bytes()) == {}


@pytest.mark.parametrize(("rejection", "error"), [("callback", "invalid_client"), ("token", "unauthorized_client")])
def test_saved_client_reattaches_and_client_rejection_requires_new_account(
    tmp_path, listener, signing_key, rejection, error,
):
    active = {}
    reject = True
    exchanges = []

    def provider(request):
        url = str(request.url)
        if url == PROVIDER.discovery_url:
            return httpx2.Response(200, json={})
        if url == PROVIDER.default_endpoints["jwks_uri"]:
            return httpx2.Response(200, json=provider_keys(signing_key, "current"))
        assert url == PROVIDER.default_endpoints["token_endpoint"]
        received = parse_qs(request.content.decode())["client_id"][0]
        exchanges.append(received)
        if reject and rejection == "token" and received == CLIENT_ID:
            return httpx2.Response(400, json={"error": error, "error_description": "sensitive provider detail"})
        return httpx2.Response(200, json={
            "id_token": identity(signing_key, client_id=received, nonce=active["attempt"].nonce),
            "access_token": "host-bearer", "scope": GRANT_SCOPES, "expires_in": 3600,
        })

    destination = make_kernel(store=CustodyStore(tmp_path / "destination"),
                              transport=httpx2.MockTransport(provider))
    identifier = install_account(destination)
    destination.logout(force_local=True)
    host = provider_state(destination)["ext_agent_host_id"]
    logins = LoginManager(destination)

    def start(**options):
        reply = logins.start(**options)
        active["attempt"] = logins.find(reply["login_id"])
        return active["attempt"], parse_qs(urlsplit(reply["auth_url"]).query)

    try:
        attempt, query = start()
        assert query["client_id"] == [CLIENT_ID] and query["ext_agent_host_id"] == [host]
        assert "agent_name_hint" not in query
        fields = {"error": error} if rejection == "callback" else {"code": "synthetic"}
        reply = attempt.complete_callback_url(callback_url(attempt, **fields), message_id="reject")
        assert reply["status"] == "failed" and "--new-account" in reply["login_error"]
        assert "sensitive provider detail" not in repr(reply) and "synthetic" not in repr(reply)
        assert len(destination.store.entries()) == 1 and destination.store.get_secret(account_ref(destination, identifier)) is None
        assert exchanges == ([] if rejection == "callback" else [CLIENT_ID])

        attempt, query = start(new_account=True)
        assert query["client_id"] == ["dynamic_agent_client"] and "agent_name_hint" in query
        fresh = callback_url(attempt, client_id="oaiapp_fresh", code="new")
        assert attempt.complete_callback_url(fresh, message_id="new-account")["status"] == "completed"
        assert len(destination.store.entries()) == 2
        assert destination.store.get_secret(account_ref(destination, identifier)) is None

        reject = False
        attempt, query = start(registration_id=identifier)
        assert query["client_id"] == [CLIENT_ID]
        assert attempt.complete_callback_url(callback_url(attempt, code="reattach"), message_id="attached")["status"] == "completed"
        assert destination.access() == (identifier, "host-bearer")
        assert len(destination.store.entries()) == 2
    finally:
        logins.cancel_all()


@pytest.mark.parametrize(("home_name", "app", "device", "hint"), [
    ("ordinary", None, "workstation-a", "ZERO (workstation-a)"),
    (".zero-dev", None, "workstation-a", "ZERO-dev (workstation-a)"),
    ("ordinary", "O.N.E.", "home-server", "O.N.E. (home-server)"),
])
def test_initial_dynamic_registration_persists_app_and_device_hint(
    tmp_path, monkeypatch, listener, signing_key, home_name, app, device, hint,
):
    monkeypatch.setenv(paths.HOME_ENV, str(tmp_path / home_name))
    monkeypatch.setenv(paths.DEVICE_NAME_ENV, device)
    if app is not None:
        monkeypatch.setenv(paths.APP_NAME_ENV, app)
    active = {}

    def provider(request):
        url = str(request.url)
        if url == PROVIDER.discovery_url:
            return httpx2.Response(200, json={})
        if url == PROVIDER.default_endpoints["jwks_uri"]:
            return httpx2.Response(200, json=provider_keys(signing_key, "current"))
        assert url == PROVIDER.default_endpoints["token_endpoint"]
        assert "agent_name_hint" not in parse_qs(request.content.decode())
        return httpx2.Response(200, json={"id_token": identity(signing_key, nonce=active["attempt"].nonce),
                                         "access_token": "fixture-bearer", "expires_in": 3600})

    kernel = make_kernel(transport=httpx2.MockTransport(provider))
    logins = LoginManager(kernel)
    try:
        start = logins.start()
        assert parse_qs(urlsplit(start["auth_url"]).query)["agent_name_hint"] == [hint]
        attempt = active["attempt"] = logins.find(start["login_id"])
        assert attempt.complete_callback_url(callback_url(attempt, client_id=CLIENT_ID, code="first"),
                                             message_id="first")["status"] == "completed"
        assert kernel.summary()["account"]["agent_name_hint"] == hint
        start = logins.start(device_name="changed-device")
        assert "agent_name_hint" not in parse_qs(urlsplit(start["auth_url"]).query)
        assert kernel.store.registry()["entries"][account_ref(kernel, kernel.active_id())][
            "portable_identity"]["agent_name_hint"] == hint
    finally:
        logins.cancel_all()


@pytest.mark.parametrize("owner", ["remote", "loopback"])
def test_callback_handoff_has_one_owner_and_replays_message_id(owner, listener, signing_key):
    started, release = threading.Event(), threading.Event()
    exchanges = []

    def provider(request):
        url = str(request.url)
        if url == PROVIDER.discovery_url:
            return httpx2.Response(200, json={})
        if url == PROVIDER.default_endpoints["jwks_uri"]:
            return httpx2.Response(200, json=provider_keys(signing_key, "current"))
        assert url == PROVIDER.default_endpoints["token_endpoint"]
        exchanges.extend(parse_qs(request.content.decode())["code"])
        assert attempt.listener.closed.is_set()
        started.set()
        assert release.wait(3)
        return httpx2.Response(200, json={"id_token": identity(signing_key, nonce=attempt.nonce),
                                         "access_token": "never-echo-bearer", "expires_in": 3600})

    kernel = make_kernel(transport=httpx2.MockTransport(provider))
    logins = LoginManager(kernel)
    attempt = logins.find(logins.start()["login_id"])
    code = "never-echo-code"
    url = callback_url(attempt, client_id=CLIENT_ID, code=code)
    query = urlsplit(url).query
    origin = f"{oauth.CALLBACK_PATH}?{query}"
    for invalid in (url.replace("http:", "https:"), url.replace("127.0.0.1", "localhost"),
                    url.replace("127.0.0.1", "user:pass@127.0.0.1"), url + "#fragment",
                    url.replace(oauth.CALLBACK_PATH, "/other"), " " + url,
                    url + "&state=duplicate", url.replace(attempt.state, "wrong")):
        with pytest.raises(SignInError, match="^Invalid sign-in callback[.]$"):
            attempt.complete_callback_url(invalid, message_id="invalid")
    assert not attempt.received_callback and not exchanges

    try:
        with ThreadPoolExecutor(max_workers=2) as workers:
            try:
                if owner == "remote":
                    first = workers.submit(logins.complete_callback_url, attempt.login_id, url, message_id="remote")
                    assert started.wait(2)
                    assert attempt.callback(origin, attempt.authority)[0] == 409
                    duplicate = workers.submit(attempt.complete_callback_url, url, message_id="remote")
                else:
                    assert attempt.callback(origin, attempt.authority)[0] == 200
                    assert started.wait(2)
                    with pytest.raises(SignInError, match="already been handled"):
                        attempt.complete_callback_url(url, message_id="remote")
            finally:
                release.set()
            if owner == "remote":
                reply = first.result(timeout=3)
                assert reply == duplicate.result(timeout=3)
                assert reply == attempt.complete_callback_url("expired URL", message_id="remote")
            else:
                with pytest.raises(SignInError, match="already been handled"):
                    attempt.complete_callback_url(url, message_id="remote")
                reply = status_until_done(attempt)
            assert reply["status"] == "completed"
            assert code not in repr(reply) and url not in repr(reply) and "never-echo-bearer" not in repr(reply)
        assert exchanges == [code]
        assert code not in (kernel.store.directory / "auth.json").read_text()
    finally:
        logins.cancel_all()


def test_remote_callback_claim_survives_listener_error(monkeypatch):
    listening, listener_failed, exchanged = (threading.Event() for _ in range(3))

    class InterruptedListener(Listener):
        def handle_request(self):
            listening.set()
            assert self.closed.wait(3)
            raise OSError("listener closed while waiting")

    monkeypatch.setattr(oauth, "CallbackServer", InterruptedListener)
    kernel = make_kernel()
    logins = LoginManager(kernel)

    def exchange(attempt, client_id, code):
        assert client_id == CLIENT_ID and code == "fixture-code"
        assert listener_failed.wait(3)
        with attempt.lock:
            assert attempt.pending()
            attempt.finish("completed")
        exchanged.set()

    original_wait = oauth.PKCELoginAttempt.wait

    def wait(attempt):
        try:
            original_wait(attempt)
        finally:
            listener_failed.set()

    monkeypatch.setattr(oauth.PKCELoginAttempt, "wait", wait)
    monkeypatch.setattr(kernel, "exchange", exchange)
    try:
        attempt = logins.find(logins.start()["login_id"])
        assert listening.wait(3)
        url = callback_url(attempt, client_id=CLIENT_ID, code="fixture-code")
        assert attempt.complete_callback_url(url, message_id="remote")["status"] == "completed"
        assert exchanged.is_set()
    finally:
        logins.cancel_all()


@pytest.fixture
def device_provider():
    issuer = "https://devices.example.test"
    return AuthProvider(
        "example_device", "Example account", "device_code", issuer, "https://models.example.test/v1",
        issuer + "/.well-known/openid-configuration", ("openid", "invoke"),
        inference_scopes=frozenset({"invoke"}), client_id="public-device-client",
    )


@pytest.mark.parametrize("identity_mode", ["oidc_jwks", "userinfo"])
def test_device_code_uses_configured_adapter_and_rfc8628_polling(
    monkeypatch, device_provider, identity_mode, signing_key,
):
    provider = replace(device_provider, identity_mode=identity_mode)
    adapter = ModelAuthAdapter(provider, "example_device_models")
    monkeypatch.setitem(auth_providers.PROVIDERS, adapter.auth_id, adapter)
    connect.save_server(adapter.server_name, {
        "url": provider.resource, "auth": adapter.auth_id, "reply_api": "responses",
        "billing": "subscription",
    })
    token_calls, identity_calls = [], []
    actions = iter(["authorization_pending", "slow_down", "slow_down", "unavailable", "ok"])
    endpoints = {name: provider.issuer + "/" + name for name in
                 ("device_authorization_endpoint", "token_endpoint", "userinfo_endpoint", "jwks_uri")}

    def service(request):
        url = str(request.url)
        if url == provider.discovery_url:
            return httpx2.Response(200, json={"issuer": provider.issuer, **endpoints})
        if url == endpoints["device_authorization_endpoint"]:
            assert parse_qs(request.content.decode())["client_id"] == [provider.client_id]
            return httpx2.Response(200, json={
                "device_code": "device-secret", "user_code": "PUBLIC-20",
                "verification_uri": provider.issuer + "/verify",
                "verification_uri_complete": provider.issuer + "/verify?code=PUBLIC-20",
                "expires_in": 300,
            })
        if url == endpoints["token_endpoint"]:
            fields = parse_qs(request.content.decode())
            assert fields["device_code"] == ["device-secret"] and fields["grant_type"] == [oauth.DEVICE_GRANT]
            assert fields["client_id"] == [provider.client_id]
            action = next(actions)
            token_calls.append(action)
            if action == "unavailable":
                return httpx2.Response(503)
            if action != "ok":
                return httpx2.Response(400, json={"error": action})
            tokens = {"access_token": "device-bearer", "scope": "openid invoke", "expires_in": 3600}
            if identity_mode == "oidc_jwks":
                tokens["id_token"] = identity(signing_key, iss=provider.issuer, client_id=provider.client_id)
            return httpx2.Response(200, json=tokens)
        if url == endpoints["userinfo_endpoint"]:
            identity_calls.append("userinfo")
            assert request.headers["Authorization"] == "Bearer device-bearer"
            return httpx2.Response(200, json={"sub": "subject", "email": "device@example.test"})
        if url == endpoints["jwks_uri"]:
            identity_calls.append("oidc_jwks")
            return httpx2.Response(200, json=provider_keys(signing_key, "current"))
        if url == provider.resource + "/models":
            assert request.headers["Authorization"] == "Bearer device-bearer"
            return httpx2.Response(200, json={"data": [{"id": "device-model"}]})
        pytest.fail(f"Unexpected provider URL: {url}")

    kernel = make_kernel(adapter=adapter, transport=httpx2.MockTransport(service))
    use_kernel(monkeypatch, kernel, adapter)
    server = servers.find(adapter.server_name)
    assert server.auth_adapter is adapter and server.uses_oauth and server.billing == "subscription"
    rpc = ModelService()
    from server.server import Server
    from server.services import Refused

    with pytest.raises(Refused, match="protocols 15 to 15"):
        Server.protocol_of({"message": "model/server/login_start", "name": server.name, "protocol": 11})
    listing = service_reply("model/server/list", rpc.servers_message({}))
    row = next(row for row in listing["servers"] if row["name"] == server.name)
    assert row["auth"] == adapter.auth_id and row["auth_flow"] == "device_code"

    waits = []

    def wait(attempt):
        def no_delay(seconds):
            waits.append(seconds)
            return False

        attempt.cancelled.wait = no_delay
        poll(attempt)
        finished.set()

    finished = threading.Event()
    poll = DeviceCodeLoginAttempt.wait
    monkeypatch.setattr(DeviceCodeLoginAttempt, "wait", wait)
    start = service_reply("model/server/login_start", rpc.login_start({"name": server.name}))
    assert start["flow"] == "device_code" and start["interval_seconds"] == 5
    assert start["user_code"] == "PUBLIC-20" and "device-secret" not in repr(start)
    assert finished.wait(3)
    assert waits == [5, 5, 10, 15, 30]
    assert token_calls[-1] == "ok" and len(token_calls) == 5
    assert identity_calls == [identity_mode]
    row = account_entry(kernel, kernel.active_id())
    assert row["portable_identity"]["subject"] == "subject"
    assert row["portable_identity"]["client_id"] == provider.client_id
    assert servers.subscription_directory(server)[0]["id"] == "device-model"


@pytest.mark.parametrize("failure", ["expired_token", "access_denied", "cancel"])
def test_device_code_terminal_responses_and_cancel_wakeup(device_provider, failure, monkeypatch):
    provider = replace(device_provider, identity_mode="userinfo")
    requests = []

    def service(request):
        path = request.url.path
        requests.append(path)
        if str(request.url) == provider.discovery_url:
            return httpx2.Response(200, json={
                "device_authorization_endpoint": provider.issuer + "/device",
                "token_endpoint": provider.issuer + "/token",
            })
        if path == "/device":
            return httpx2.Response(200, json={
                "device_code": "device-secret", "user_code": "USER", "verification_uri": provider.issuer + "/verify",
                "expires_in": 60, "interval": 5,
            })
        assert path == "/token" and failure != "cancel"
        return httpx2.Response(400, json={"error": failure, "error_description": "device-secret"})

    adapter = ModelAuthAdapter(provider, "device_models")
    kernel = make_kernel(adapter=adapter, transport=httpx2.MockTransport(service))
    host, generation, bound = kernel.start_registration()
    attempt = DeviceCodeLoginAttempt(kernel, host, generation, bound)
    if failure == "cancel":
        waiting = threading.Event()
        original = attempt.cancelled.wait

        def wait(seconds):
            waiting.set()
            return original(seconds)

        monkeypatch.setattr(attempt.cancelled, "wait", wait)
        with ThreadPoolExecutor(max_workers=1) as worker:
            done = worker.submit(attempt.wait)
            assert waiting.wait(2)
            attempt.cancel()
            done.result(timeout=1)
        assert "/token" not in requests
    else:
        monkeypatch.setattr(attempt.cancelled, "wait", lambda *_: False)
        attempt.wait()
    reply = attempt.status_reply()
    assert reply["status"] == {"expired_token": "expired", "access_denied": "failed", "cancel": "cancelled"}[failure]
    assert "device-secret" not in repr(reply) and not kernel.store.entries()


@pytest.mark.parametrize(("returned_scope", "expected_scopes", "ready"), [
    ("omit", ["openid", "invoke"], True),
    (None, ["openid", "invoke"], True),
    ("openid", ["openid"], False),
    ("", [], False),
])
def test_device_code_omitted_scope_grants_requested_scopes_and_reduced_scope_stays_unready(
    device_provider, returned_scope, expected_scopes, ready, monkeypatch,
):
    provider = replace(device_provider, identity_mode="userinfo")

    def service(request):
        path = request.url.path
        if str(request.url) == provider.discovery_url:
            return httpx2.Response(200, json={
                "device_authorization_endpoint": provider.issuer + "/device",
                "token_endpoint": provider.issuer + "/token",
                "userinfo_endpoint": provider.issuer + "/user",
            })
        if path == "/device":
            return httpx2.Response(200, json={
                "device_code": "device-secret", "user_code": "USER", "verification_uri": provider.issuer + "/verify",
                "expires_in": 60, "interval": 1,
            })
        if path == "/token":
            token_reply = {"access_token": "device-bearer", "expires_in": 3600}
            if returned_scope != "omit":
                token_reply["scope"] = returned_scope
            return httpx2.Response(200, json=token_reply)
        assert path == "/user"
        return httpx2.Response(200, json={"sub": "subject", "email": "device@example.test"})

    adapter = ModelAuthAdapter(provider, "device_scope_models")
    kernel = make_kernel(adapter=adapter, transport=httpx2.MockTransport(service))
    host, generation, bound = kernel.start_registration()
    attempt = DeviceCodeLoginAttempt(kernel, host, generation, bound)
    monkeypatch.setattr(attempt.cancelled, "wait", lambda *_: False)
    attempt.wait()
    assert attempt.status_reply()["status"] == "completed"
    identifier = kernel.active_id()
    assert account_entry(kernel, identifier)["auth_state"]["scopes"] == expected_scopes
    account = kernel.summary()["account"]
    assert account["scopes_ok"] is ready and account["inference_ready"] is ready
    if ready:
        assert kernel.require_ready() == identifier
    else:
        with pytest.raises(SignInError, match="approve access"):
            kernel.require_ready()


@pytest.mark.parametrize("tamper", ["forged_id", "mutated_subject"])
def test_store_rejects_mismatched_registration_id_before_writing(tmp_path, tamper):
    import custody

    assert custody.registration_id is custody.store.registration_id is oauth.registration_id
    source = make_kernel(store=CustodyStore(tmp_path / "source"))
    identifier = install_account(source)
    ref = account_ref(source, identifier)
    bundle = source.store.registry()
    if tamper == "forged_id":
        forged = "f" * 64
        forged_ref = account_ref(source, forged)
        row = bundle["entries"].pop(ref)
        row["ref_id"] = forged_ref
        row["portable_identity"]["registration_id"] = forged
        bundle["entries"][forged_ref] = row
        bundle["providers"][PROVIDER.provider_id]["active_ref_id"] = forged_ref
    else:
        bundle["entries"][ref]["portable_identity"]["subject"] = "tampered-subject"
    with source.store.changing() as change, pytest.raises(CustodyError, match="registration identity"):
        change.commit(bundle)
    assert account_entry(source, identifier)["ref_id"] == ref


def test_untargeted_logout_fences_immediately_while_device_login_waits_on_provider(
    monkeypatch, device_provider,
):
    provider = replace(device_provider, identity_mode="userinfo")
    adapter = ModelAuthAdapter(provider, "device_race_a_models")
    monkeypatch.setitem(auth_providers.PROVIDERS, adapter.auth_id, adapter)
    connect.save_server(adapter.server_name, {
        "url": provider.resource, "auth": adapter.auth_id, "reply_api": "responses",
        "billing": "subscription",
    })
    device_started = threading.Event()
    device_release = threading.Event()
    revoked = []

    def service(request):
        url = str(request.url)
        if url == provider.discovery_url:
            return httpx2.Response(200, json={
                "issuer": provider.issuer,
                "device_authorization_endpoint": provider.issuer + "/device",
                "token_endpoint": provider.issuer + "/token",
                "userinfo_endpoint": provider.issuer + "/user",
                "revocation_endpoint": provider.issuer + "/revoke",
            })
        if request.url.path == "/device":
            device_started.set()
            assert device_release.wait(5)
            return httpx2.Response(200, json={
                "device_code": "device-secret", "user_code": "WAIT-1",
                "verification_uri": provider.issuer + "/verify",
                "expires_in": 60, "interval": 1,
            })
        if request.url.path == "/revoke":
            revoked.extend(parse_qs(request.content.decode())["token"])
            return httpx2.Response(200)
        pytest.fail(f"Unexpected URL: {url}")

    kernel = make_kernel(adapter=adapter, transport=httpx2.MockTransport(service))
    peer = make_kernel(adapter=adapter, store=CustodyStore(kernel.store.directory), transport=kernel.transport)
    use_kernel(monkeypatch, kernel, adapter)
    identifier = install_account(kernel, client_id=provider.client_id, scopes="openid invoke",
                                 refresh="device-old-refresh")
    rpc = ModelService()
    manager = rpc.login_manager(adapter)
    cancel_all = manager.cancel_all
    fenced_before_cancel = []

    def observe_cancel(fence):
        assert fence.owner == identifier
        row = account_entry(peer, identifier)
        fenced_before_cancel.append(row["auth_state"]["signing_out_generation"])
        with pytest.raises(SignInError, match="Sign in with"):
            peer.require_ready()
        return cancel_all(fence)

    monkeypatch.setattr(manager, "cancel_all", observe_cancel)
    with ThreadPoolExecutor(max_workers=2) as workers:
        starting = workers.submit(rpc.login_start, {"name": adapter.server_name, "new_account": True})
        try:
            assert device_started.wait(3)
            logout_reply = service_reply("model/server/logout", rpc.logout({"name": adapter.server_name}))
            assert logout_reply["ok"] is True and logout_reply["revocation"] == "revoked"
            assert fenced_before_cancel == [provider_state(peer)["logout_generation"]]
            assert revoked == ["device-old-refresh"]
            with pytest.raises(SignInError, match="Sign in with"):
                peer.require_ready()
        finally:
            device_release.set()
        start_reply = starting.result(timeout=3)
    assert start_reply == {"ok": False, "error": "Sign-in was cancelled."}
    assert manager.pending_login() is None


@pytest.mark.parametrize("revoke_status", [200, 503])
def test_bound_reauth_exchange_racing_with_logout_routes_new_token_to_revocation(
    monkeypatch, listener, signing_key, revoke_status,
):
    exchange_started = threading.Event()
    exchange_release = threading.Event()
    revoked = []
    active = {}

    def provider(request):
        url = str(request.url)
        if url == PROVIDER.discovery_url:
            return httpx2.Response(200, json={"issuer": PROVIDER.issuer, "revocation_endpoint": REVOKE})
        if url == PROVIDER.default_endpoints["jwks_uri"]:
            return httpx2.Response(200, json=provider_keys(signing_key, "current"))
        if url == REVOKE:
            revoked.extend(parse_qs(request.content.decode())["token"])
            return httpx2.Response(revoke_status)
        assert url == PROVIDER.default_endpoints["token_endpoint"]
        exchange_started.set()
        assert exchange_release.wait(5)
        return httpx2.Response(200, json={
            "id_token": identity(signing_key, client_id=CLIENT_ID, nonce=active["attempt"].nonce),
            "access_token": "fresh-bearer", "refresh_token": "fresh-refresh",
            "scope": GRANT_SCOPES, "expires_in": 3600,
        })

    kernel = make_kernel(transport=httpx2.MockTransport(provider))
    peer = make_kernel(store=CustodyStore(kernel.store.directory), transport=kernel.transport)
    use_kernel(monkeypatch, kernel)
    identifier = install_account(kernel, bearer="old-bearer", refresh="old-refresh")
    rpc = ModelService()
    start = service_reply("model/server/login_start", rpc.login_start({
        "name": OPENAI_SIWC.server_name, "registration_id": identifier,
    }))
    manager = rpc.login_manager(OPENAI_SIWC)
    attempt = active["attempt"] = manager.find(start["login_id"])
    fenced = threading.Event()
    fence = kernel._fence_disconnect

    def notify_fence(*args):
        result = fence(*args)
        fenced.set()
        return result

    monkeypatch.setattr(kernel, "_fence_disconnect", notify_fence)
    with ThreadPoolExecutor(max_workers=2) as workers:
        completing = workers.submit(rpc.login_complete, {
            "id": "bound-race-complete", "name": OPENAI_SIWC.server_name,
            "login_id": attempt.login_id,
            "callback_url": callback_url(attempt, code="bound-race-code"),
        })
        try:
            assert exchange_started.wait(3)
            disconnecting = workers.submit(rpc.logout, {"name": OPENAI_SIWC.server_name})
            assert fenced.wait(3)
            with pytest.raises(SignInError, match="Sign in with ChatGPT"):
                peer.require_ready()
        finally:
            exchange_release.set()
        complete_reply = completing.result(timeout=3)
        logout_reply = service_reply("model/server/logout", disconnecting.result(timeout=3))

    assert complete_reply["ok"] is True and complete_reply["status"] == "cancelled"
    assert revoked == ["fresh-refresh"]
    row = account_entry(peer, identifier)
    assert row["slot_id"] is None and row["parts"] == []
    with pytest.raises(SignInError, match="Sign in with ChatGPT"):
        peer.require_ready()
    if revoke_status == 200:
        assert logout_reply["revocation"] == "revoked"
        assert retry_slot(peer.store, row) is None and row["auth_state"]["revocation_status"] == "revoked"
        assert json.loads((kernel.store.directory / "auth.local.json").read_bytes()) == {}
    else:
        assert logout_reply["revocation"] == "pending_remote_confirmation"
        assert row["auth_state"]["disconnect_pending"] is True
        assert row["auth_state"]["revocation_status"] == "pending"
        raw_slots = json.loads((kernel.store.directory / "auth.local.json").read_bytes())
        assert raw_slots == {retry_slot(peer.store, row): {"refresh_token": "fresh-refresh"}}


def test_post_completed_disconnect_bound_callback_and_device_poll_skip_token_exchange(
    monkeypatch, listener, signing_key, device_provider,
):
    pkce_token_calls = []
    pkce_revoked = []

    def pkce_service(request):
        url = str(request.url)
        if url == PROVIDER.discovery_url:
            return httpx2.Response(200, json={"issuer": PROVIDER.issuer, "revocation_endpoint": REVOKE})
        if url == REVOKE:
            pkce_revoked.extend(parse_qs(request.content.decode())["token"])
            return httpx2.Response(200)
        if url == PROVIDER.default_endpoints["token_endpoint"]:
            pkce_token_calls.append(request.content.decode())
            pytest.fail("Stale bound PKCE callback must not call token_endpoint after completed disconnect.")
        pytest.fail(f"Unexpected PKCE URL: {url}")

    kernel = make_kernel(transport=httpx2.MockTransport(pkce_service))
    peer = make_kernel(store=CustodyStore(kernel.store.directory), transport=kernel.transport)
    identifier = install_account(kernel, bearer="pkce-old-bearer", refresh="pkce-old-refresh")
    logins = LoginManager(kernel)
    try:
        start = logins.start(registration_id=identifier)
        attempt = logins.find(start["login_id"])
        assert peer.logout(registration_id=identifier) == "revoked"
        assert pkce_revoked == ["pkce-old-refresh"]
        row = account_entry(peer, identifier)
        assert row["auth_state"]["revocation_status"] == "revoked"
        assert not row["auth_state"]["disconnect_pending"]
        reply = attempt.complete_callback_url(callback_url(attempt, code="stale-bound-code"),
                                              message_id="stale-bound-pkce")
        assert reply["status"] == "cancelled"
        assert pkce_token_calls == []
    finally:
        logins.cancel_all()

    device_token_calls = []
    device_revoked = []
    provider = replace(device_provider, identity_mode="userinfo")

    def device_service(request):
        url = str(request.url)
        if url == provider.discovery_url:
            return httpx2.Response(200, json={
                "issuer": provider.issuer,
                "device_authorization_endpoint": provider.issuer + "/device",
                "token_endpoint": provider.issuer + "/token",
                "userinfo_endpoint": provider.issuer + "/user",
                "revocation_endpoint": provider.issuer + "/revoke",
            })
        if request.url.path == "/device":
            return httpx2.Response(200, json={
                "device_code": "device-stale-secret", "user_code": "STALE-1",
                "verification_uri": provider.issuer + "/verify",
                "expires_in": 60, "interval": 1,
            })
        if request.url.path == "/revoke":
            device_revoked.extend(parse_qs(request.content.decode())["token"])
            return httpx2.Response(200)
        if request.url.path == "/token":
            device_token_calls.append(request.content.decode())
            pytest.fail("Stale bound device poll must not call token_endpoint after completed disconnect.")
        pytest.fail(f"Unexpected device URL: {url}")

    adapter = ModelAuthAdapter(provider, "device_stale_models")
    device_kernel = make_kernel(adapter=adapter, transport=httpx2.MockTransport(device_service))
    device_peer = make_kernel(adapter=adapter, store=CustodyStore(device_kernel.store.directory),
                              transport=device_kernel.transport)
    device_id = install_account(device_kernel, client_id=provider.client_id,
                                scopes="openid invoke", refresh="device-old-refresh")
    host, generation, bound = device_kernel.start_registration(registration_id=device_id)
    device_attempt = DeviceCodeLoginAttempt(device_kernel, host, generation, bound)
    assert device_peer.logout(registration_id=device_id) == "revoked"
    assert device_revoked == ["device-old-refresh"]
    monkeypatch.setattr(device_attempt.cancelled, "wait", lambda *_: False)
    device_attempt.wait()
    assert device_attempt.status_reply()["status"] == "cancelled"
    assert device_token_calls == []
    device_row = account_entry(device_peer, device_id)
    assert device_row["slot_id"] is None and retry_slot(device_peer.store, device_row) is None
    assert device_row["auth_state"]["revocation_status"] == "revoked"


@pytest.mark.parametrize("revoke_status", [200, 503])
def test_signed_out_account_disconnect_drains_inflight_first_reauth_before_returning(
    tmp_path, monkeypatch, listener, signing_key, revoke_status,
):
    exchange_started = threading.Event()
    exchange_release = threading.Event()
    revoked = []
    active = {}

    def provider(request):
        url = str(request.url)
        if url == PROVIDER.discovery_url:
            return httpx2.Response(200, json={"issuer": PROVIDER.issuer, "revocation_endpoint": REVOKE})
        if url == PROVIDER.default_endpoints["jwks_uri"]:
            return httpx2.Response(200, json=provider_keys(signing_key, "current"))
        if url == REVOKE:
            revoked.extend(parse_qs(request.content.decode())["token"])
            return httpx2.Response(revoke_status)
        assert url == PROVIDER.default_endpoints["token_endpoint"]
        exchange_started.set()
        assert exchange_release.wait(5)
        return httpx2.Response(200, json={
            "id_token": identity(signing_key, client_id=CLIENT_ID, nonce=active["attempt"].nonce),
            "access_token": "signed_out-fresh-bearer", "refresh_token": "signed_out-fresh-refresh",
            "scope": GRANT_SCOPES, "expires_in": 3600,
        })

    destination = make_kernel(store=CustodyStore(tmp_path / "destination"),
                              transport=httpx2.MockTransport(provider))
    peer = make_kernel(store=CustodyStore(destination.store.directory), transport=destination.transport)
    identifier = install_account(destination)
    destination.logout(force_local=True)
    signed_out_row = account_entry(destination, identifier)
    assert signed_out_row["slot_id"] is None and signed_out_row["auth_state"]["revocation_status"] == "local_only_forced"

    logins = LoginManager(destination)
    start = logins.start()
    attempt = active["attempt"] = logins.find(start["login_id"])

    draining = threading.Event()
    original_changing_registration = destination.store.changing_registration

    def observe_drain(registration_id):
        if exchange_started.is_set():
            draining.set()
        return original_changing_registration(registration_id)

    monkeypatch.setattr(destination.store, "changing_registration", observe_drain)
    try:
        with ThreadPoolExecutor(max_workers=2) as workers:
            completing = workers.submit(
                attempt.complete_callback_url,
                callback_url(attempt, code="signed_out-reauth-code"),
                message_id="signed_out-race-complete",
            )
            try:
                assert exchange_started.wait(3)
                disconnecting = workers.submit(destination.logout, on_fenced=logins.cancel_all)
                assert draining.wait(3)
                assert not disconnecting.done()
            finally:
                exchange_release.set()
            complete_reply = completing.result(timeout=3)
            logout_result = disconnecting.result(timeout=3)
    finally:
        logins.cancel_all()

    assert complete_reply["status"] == "cancelled"
    assert revoked == ["signed_out-fresh-refresh"]
    row = account_entry(peer, identifier)
    assert row["slot_id"] is None and row["parts"] == []
    with pytest.raises(SignInError, match="Sign in with ChatGPT"):
        peer.require_ready()
    if revoke_status == 200:
        assert logout_result == "revoked"
        assert retry_slot(peer.store, row) is None and row["auth_state"]["revocation_status"] == "revoked"
        assert json.loads((destination.store.directory / "auth.local.json").read_bytes()) == {}
    else:
        assert logout_result == "pending_remote_confirmation"
        assert row["auth_state"]["disconnect_pending"] is True
        assert row["auth_state"]["revocation_status"] == "pending"
        raw_slots = json.loads((destination.store.directory / "auth.local.json").read_bytes())
        assert raw_slots == {retry_slot(peer.store, row): {"refresh_token": "signed_out-fresh-refresh"}}


@pytest.mark.parametrize("revoke_status", [200, 503])
def test_untargeted_logout_with_no_saved_account_drains_inflight_first_signin(
    tmp_path, monkeypatch, listener, signing_key, revoke_status,
):
    exchange_started = threading.Event()
    exchange_release = threading.Event()
    revoked = []
    active = {}

    def provider(request):
        url = str(request.url)
        if url == PROVIDER.discovery_url:
            return httpx2.Response(200, json={"issuer": PROVIDER.issuer, "revocation_endpoint": REVOKE})
        if url == PROVIDER.default_endpoints["jwks_uri"]:
            return httpx2.Response(200, json=provider_keys(signing_key, "current"))
        if url == REVOKE:
            revoked.extend(parse_qs(request.content.decode())["token"])
            return httpx2.Response(revoke_status)
        assert url == PROVIDER.default_endpoints["token_endpoint"]
        exchange_started.set()
        assert exchange_release.wait(5)
        return httpx2.Response(200, json={
            "id_token": identity(signing_key, client_id=CLIENT_ID, sub="first-user",
                                 nonce=active["attempt"].nonce),
            "access_token": "first-signin-bearer", "refresh_token": "first-signin-refresh",
            "scope": GRANT_SCOPES, "expires_in": 3600,
        })

    kernel = make_kernel(store=CustodyStore(tmp_path / "custody"), transport=httpx2.MockTransport(provider))
    peer = make_kernel(store=CustodyStore(kernel.store.directory), transport=kernel.transport)
    assert kernel.store.entries() == {}

    logins = LoginManager(kernel)
    start = logins.start()
    attempt = active["attempt"] = logins.find(start["login_id"])
    assert attempt.bound is None

    draining = threading.Event()
    original_changing_registration = kernel.store.changing_registration

    def observe_drain(registration_id):
        if exchange_started.is_set() and registration_id == kernel._unbound_lock_id:
            draining.set()
        return original_changing_registration(registration_id)

    monkeypatch.setattr(kernel.store, "changing_registration", observe_drain)
    try:
        with ThreadPoolExecutor(max_workers=2) as workers:
            completing = workers.submit(
                attempt.complete_callback_url,
                callback_url(attempt, client_id=CLIENT_ID, code="first-signin-code"),
                message_id="first-signin-race",
            )
            try:
                assert exchange_started.wait(3)
                disconnecting = workers.submit(kernel.logout, on_fenced=logins.cancel_all)
                assert draining.wait(3)
                assert not disconnecting.done()
            finally:
                exchange_release.set()
            complete_reply = completing.result(timeout=3)
            logout_result = disconnecting.result(timeout=3)
    finally:
        logins.cancel_all()

    assert complete_reply["status"] == "cancelled"
    assert revoked == ["first-signin-refresh"]
    entries = list(peer.store.entries().values())
    assert len(entries) == 1
    row = entries[0]
    assert row["slot_id"] is None and row["parts"] == []
    assert row["auth_state"]["signing_out_generation"] is None
    assert peer.active_id() is None
    with pytest.raises(SignInError, match="Sign in with ChatGPT"):
        peer.require_ready()
    if revoke_status == 200:
        assert logout_result == "revoked"
        assert retry_slot(peer.store, row) is None
        assert row["auth_state"]["disconnect_pending"] is False
        assert row["auth_state"]["revocation_status"] == "revoked"
        assert json.loads((kernel.store.directory / "auth.local.json").read_bytes()) == {}
    else:
        assert logout_result == "pending_remote_confirmation"
        assert row["auth_state"]["disconnect_pending"] is True
        assert row["auth_state"]["revocation_status"] == "pending"
        raw_slots = json.loads((kernel.store.directory / "auth.local.json").read_bytes())
        assert raw_slots == {retry_slot(peer.store, row): {"refresh_token": "first-signin-refresh"}}


def test_peer_disconnecting_account_a_does_not_hijack_signed_out_account_b_reauth(
    tmp_path, listener, signing_key,
):
    source = make_kernel(store=CustodyStore(tmp_path / "source"))
    account_b = install_account(source, client_id="oaiapp_b", subject="subject-b",
                                bearer="source-b-bearer", refresh="source-b-refresh")

    exchange_started = threading.Event()
    exchange_release = threading.Event()
    revoked = []
    active = {}

    def provider(request):
        url = str(request.url)
        if url == PROVIDER.discovery_url:
            return httpx2.Response(200, json={"issuer": PROVIDER.issuer, "revocation_endpoint": REVOKE})
        if url == PROVIDER.default_endpoints["jwks_uri"]:
            return httpx2.Response(200, json=provider_keys(signing_key, "current"))
        if url == REVOKE:
            revoked.extend(parse_qs(request.content.decode())["token"])
            return httpx2.Response(200)
        assert url == PROVIDER.default_endpoints["token_endpoint"]
        exchange_started.set()
        assert exchange_release.wait(5)
        return httpx2.Response(200, json={
            "id_token": identity(signing_key, client_id="oaiapp_b", sub="subject-b",
                                 nonce=active["attempt"].nonce),
            "access_token": "reauth-b-bearer", "refresh_token": "reauth-b-refresh",
            "scope": GRANT_SCOPES, "expires_in": 3600,
        })

    kernel = make_kernel(store=CustodyStore(tmp_path / "shared"), transport=httpx2.MockTransport(provider))
    peer = make_kernel(store=CustodyStore(kernel.store.directory), transport=kernel.transport)
    assert install_account(kernel, client_id="oaiapp_b", subject="subject-b") == account_b
    kernel.logout(force_local=True)
    account_a = install_account(kernel, client_id="oaiapp_a", subject="subject-a",
                                bearer="active-a-bearer", refresh="active-a-refresh")
    assert account_entry(kernel, account_b)["auth_state"]["revocation_status"] == "local_only_forced"
    assert kernel.active_id() == account_a

    logins = LoginManager(kernel)
    start = logins.start(registration_id=account_b)
    attempt = active["attempt"] = logins.find(start["login_id"])
    try:
        with ThreadPoolExecutor(max_workers=1) as workers:
            completing = workers.submit(
                attempt.complete_callback_url,
                callback_url(attempt, code="reauth-b-code"),
                message_id="reauth-b-complete",
            )
            try:
                assert exchange_started.wait(3)
                assert peer.logout(registration_id=account_a) == "revoked"
                assert revoked == ["active-a-refresh"]
            finally:
                exchange_release.set()
            complete_reply = completing.result(timeout=3)
    finally:
        logins.cancel_all()

    assert complete_reply["status"] == "completed"
    assert revoked == ["active-a-refresh"]
    row_a = account_entry(peer, account_a)
    row_b = account_entry(peer, account_b)
    assert row_a["slot_id"] is None and row_a["auth_state"]["revocation_status"] == "revoked"
    assert row_a["auth_state"]["disconnect_pending"] is False
    assert row_b["slot_id"] is not None and row_b["auth_state"]["revocation_status"] == "active"
    assert row_b["auth_state"]["disconnect_pending"] is False
    assert peer.active_id() == account_b
    assert peer.require_ready(account_b) == account_b


def test_signed_out_account_disconnect_fences_own_row_blocks_newer_login_and_clears_fence(
    tmp_path,
):

    def unexpected_request(_request):
        pytest.fail("Disconnecting a signed_out account with no in-flight grant must not call the provider.")

    destination = make_kernel(store=CustodyStore(tmp_path / "destination"),
                              transport=httpx2.MockTransport(unexpected_request))
    peer = make_kernel(store=CustodyStore(destination.store.directory), transport=destination.transport)
    identifier = install_account(destination)
    destination.logout(force_local=True)
    before = account_entry(destination, identifier)
    assert before["slot_id"] is None and before["auth_state"]["revocation_status"] == "local_only_forced"

    observed = {}

    def verify_fenced_row(fence):
        assert fence.owner == identifier
        fenced = account_entry(peer, identifier)
        observed["signing_out_generation"] = fenced["auth_state"]["signing_out_generation"]
        observed["logout_generation"] = provider_state(peer)["logout_generation"]
        summary = peer.summary()["accounts"][0]
        observed["disconnect_pending"] = summary["disconnect_pending"]
        with pytest.raises(SignInError, match="Finish disconnecting"):
            peer.start_registration(registration_id=identifier)

    result = destination.logout(registration_id=identifier, on_fenced=verify_fenced_row)
    assert result == "local_only_forced"
    assert observed["signing_out_generation"] == observed["logout_generation"]
    assert observed["disconnect_pending"] is True

    after = account_entry(peer, identifier)
    assert after["slot_id"] is None and retry_slot(peer.store, after) is None
    assert after["auth_state"]["signing_out_generation"] is None
    assert after["auth_state"]["disconnect_pending"] is False
    assert after["auth_state"]["revocation_status"] == "local_only_forced"
    assert peer.active_id() is None

    # A new login for the disconnected account can start cleanly once logout clears its fence.
    _, _, bound = peer.start_registration(registration_id=identifier)
    assert bound["registration_id"] == identifier


def test_loopback_http_endpoint_resource_identity_target_noun_and_rejected_token(tmp_path):
    from custody import AuthKernel, ReauthorizationRequired

    # Loopback http allowed ONLY when issuer is loopback http.
    for host in ("127.0.0.1:8123", "[::1]:8123", "localhost:8123"):
        issuer = f"http://{host}"
        provider = AuthProvider(
            provider_id="mcp_local",
            title="local-mcp",
            flow="pkce_loopback",
            issuer=issuer,
            resource=f"{issuer}/mcp",
            discovery_url=f"{issuer}/.well-known/oauth-authorization-server",
            scopes=(),
            client_registration="static",
            client_id="cid-local",
            identity_mode="resource",
            target_noun="MCP server",
        )
        kernel = AuthKernel(provider, store=CustodyStore(tmp_path / f"c-{host.replace(':', '_')}"))
        assert kernel._endpoint(f"{issuer}/token") == f"{issuer}/token"
        assert kernel._identity({"access_token": "tok"}, "cid-local") == {
            "sub": oauth.resource_subject(issuer, f"{issuer}/mcp"),
            "name": "local-mcp",
        }
        assert provider.signed_out == "Sign in with local-mcp to use this MCP server."
        assert provider.sign_in_again == "The local-mcp session ended. Sign in again to use this MCP server."
        with pytest.raises(SignInError, match="untrusted endpoint"):
            kernel._endpoint(f"http://user:pass@{host}/token")
        with pytest.raises(SignInError, match="untrusted endpoint"):
            kernel._endpoint(f"{issuer}/../token")
        with pytest.raises(SignInError, match="untrusted endpoint"):
            kernel._endpoint(f"{issuer}/token?x=1")

    # Non-loopback http and https-issuer -> http-endpoint are strictly rejected.
    remote_http = AuthProvider(
        provider_id="mcp_bad",
        title="bad",
        flow="pkce_loopback",
        issuer="http://example.test",
        resource="http://example.test/mcp",
        discovery_url="http://example.test/.well-known/oauth-authorization-server",
        scopes=(),
        client_registration="static",
        client_id="cid-bad",
        identity_mode="resource",
    )
    with pytest.raises(SignInError, match="untrusted endpoint"):
        AuthKernel(remote_http, store=CustodyStore(tmp_path / "bad"))._endpoint("http://example.test/token")

    https_provider = AuthProvider(
        provider_id="mcp_https",
        title="https-mcp",
        flow="pkce_loopback",
        issuer="https://127.0.0.1:8123",
        resource="https://127.0.0.1:8123/mcp",
        discovery_url="https://127.0.0.1:8123/.well-known/oauth-authorization-server",
        scopes=(),
        client_registration="static",
        client_id="cid-https",
        identity_mode="resource",
    )
    with pytest.raises(SignInError, match="untrusted endpoint"):
        AuthKernel(https_provider, store=CustodyStore(tmp_path / "https"))._endpoint(
            "http://127.0.0.1:8123/token"
        )
    # Default target_noun keeps exact existing model-server wording.
    assert https_provider.signed_out == "Sign in with https-mcp to use this model server."
    assert https_provider.sign_in_again == "The https-mcp session ended. Sign in again to use these models."

    # rejected_token triggers single-flight refresh once, or marks reauthorize when no refresh token.
    refreshes = []

    def token_handler(request):
        if str(request.url).endswith("/token"):
            refreshes.append(parse_qs(request.content.decode())["refresh_token"][0])
            return httpx2.Response(200, json={
                "access_token": "rotated-access",
                "refresh_token": "rotated-refresh",
                "expires_in": 3600,
            })
        return httpx2.Response(200, json={})

    provider = AuthProvider(
        provider_id="mcp_rot",
        title="rot",
        flow="pkce_loopback",
        issuer="https://rot.example.test",
        resource="https://rot.example.test/mcp",
        discovery_url="https://rot.example.test/.well-known/oauth-authorization-server",
        scopes=(),
        default_endpoints={"token_endpoint": "https://rot.example.test/token"},
        client_registration="static",
        client_id="cid-rot",
        identity_mode="resource",
        target_noun="MCP server",
    )
    kernel = AuthKernel(
        provider,
        store=CustodyStore(tmp_path / "rot"),
        transport=httpx2.MockTransport(token_handler),
    )
    ident = install_account(
        kernel,
        bearer="stale-access",
        refresh="orig-refresh",
        subject=oauth.resource_subject(provider.issuer, provider.resource),
    )
    assert kernel.access(rejected_token="stale-access") == (ident, "rotated-access")
    # Calling again with the already-rotated rejected_token does not refresh a second time.
    assert kernel.access(rejected_token="stale-access") == (ident, "rotated-access")
    assert refreshes == ["orig-refresh"]

    # Without a refresh token, rejected_token sets reauthorize=True and raises ReauthorizationRequired.
    no_ref_kernel = AuthKernel(
        provider,
        store=CustodyStore(tmp_path / "no-ref"),
        transport=httpx2.MockTransport(token_handler),
    )
    ident2 = install_account(
        no_ref_kernel,
        bearer="only-access",
        refresh=None,
        subject=oauth.resource_subject(provider.issuer, provider.resource),
    )
    with pytest.raises(ReauthorizationRequired, match="use this MCP server"):
        no_ref_kernel.access(rejected_token="only-access")
    assert account_entry(no_ref_kernel, ident2)["auth_state"]["reauthorize"] is True


@pytest.mark.parametrize(("bound", "overlap"), [
    pytest.param(False, False, id="no_active_account"),
    pytest.param(True, False, id="bound_bystander"),
    pytest.param(True, True, id="concurrent_explicit_logout"),
])
@pytest.mark.parametrize("offline", [False, True])
def test_implicit_logout_drains_issued_grant_and_preserves_saved_account(
    listener, signing_key, monkeypatch, bound, offline, overlap,
):
    issued = threading.Event()
    release = threading.Event()
    draining = threading.Event()
    revoked = []

    def provider(request):
        url = str(request.url)
        if url == PROVIDER.discovery_url:
            return httpx2.Response(200, json={"issuer": PROVIDER.issuer, "revocation_endpoint": REVOKE})
        if url == PROVIDER.default_endpoints["jwks_uri"]:
            return httpx2.Response(200, json=provider_keys(signing_key, "current"))
        if url == REVOKE:
            token, = parse_qs(request.content.decode())["token"]
            revoked.append(token)
            if token == "abandoned":
                registry = kernel.store.registry()
                pending, = [item for item in registry["pending_revocations"] if item["registration_id"] == b]
                binding = registry["revocable_tokens"][pending["revocation_id"]]
                assert binding["signing_out_owner"] == (a if bound else b)
                assert account_entry(kernel, b) == saved
                if offline:
                    return httpx2.Response(503)
            return httpx2.Response(200)
        assert url == PROVIDER.default_endpoints["token_endpoint"]
        issued.set()
        assert release.wait(5)
        return httpx2.Response(200, json={
            "id_token": identity(signing_key, client_id=CLIENT_ID, sub="b", nonce=attempt.nonce),
            "access_token": "discarded", "refresh_token": "abandoned",
            "expires_in": 3600, "scope": GRANT_SCOPES,
        })

    kernel = make_kernel(transport=httpx2.MockTransport(provider))
    use_kernel(monkeypatch, kernel)
    b = install_account(kernel, subject="b", bearer="saved-b", refresh="original-b")
    saved = account_entry(kernel, b)
    a = install_account(kernel, subject="a", refresh="original-a")
    if not bound:
        assert kernel.logout(registration_id=a) == "revoked"
        assert kernel.active_id() is None
    rpc = ModelService()
    server = {"name": OPENAI_SIWC.server_name}
    target = {"registration_id": b} if bound else {"new_account": True}
    login = rpc.login_start({**server, **target})
    attempt = rpc.login_manager(OPENAI_SIWC).find(login["login_id"])
    registration_lock = kernel.store.changing_registration

    def observe_drain(identifier):
        if issued.is_set() and identifier == (b if bound else kernel._unbound_lock_id):
            draining.set()
        return registration_lock(identifier)

    monkeypatch.setattr(kernel.store, "changing_registration", observe_drain)
    with ThreadPoolExecutor(max_workers=2) as workers:
        completion = workers.submit(rpc.login_complete, {
            **server, "id": "exchange", "login_id": attempt.login_id,
            "callback_url": callback_url(attempt, client_id=CLIENT_ID, code="callback"),
        })
        try:
            assert issued.wait(3)
            logout = workers.submit(rpc.logout, server)
            assert draining.wait(3) and not logout.done()
            assert attempt.status_reply()["status"] == "cancelled"
            if overlap:
                peer = make_kernel(store=CustodyStore(kernel.store.directory), transport=kernel.transport)
                assert peer.logout(registration_id=a) == "revoked"
                assert account_entry(peer, a)["auth_state"]["signing_out_generation"] is None
        finally:
            release.set()
        assert completion.result(3)["status"] == "cancelled"
        result = logout.result(3)
    assert sorted(revoked) == ["abandoned", "original-a"]
    cold = make_kernel(store=CustodyStore(kernel.store.directory), transport=kernel.transport)
    assert cold.active_id() is None and account_entry(cold, b) == saved
    if offline:
        assert result["revocation"] == "pending_remote_confirmation"
        pending, = cold.store.registry()["pending_revocations"]
        assert pending["registration_id"] == b
        offline = False
        assert cold.logout() == "revoked"
        assert sorted(revoked) == ["abandoned", "abandoned", "original-a"]
    else:
        assert result["revocation"] == "revoked"
    assert cold.store.registry()["pending_revocations"] == []
    assert cold.store.registry()["revocable_tokens"] == {}
    assert cold.store.registry()["signing_out_owner"] is None
    assert account_entry(cold, b) == saved
    cold.use_account(b)
    assert cold.access() == (b, "saved-b")


@pytest.mark.parametrize(("fail_first", "reuse"), [
    (False, False), (True, False), (True, True),
])
def test_logout_drains_cancelled_exchange_for_other_active_account(monkeypatch, fail_first, reuse):
    seen = []

    def provider(request):
        if str(request.url) == PROVIDER.discovery_url:
            return httpx2.Response(200, json={"revocation_endpoint": REVOKE})
        token, = parse_qs(request.content.decode())["token"]
        seen.append(token)
        return httpx2.Response(503 if token == "abandoned" and fail_first else 200)

    kernel = make_kernel(transport=httpx2.MockTransport(provider))
    a = install_account(kernel, subject="a", refresh="old-a")
    b = install_account(kernel, subject="b", bearer="active-b", refresh="old-b")
    original = account_entry(kernel, b)
    _, generation, _ = kernel.start_registration(new_account=True)
    statuses = []
    attempt = SimpleNamespace(
        bound=None, generation=generation, lock=threading.Lock(), finish=statuses.append,
        pending=lambda: True, agent_name_hint=None,
    )
    monkeypatch.setattr(kernel, "_identity", lambda *args, **kwargs: {"sub": "b"})

    def issued_after_fence(fence):
        assert fence.owner == a
        kernel._accept_grant(attempt, CLIENT_ID, {
            "access_token": "discarded", "refresh_token": "abandoned",
            "expires_in": 3600, "scope": GRANT_SCOPES,
        }, time.time())
        pending, = kernel.store.registry()["pending_revocations"]
        assert pending["registration_id"] == b
        assert kernel.store.registry()["signing_out_owner"] == a

    result = kernel.logout(registration_id=a, on_fenced=issued_after_fence)
    assert statuses == ["cancelled"]
    assert sorted(seen) == ["abandoned", "old-a"]
    cold = make_kernel(transport=kernel.transport)
    assert account_entry(cold, b) == original
    assert cold.access() == (b, "active-b")
    if fail_first:
        assert result == "pending_remote_confirmation"
        assert account_entry(cold, a)["auth_state"]["signing_out_generation"] is not None
        if reuse:
            assert install_account(cold, subject="b", bearer="new-b", refresh="abandoned") == b
            original = account_entry(cold, b)
            cold = make_kernel(store=CustodyStore(kernel.store.directory), transport=kernel.transport)
            assert oauth.revocations_for(cold.store.registry(), original) == []
        fail_first = False
        assert cold.logout(registration_id=a) == "revoked"
        if reuse:
            assert sorted(seen) == ["abandoned", "old-a"]
            assert cold.store.get_secret(original["ref_id"])["refresh_token"] == "abandoned"
        else:
            assert sorted(seen) == ["abandoned", "abandoned", "old-a"]
    else:
        assert result == "revoked"
    assert cold.store.registry()["pending_revocations"] == []
    assert cold.store.registry()["revocable_tokens"] == {}
    assert account_entry(cold, b) == original
    assert cold.access() == (b, "new-b" if reuse else "active-b")


@pytest.mark.parametrize("hint", ["access_token", "refresh_token"])
def test_retry_discards_only_the_already_active_revocation_token(hint):
    sent = []

    def provider(request):
        if str(request.url) == PROVIDER.discovery_url:
            return httpx2.Response(200, json={"revocation_endpoint": REVOKE})
        sent.extend(parse_qs(request.content.decode())["token"])
        return httpx2.Response(200)

    kernel = make_kernel(transport=httpx2.MockTransport(provider))
    a = install_account(kernel, subject="a", refresh="old-a")
    b = install_account(kernel, subject="b", bearer="live-bearer", refresh="live-refresh")
    row = account_entry(kernel, b)
    live = kernel.store.get_secret(row["ref_id"])
    with kernel.store.changing() as change:
        registry = change.registry
        slots = {}
        for token in (live[hint], "discarded"):
            slot = uuid4().hex
            registry = oauth.queue_revocation(registry, row, slot, hint, a)
            slots[slot] = {hint: token}
        change.commit(registry, slots)
    cold = make_kernel(store=CustodyStore(kernel.store.directory), transport=kernel.transport)
    assert cold.logout(registration_id=a) == "revoked"
    assert sorted(sent) == ["discarded", "old-a"]
    assert cold.store.registry()["pending_revocations"] == []
    assert cold.store.registry()["revocable_tokens"] == {}
    assert cold.store.get_secret(row["ref_id"]) == live
    assert cold.access() == (b, "live-bearer")


def test_stacked_offline_revocations_are_durable_before_http_and_do_not_touch_new_login():
    offline = True
    seen = []
    entered = threading.Barrier(2)

    def provider(request):
        if str(request.url) == PROVIDER.discovery_url:
            return httpx2.Response(200, json={"revocation_endpoint": REVOKE})
        token, = parse_qs(request.content.decode())["token"]
        registry = kernel.store.registry()
        assert registry["signing_out_owner"] in (a, b)
        slots = json.loads((kernel.store.directory / "auth.local.json").read_bytes())
        assert {item["revocation_id"] for item in registry["pending_revocations"]} == registry["revocable_tokens"].keys()
        assert token in {slots[binding["slot_id"]]["refresh_token"]
                         for binding in registry["revocable_tokens"].values()}
        assert token not in json.dumps(registry)
        seen.append(token)
        if offline and token in ("old-a-token", "old-b-token"):
            entered.wait(timeout=5)
        return httpx2.Response(503 if offline else 200)

    kernel = make_kernel(transport=httpx2.MockTransport(provider))
    a = install_account(kernel, subject="a", refresh="old-a-token")
    b = install_account(kernel, subject="b", refresh="old-b-token")
    _, generation, _ = kernel.start_registration(new_account=True)
    attempt = SimpleNamespace(
        bound=None, generation=generation, lock=threading.Lock(), finish=lambda *_: None,
        pending=lambda: True, agent_name_hint=None,
    )
    fenced = threading.Event()
    release = threading.Event()

    def pause(fence):
        assert fence.owner == a
        fenced.set()
        assert release.wait(5)

    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(kernel.logout, registration_id=a, on_fenced=pause)
        try:
            assert fenced.wait(5)
            with pytest.MonkeyPatch.context() as fixture:
                fixture.setattr(kernel, "_identity", lambda *args, **kwargs: {"sub": "a"})
                kernel._accept_grant(attempt, CLIENT_ID, {
                    "access_token": "racing-bearer", "refresh_token": "racing-token",
                    "expires_in": 3600, "scope": GRANT_SCOPES,
                }, time.time())
            second = workers.submit(kernel.logout, registration_id=b)
        finally:
            release.set()
        assert first.result(8) == second.result(8) == "pending_remote_confirmation"

    cold = make_kernel(transport=kernel.transport)
    registry = cold.store.registry()
    assert set(registry) == {"file_format", "storage_backend", "signing_out_owner", "providers",
                             "entries", "receipts", "pending_revocations", "revocable_tokens"}
    assert registry["file_format"] == 3 and len(registry["pending_revocations"]) == 3
    assert sorted(seen) == ["old-a-token", "old-b-token", "racing-token"]
    new_id = install_account(cold, subject="a", client_id="oaiapp_new",
                             bearer="new-bearer", refresh="new-token")
    offline = False
    assert cold.logout(registration_id=b) == "revoked"
    assert len(cold.store.registry()["pending_revocations"]) == 2
    assert cold.logout(registration_id=a) == "revoked"
    assert cold.access() == (new_id, "new-bearer")
    assert sorted(seen) == sorted(["old-a-token", "old-b-token", "racing-token"] * 2)
    registry = cold.store.registry()
    assert registry["pending_revocations"] == [] and registry["revocable_tokens"] == {}
    assert registry["signing_out_owner"] is None
