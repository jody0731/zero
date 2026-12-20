"""Frozen schemas and masked credentials through both protocol doors."""

import json
import socket
import threading
from contextlib import contextmanager
from http.client import HTTPConnection
from io import BytesIO
from types import SimpleNamespace
from uuid import uuid4

import httpx2
import pytest
from jsonschema import Draft202012Validator

from apps.http_door.door import Door, Handler
from apps.http_door.guard import Guard, Refused, sign_in_code
from client.connection import Connection, request
from components.model import auth_providers, connect
from components.model.auth_providers import OPENAI_SIWC, ModelAuthAdapter
from custody import AuthProvider, oauth
from protocol import schema, version
from server.server import Server
from test_credentials import REF, SECRET, answer, configure, form, park, parked_model
from test_park import parking
from test_siwc import Listener, install_account, make_kernel, use_kernel

DEVICE_SERVER = "fixture_device_server"


def validate(document, key, value):
    Draft202012Validator(schema.strict({
        "$defs": document["$defs"], "$ref": f"#/$defs/{key}",
    })).validate(value)


class Wire:
    def __init__(self, payload):
        self.input = BytesIO(json.dumps(payload).encode() + b"\n")

    def settimeout(self, seconds):
        pass

    def recv(self, size):
        return self.input.read(size)

    def sendall(self, data):
        self.reply = json.loads(data)


def wire_request(server, payload):
    wire = Wire(payload)
    server.serve_connection(wire)
    return wire.reply


def door_request(connection, payload):
    data = json.dumps(payload).encode()
    handler = Handler.__new__(Handler)
    handler.headers = {"Content-Type": "application/json", "Content-Length": str(len(data))}
    handler.body_length = len(data)
    handler.rfile = BytesIO(data)
    handler.server = SimpleNamespace(connection=lambda: connection)
    handler.send_json = lambda status, reply: setattr(handler, "response", reply)
    try:
        handler.api_request()
    except Refused as error:
        return {"ok": False, "error": str(error)}
    return handler.response


@contextmanager
def listeners(server, paths, *, http):
    # Report whether this runner can bind before starting a background server.
    paths.make()
    with socket.socket(socket.AF_UNIX) as probe:
        probe.bind(str(paths.socket))
    paths.socket.unlink()
    done = threading.Event()
    thread = threading.Thread(target=server.serve, kwargs={"ready": done})
    thread.start()
    try:
        assert done.wait(10)
        token = server.app_token.current()
        if not http:
            yield lambda payload: request(paths.socket, {**payload, "token": token})
            return
        with socket.socket(socket.AF_INET) as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            port = listener.getsockname()[1]
            guard = Guard(port, paths.app_token)
            cookie = guard.set_cookie(guard.sign_in(sign_in_code(token)).cookie)
            door = Door(paths, port, listener=listener.dup(), guard=guard, ensure=lambda: None)
        worker = threading.Thread(target=door.serve)
        worker.start()

        def post(payload):
            http_connection = HTTPConnection("127.0.0.1", port, timeout=10)
            try:
                http_connection.request("POST", "/api/request", json.dumps(payload), {
                    "Cookie": cookie, "Content-Type": "application/json",
                })
                return json.loads(http_connection.getresponse().read())
            finally:
                http_connection.close()

        try:
            yield post
        finally:
            door.stop()
            worker.join(10)
    finally:
        server.stop()
        thread.join(15)


@pytest.fixture(params=["unix-framing", "http-handler", "unix-socket", "http-listener"])
def protocol_route(request, parking, paths, monkeypatch):
    configure()
    monkeypatch.setattr(oauth, "CallbackServer", Listener)
    kernel = make_kernel(transport=httpx2.MockTransport(lambda req: httpx2.Response(503)))
    use_kernel(monkeypatch, kernel)
    install_account(kernel)
    issuer = "https://device.example.test"
    adapter = ModelAuthAdapter(AuthProvider(
        "fixture_device", "Fixture Device", "device_code", issuer, issuer + "/v1",
        issuer + "/discovery", ("invoke",), client_id="fixture-public-client",
    ), DEVICE_SERVER)
    monkeypatch.setitem(auth_providers.PROVIDERS, adapter.auth_id, adapter)
    connect.save_server(DEVICE_SERVER, {"url": adapter.provider.resource, "auth": adapter.auth_id,
                                       "reply_api": "responses", "billing": "subscription"})

    def no_device_authorization(request):
        pytest.fail("An older client started a device authorization request")

    device = make_kernel(adapter=adapter, transport=httpx2.MockTransport(no_device_authorization))
    use_kernel(monkeypatch, device, adapter)
    runtime = parking({"setup": parked_model(form())})
    server = Server(runtime, paths)
    try:
        if request.param in ("unix-socket", "http-listener"):
            with listeners(server, paths, http=request.param == "http-listener") as call:
                yield runtime, kernel, call
            return
        from server import peers

        monkeypatch.setattr(peers, "peer_of", lambda conn: (None, None))
        token = server.app_token.current()
        if request.param == "http-handler":
            monkeypatch.setattr("client.connection.request", lambda path, payload, timeout: wire_request(server, payload))
            connection = Connection(paths, relayed=True, source="web")
            yield runtime, kernel, lambda payload: door_request(connection, payload)
        else:
            yield runtime, kernel, lambda payload: wire_request(server, {**payload, "token": token})
    finally:
        runtime.stop()
        runtime.store.close()


def test_current_wire_and_refusal_before_any_credential_change(protocol_route):
    runtime, kernel, call = protocol_route
    sid, ask = park(runtime)
    document = json.loads(schema.PATH.read_text())
    assert document["x-protocol"] == version.PROTOCOL
    fields = {key: value for key, value in answer(sid, ask).items() if key != "message"}
    for protocol in range(8, version.OLDEST):
        for request in ({"message": "credentials/answer", **fields},
                        {"message": "model/server/login_start", "name": DEVICE_SERVER, "id": uuid4().hex}):
            refusal = call({**request, "protocol": protocol})
            assert not refusal["ok"] and "protocol" in refusal["error"]
            validate(document, "error", refusal)
            assert runtime.services["credentials"].store.get_secret(REF) is None
            assert runtime.store.open_ask(sid)["id"] == ask["id"]

    def message(name, /, **values):
        payload = {"message": name, "protocol": version.PROTOCOL, **values}
        key = schema.key(name)
        validate(document, key, payload)
        reply = call(payload)
        assert reply["ok"], reply
        validate(document, key + ".reply", reply)
        return reply

    status = message("credentials/status")
    assert {"storage_backend", "count", "pending_disconnects"} <= status.keys()
    assert message("credentials/answer", **fields)["saved"]
    assert runtime.store.message_reply(fields["id"]) is None
    selected = {"name": OPENAI_SIWC.server_name}
    assert kernel.active_id() is not None
    started = message("model/server/login_start", id=uuid4().hex, **selected)
    listing = message("model/server/list")
    row = next(row for row in listing["servers"] if row["name"] == OPENAI_SIWC.server_name)
    assert row["pending_login"]["login_id"] == started["login_id"]
    assert row["auth_flow"] == row["pending_login"]["flow"] == started["flow"]
    checked = message("model/server/login_status", login_id=started["login_id"])
    cancelled = message("model/server/login_cancel", login_id=started["login_id"], id=uuid4().hex)
    disconnected = message("model/server/logout", id=uuid4().hex, **selected)
    for reply in (row, checked, cancelled, disconnected):
        assert reply["accounts"]
        assert all("disconnect_pending" in account for account in reply["accounts"])
    assert disconnected["revocation"] == "pending_remote_confirmation"
    pending = next(account for account in disconnected["accounts"] if account["disconnect_pending"])
    cleared = message("model/server/logout", id=uuid4().hex, force_local=True,
                      registration_id=pending["registration_id"], **selected)
    assert cleared["revocation"] == "local_only_forced"
    for retired in ("vault/status", "vault/answer"):
        refused = call({"message": retired, "protocol": version.PROTOCOL, **fields})
        assert refused["ok"] is False
        validate(document, "error", refused)
    assert runtime.services["credentials"].store.get_secret(REF) == {"api_key": SECRET}
