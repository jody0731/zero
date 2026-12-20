"""Credential rotation and the shared lock order through connector entry points."""

from threading import Event, Thread
from types import SimpleNamespace

import pytest

import paths
from components.model import connect, servers
from custody import CustodyStore
from credential_fixtures import seed_model_key

MODEL = "fixture-model/chat"
NAME = "fixture-model"
BEFORE = "https://before.example.test/v1"
AFTER = "https://after.example.test/v1"


def configure(*, key_env=False):
    paths.models_file().write_text(
        f'[{NAME}]\nurl = "{BEFORE}"\ncontext_window = 8192\n'
        + ('key_env = "FIXTURE_MODEL_API_KEY"\n' if key_env else "")
    )


@pytest.mark.parametrize("required", [False, True])
def test_active_model_client_rotates_and_stops_using_a_deleted_key(monkeypatch, required):
    monkeypatch.delenv("FIXTURE_MODEL_API_KEY", raising=False)
    configure(key_env=required)
    connect.set_key(NAME, "key-one")
    resolved = servers.resolve(MODEL, refresh=False)
    api = resolved[0].api
    created, closed = [], []

    def client(url, key, timeout):
        result = SimpleNamespace(api_key=key, close=lambda: closed.append(key))
        created.append(result)
        return result

    monkeypatch.setattr(api, "make_client", client)
    active = servers.Model(MODEL, timeout=10, resolved=resolved)
    before = active.client
    assert active.client_for(10) is before and before.api_key == "key-one"
    store = CustodyStore()
    labels = servers.credential_labels(NAME, BEFORE)
    store.save("update", labels, {"api_key": "key-two"}, ask_id="rotation")
    after = active.client_for(10)
    assert after is not before and after.api_key == "key-two"
    assert active.client_for(10) is after and closed == ["key-one"]
    connect.set_key(NAME, None)
    if required:
        with pytest.raises(servers.ModelServerError, match="no API key"):
            active.client_for(10)
        assert active.client is None
    else:
        assert active.client_for(10).api_key == servers.NO_KEY
    assert closed == ["key-one", "key-two"]


def test_connect_and_custody_writers_complete_without_nested_home_lock(monkeypatch):
    configure()
    seed_model_key(NAME, "prior")
    entered, release = Event(), Event()
    writes, errors = [], []
    original = CustodyStore.changing

    def changing(store):
        scope = original(store)
        if not entered.is_set():
            entered.set()
            assert release.wait(5)
        return scope

    monkeypatch.setattr(CustodyStore, "changing", changing)
    monkeypatch.setattr(connect, "listing", lambda *args, **kwargs: [])
    monkeypatch.setattr(connect, "test_call", lambda *args, **kwargs: None)

    def run(operation):
        try:
            writes.append(operation())
        except Exception as error:
            errors.append(error)

    reconnect = Thread(target=run, args=(lambda: connect.connect({
        "name": NAME, "url": AFTER, "key": "rebound", "model": "chat", "context_window": 8192,
    }),), daemon=True)
    rotate = Thread(target=run, args=(lambda: connect.set_key(NAME, "rotated"),), daemon=True)
    reconnect.start()
    assert entered.wait(5)
    rotate.start()
    release.set()
    reconnect.join(5)
    rotate.join(5)
    assert not reconnect.is_alive() and not rotate.is_alive()
    assert not errors and len(writes) == 2
    route = servers.find(NAME)
    assert route.url == AFTER and servers.api_key(route) == "rotated"


def test_utility_resolves_rotated_key_only_at_send_and_rejects_an_old_url():
    import httpx2
    from components.model.apis.search import SearchError

    def setup(url):
        paths.models_file().write_text(
            f'[{NAME}]\nurl = "{url}"\nsearch_api = "deepseek_search"\n'
        )

    setup(BEFORE)
    connect.set_key(NAME, "first")
    service = servers.utility_services("search")[NAME]
    connect.set_key(NAME, "rotated")
    seen = []

    def send(request):
        seen.append((str(request.url), request.headers["authorization"]))
        return httpx2.Response(200, json={"results": []})

    transport = httpx2.MockTransport(send)
    service.api.search(service, "fixture", 1, 1, transport, lambda: None)
    assert seen == [(service.url, "Bearer rotated")]
    setup(AFTER)
    connect.set_key(NAME, "new-recipient")
    with pytest.raises(SearchError, match="connection changed"):
        service.api.search(service, "fixture", 1, 1, transport, lambda: None)
    assert len(seen) == 1


def test_generic_request_errors_report_only_a_configured_destination():
    from core.llm import request_error_text

    url = "https://name:password@fixture.example.test/v1/models?token=private#private"
    error = ValueError(f"Request to {url} with Authorization: secret")
    expected = "ValueError at https://fixture.example.test/v1/models"
    assert connect.error_text(error, url) == expected
    assert request_error_text(error, SimpleNamespace(base_url=url)) == expected
