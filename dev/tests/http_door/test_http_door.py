"""Browser pairing, HTTP requests, SSE, idle exit and socket activation."""

import email.message
import fcntl
import http.client
import json
import os
import queue
import shlex
import socket
import subprocess
import sys
import threading
import time
import tomllib
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import pytest

from operating_system import home_lock
from apps.http_door import door as door_module, guard as guard_module
from apps.http_door import launcher
from operating_system.linux import activation, services
from paths import write_whole
from apps.http_door.door import Door, Handler
from apps.http_door.guard import Guard, Refused
from apps.cli import door_units
from client import connection as client_connection
from client import launcher as server_launcher
from client.launcher import Hung
from helpers import server_process
from protocol import version
from protocol.messages import AUTHORIZATION_REFUSED
from server.peers import COMMAND_REFUSED
from operating_system.linux.process_identity import process_parent as parent
from test_on_demand import scripted_server_command, wait_for
from sessions.entries import build_record

ROOT = Path(__file__).resolve().parents[3]
DOOR_SCRIPT = ROOT / "apps" / "http_door" / "main.py"


def headers(**given):
    found = email.message.Message()
    for name, value in given.items():
        found[name.replace("_", "-")] = value
    return found


def token_file(tmp_path, text="the-token"):
    path = tmp_path / "app-token"
    path.write_text(text + "\n")
    return path



# The guard


def test_the_host_must_be_the_doors_own(tmp_path):
    guard = Guard(4747, token_file(tmp_path))
    guard.place(headers(Host="127.0.0.1:4747"))
    guard.place(headers(Host="localhost:4747"))
    for host in ("evil.example:4747", "127.0.0.1:4748", "127.0.0.1", None):
        given = headers(Host=host) if host else headers()
        with pytest.raises(Refused) as refused:
            guard.authorize(given)
        # A rebinding name gets nothing: 421 before anything runs
        assert refused.value.status == 421


def test_another_sites_page_reaches_nothing(tmp_path):
    guard = Guard(4747, token_file(tmp_path))
    for given in (headers(Host="127.0.0.1:4747", Origin="https://evil.example"),
                  headers(Host="127.0.0.1:4747", Origin="null"),
                  headers(Host="127.0.0.1:4747",
                          Origin="http://localhost:9999"),
                  headers(Host="127.0.0.1:4747", Sec_Fetch_Site="cross-site"),
                  headers(Host="127.0.0.1:4747", Sec_Fetch_Site="same-site")):
        with pytest.raises(Refused) as refused:
            guard.authorize(given)
        assert refused.value.status == 403


def test_a_browser_needs_its_cookie_even_from_the_users_own_process(tmp_path):
    guard = Guard(4747, token_file(tmp_path))
    page = dict(Host="127.0.0.1:4747", Origin="http://127.0.0.1:4747")
    with pytest.raises(Refused) as refused:
        guard.authorize(headers(**page))
    assert refused.value.status == 401
    cookie = guard.sign_in(guard_module.sign_in_code("the-token")).cookie
    named = guard_module.cookie_name(4747)
    guard.authorize(headers(**page, Cookie=f"a=b; {named}={cookie}"))
    # The cookie is derived from the token, never the token
    assert "the-token" not in cookie and "the-token" not in guard.set_cookie(cookie)
    assert "HttpOnly" in guard.set_cookie(cookie)
    assert "SameSite=Strict" in guard.set_cookie(cookie)
    with pytest.raises(Refused):
        guard.authorize(headers(**page, Cookie=f"{named}=forged"))
    # A navigation the user made (no Origin, Sec-Fetch-Site none) is a
    # browser's too
    with pytest.raises(Refused):
        guard.authorize(headers(Host="127.0.0.1:4747", Sec_Fetch_Site="none"))


def test_a_sign_in_link_works_once_and_not_for_long(tmp_path):
    guard = Guard(4747, token_file(tmp_path))
    now = time.time()
    code = guard_module.sign_in_code("the-token", now=now)
    assert guard.sign_in(code, now=now)
    for bad in (code, guard_module.sign_in_code("another-token", now=now),
                guard_module.sign_in_code("the-token", now=now - 600),
                "nonsense", code.replace(".", "x", 1)):
        with pytest.raises(Refused):
            guard.sign_in(bad, now=now)


@pytest.mark.parametrize("extra,status", [
    ({}, 401), ({"Cookie": "fake=value"}, 401),
    ({"Authorization": "Bearer the-token"}, 403),
])
def test_control_always_needs_a_pairing_cookie(tmp_path, extra, status):
    guard = Guard(4747, token_file(tmp_path))
    with pytest.raises(Refused) as error:
        guard.authorize(headers(Host="localhost:4747", **extra))
    assert error.value.status == status
    cookie = guard.sign_in(guard_module.sign_in_code("the-token")).cookie
    guard.authorize(headers(Host="localhost:4747", Cookie=guard.set_cookie(cookie)))


def test_sign_in_is_single_use_on_simultaneous_requests(tmp_path):
    guard = Guard(4747, token_file(tmp_path))
    code = guard_module.sign_in_code("the-token")
    ready = threading.Barrier(12)

    def redeem(_):
        ready.wait(5)
        try:
            return guard.sign_in(code)
        except Refused as error:
            assert error.status == 403 and "used" in str(error)
            return None

    with ThreadPoolExecutor(max_workers=12) as pool:
        assert sum(bool(value) for value in pool.map(redeem, range(12))) == 1


def test_an_unauthenticated_request_cannot_start_the_server(tmp_path):
    guard = Guard(4747, tmp_path / "app-token", make_token=lambda: pytest.fail("unpaired"))
    with pytest.raises(Refused) as refused:
        guard.authorize(headers(Host="localhost:4747"))
    assert refused.value.status == 401


CONTROL_REQUESTS = [
    ("POST", "/api/request", {"message": "server/hello"}, {}),
    ("GET", "/api/events", None, {}),
    ("GET", "/api/dictation/sample/events", None, {}),
    ("POST", "/api/dictation", {}, {}),
    ("POST", "/api/dictation/sample/chunk", {}, {}),
    ("POST", "/api/dictation/sample/stop", {}, {}),
    ("POST", "/api/dictation/sample/cancel", {}, {}),
    ("POST", "/api/attachments", b"sample", {"X-Attachment-Name": "note.txt"}),
    ("GET", "/api/attachments/sample", None, {}),
    ("HEAD", "/api/attachments/sample", None, {}),
    ("POST", "/api/speech", {"text": "sample"}, {}),
]


@pytest.fixture
def control_handler(paths):
    door = Door.__new__(Door)
    door.paths = paths
    door.pool = client_connection.RelayPool(paths.socket)
    door.busy_lock = threading.Lock()
    door.sleeping_streams = set()
    door.hold = door.let_go = lambda: None
    door.ensure = lambda: pytest.fail("unexpected server launch")
    door.guard = Guard(4747, paths.app_token)
    handler = Handler.__new__(Handler)
    handler.server = door
    paths.app_token.write_text("page-token")
    cookie = door.guard.sign_in(guard_module.sign_in_code("page-token")).cookie
    handler.headers = headers(Host="127.0.0.1:4747", Cookie=door.guard.set_cookie(cookie))
    handler.connection = None
    handler.send_response = lambda *args: pytest.fail("unexpected headers")
    return handler


@pytest.mark.parametrize("method, path",
                         [case[:2] for case in CONTROL_REQUESTS])
def test_control_routes_check_authority_before_any_headers(
        control_handler, monkeypatch, method, path):
    seen = []

    def backend(socket_path, payload, timeout):
        seen.append(payload)
        return {"ok": False, "code": AUTHORIZATION_REFUSED, "error": "denied"}

    monkeypatch.setattr(client_connection, "request", backend)
    handler = control_handler
    handler.command, handler.path = method, path
    statuses = []
    handler.refuse = lambda status, why: statuses.append((status, why))
    handler.route(method)
    assert statuses == [(403, "denied")]
    [proof] = seen
    assert proof["message"] == "server/authorize"
    assert "relayed_for_pid" not in proof
    assert proof["relayed"] is True


@pytest.mark.parametrize("failure", [client_connection.NoAnswer,
                                     client_connection.ProtocolError, Hung])
def test_session_stream_returns_503_when_authority_cannot_be_checked(
        control_handler, monkeypatch, failure):
    def unavailable(*args):
        raise failure("unable to verify the caller")

    monkeypatch.setattr(client_connection, "request", unavailable)
    control_handler.path = "/api/events"
    with pytest.raises(Refused) as refused:
        control_handler.routed("GET")
    assert refused.value.status == 503


@pytest.mark.parametrize("method, path, handler_name, wakes", [
    ("GET", "/api/events", "events", False),
    ("POST", "/api/request", "api_request", True),
])
def test_authorization_wakes_the_server_for_active_requests(
        control_handler, monkeypatch, method, path, handler_name, wakes):
    launches = []
    control_handler.server.ensure = lambda: launches.append(True)

    def backend(*args):
        if not launches:
            raise client_connection.ServerAsleep("no server")
        return {"ok": True}

    monkeypatch.setattr(client_connection, "request", backend)
    setattr(control_handler, handler_name, lambda *args: "dispatched")
    control_handler.path = path
    assert control_handler.routed(method) == "dispatched"
    assert launches == ([True] if wakes else [])


def test_session_stream_does_not_start_the_server_for_a_missing_token(
        control_handler):
    door = control_handler.server
    door.guard.make_token = door.ensure
    door.paths.app_token.unlink()
    control_handler.path = "/api/events"
    cookie = guard_module.cookie_name(door.guard.port)
    control_handler.headers["Cookie"] = f"{cookie}=sample"
    with pytest.raises(Refused) as refused:
        control_handler.routed("GET")
    assert refused.value.status == 503
    assert not door.paths.app_token.exists()


@pytest.mark.parametrize(("credential", "asleep", "opens"), [
    (False, False, False), (False, True, False), (True, False, False), (True, True, True),
])
def test_session_stream_requires_a_reply_or_a_credential_and_an_absent_server(
        control_handler, monkeypatch, credential, asleep, opens):
    door = control_handler.server
    control_handler.path = "/api/events"
    if not credential:
        del control_handler.headers["Cookie"]
    sent = []

    class Authorizer:
        def connect(self, path):
            if asleep:
                raise FileNotFoundError(path)

        def send(self, data):
            sent.append(json.loads(bytes(data)))
            return len(data)

        def recv(self, size):
            return b""

        def settimeout(self, _seconds):
            pass

        def close(self):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_):
            self.close()

    monkeypatch.setattr(client_connection.socket, "socket", lambda *_: Authorizer())
    control_handler.events = lambda *_: "stream opened"
    if opens:
        assert control_handler.routed("GET") == "stream opened"
    else:
        with pytest.raises(Refused) as refused:
            control_handler.routed("GET")
        assert refused.value.status == (503 if credential else 401)
    assert [payload["message"] for payload in sent] == (
        ["server/authorize"] if credential and not asleep else []
    )


# The door, end to end


@pytest.fixture
def door(paths):
    """The door on a port of its own, in a thread, idle after a minute."""
    found = Door(paths, 0, idle_seconds=60,
                 ensure=lambda: None)
    thread = threading.Thread(target=found.serve, daemon=True)
    thread.start()
    yield found
    found.stop()
    thread.join(10)


@pytest.fixture
def bounded_sse_queues(monkeypatch):
    queues = []

    class ObservedQueue(queue.Queue):
        def __init__(self, maxsize=0):
            super().__init__(maxsize)
            self.blocked = threading.Event()
            self.terminal_blocked = threading.Event()
            queues.append(self)

        def put(self, item, *args, **kwargs):
            try:
                return super().put(item, *args, **kwargs)
            except queue.Full:
                self.blocked.set()
                if isinstance(item, dict) and "bye" in item:
                    self.terminal_blocked.set()
                raise

    monkeypatch.setattr(door_module, "SSE_QUEUE_MAX", 2)
    monkeypatch.setattr(door_module, "queue", SimpleNamespace(
        Queue=ObservedQueue, Empty=queue.Empty, Full=queue.Full,
    ))
    return queues


class EventWatch:
    bye = None

    def __init__(self, events):
        self.events = events
        self.read_count = 0
        self.reader = None
        self.closed = threading.Event()

    def __iter__(self):
        self.reader = threading.current_thread()
        for event in self.events:
            self.read_count += 1
            yield event

    def close(self):
        self.closed.set()


@pytest.mark.parametrize("reason", ["behind", "restart"])
def test_internal_sse_reopen_notifies_the_browser_and_resumes_at_its_cursor(reason):
    class ListWatch(EventWatch):
        def __iter__(self):
            yield {"sessions": []}
            assert self.closed.wait(5)

    opened = []

    def watch(payload):
        if payload["message"] == "session/list":
            return ListWatch([])
        assert payload["session"] == "session-1"
        opened.append(payload["after"])
        if len(opened) == 1:
            stream = EventWatch([{"record": {"seq": 4}}])
            stream.bye = reason
            return stream
        return EventWatch([{"record": {"seq": 5}}])

    connection = SimpleNamespace(stream=watch)
    output = []

    def write(kind, event):
        output.append((kind, event))
        if kind == "session" and event == {"record": {"seq": 5}}:
            raise BrokenPipeError

    handler = SimpleNamespace(
        server=SimpleNamespace(connection=lambda *, wake: connection),
        write_event=write,
        write_ping=lambda: pytest.fail("reopened watch did not send an event"),
    )
    door_module.Stream(handler, "session-1", 2).run()
    assert opened == [2, 4]
    assert [item for item in output if item[0] != "list"] == [
        ("session", {"record": {"seq": 4}}),
        ("awake", {"why": reason}),
        ("session", {"record": {"seq": 5}}),
    ]


def test_reopening_and_closing_sse_release_readers_with_full_queues(bounded_sse_queues):
    watches = []

    def watch_list(payload):
        assert payload["message"] == "session/list"
        watch = EventWatch([{"sessions": []}] * 100)
        watches.append(watch)
        return watch

    connection = SimpleNamespace(stream=watch_list)
    handler = SimpleNamespace(
        server=SimpleNamespace(connection=lambda *, wake: connection),
    )
    stream = door_module.Stream(handler, None, 0)
    try:
        assert stream.opened()
        old_queue = stream.events
        old_stop = stream.stop_event
        assert old_queue.blocked.wait(3)
        assert old_queue.qsize() == old_queue.maxsize == 2
        assert watches[0].read_count == 3

        assert stream.opened()
        assert old_stop.is_set() and stream.stop_event is not old_stop
        watches[0].reader.join(3)
        assert not watches[0].reader.is_alive()
        assert watches[0].closed.is_set()
        assert stream.events is not old_queue and stream.events.blocked.wait(3)
        assert stream.events.qsize() == 2 and watches[1].read_count == 3
    finally:
        stream.close()
    watches[1].reader.join(3)
    assert not watches[1].reader.is_alive()
    assert watches[1].closed.is_set()


def test_dictation_disconnect_releases_a_full_sse_queue(bounded_sse_queues):
    watch = EventWatch([{"event": "transcript", "text": str(index)} for index in range(3)])
    connection = SimpleNamespace(watch_dictation=lambda *_args, **_fields: watch)
    handler = Handler.__new__(Handler)
    handler.server = SimpleNamespace(connection=lambda: connection)
    handler.send_response = handler.send_header = lambda *_args: None
    handler.security_headers = handler.end_headers = lambda: None

    def disconnect(kind, event):
        assert kind == "transcript" and event["text"] == "0"
        [backlog] = bounded_sse_queues
        assert backlog.terminal_blocked.wait(3)
        assert backlog.qsize() == backlog.maxsize == 2
        raise BrokenPipeError

    handler.write_event = disconnect
    handler.dictation_events("dictation")
    watch.reader.join(3)
    assert not watch.reader.is_alive()
    assert watch.closed.is_set()


def send(door, method, path, body=None, extra=None, read=True, *, timeout_seconds=30):
    conn = http.client.HTTPConnection("127.0.0.1", door.port, timeout=timeout_seconds)
    given = {"Host": f"127.0.0.1:{door.port}", **(extra or {})}
    data = None
    if body is not None:
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        given.setdefault("Content-Type", "application/json")
    conn.request(method, path, body=data, headers=given)
    reply = conn.getresponse()
    if not read:
        return conn, reply
    text = reply.read()
    conn.close()
    return reply, text


def paired(door, method, path, body=None, extra=None, **kwargs):
    cookie = door.guard.sign_in(guard_module.sign_in_code(door.guard.token())).cookie
    return send(door, method, path, body, {"Cookie": door.guard.set_cookie(cookie), **(extra or {})}, **kwargs)


def test_relay_borrows_exclusively_reauthenticates_and_reconnects(door, paths, tmp_path):
    with server_process(paths, tmp_path, []):
        door.authorize()
        first, = door.pool.sockets
        denied = door.connection()
        denied._token = "stale"
        with pytest.raises(client_connection.AuthorizationRefused):
            denied.call({"message": "server/hello"})
        assert first.fileno() == -1
        door.authorize()
        second, = door.pool.sockets
        second.shutdown(socket.SHUT_RDWR)
        door.authorize()
        assert second.fileno() == -1

        def request(index):
            if index % 2:
                return door.connection().call({"message": "session/list"})["sessions"] == []
            door.authorize()
            return bool(door.connection().call({"message": "server/hello"})["modes"])

        with ThreadPoolExecutor(max_workers=12) as clients:
            assert all(clients.map(request, range(60)))
        assert 1 <= len(door.pool.sockets) == len(door.pool.idle) <= door.pool.limit
    with server_process(paths, tmp_path, []):
        door.authorize()
        assert request(1)


def test_one_message_goes_whole_to_the_server_its_reply_as_it_came(
        door, paths, tmp_path):
    with server_process(paths, tmp_path, []):
        reply, text = paired(door, "POST", "/api/request",
                           {"message": "server/hello"})
        hello = json.loads(text)
        assert reply.status == 200 and hello["ok"] and hello["modes"]
        reply, text = paired(door, "POST", "/api/request",
                           {"message": "session/rename", "id": "r-1",
                            "session": "none-such", "title": "x"})
        assert reply.status == 200 and json.loads(text)["ok"] is False
        # A watch goes through the stream; a name the protocol lacks nowhere
        for body in ({"message": "session/watch", "session": "s"},
                     {"message": "session/list", "watch": True},
                     {"message": "rm -rf"}, ["server/hello"]):
            reply, _ = paired(door, "POST", "/api/request", body)
            assert reply.status == 400
    assert reply.getheader("Content-Security-Policy").startswith("default-src")


def test_the_door_turns_away_what_isnt_its_kind(door, paths, tmp_path):
    with server_process(paths, tmp_path, []):
        assert paired(door, "GET", "/mcp")[0].status == 404
        assert paired(door, "DELETE", "/mcp")[0].status == 404
        assert paired(door, "GET", "/nothing")[0].status == 404
        assert paired(door, "GET", "/ui/../server/peers.py")[0].status == 404
        reply, _ = paired(door, "POST", "/mcp", b"{}",
                        {"Content-Type": "text/plain"})
        assert reply.status == 404
        assert paired(door, "POST", "/api/request", b"{}", {"Content-Type": "text/plain"})[0].status == 415
        reply, _ = paired(door, "POST", "/api/request", b"x" * ((1 << 20) + 1))
        assert reply.status == 413
        # A refusal closes its connection: a body it didn't read isn't taken
        # for the next request
        assert reply.getheader("Connection") == "close"
        reply, _ = paired(door, "POST", "/mcp", {"jsonrpc": "2.0", "id": 1,
                                               "method": "ping"},
                        {"Origin": "https://evil.example"})
        assert reply.status == 403


def test_the_page_is_served_signed_in_and_signed_out(door, paths):
    paths.make()
    paths.app_token.write_text("page-token\n")
    reply, text = send(door, "GET", "/", extra={"Sec-Fetch-Site": "none",
                                                "Sec-Fetch-Mode": "navigate"})
    assert reply.status == 200 and b"/ui/app.js" in text
    code = guard_module.sign_in_code("page-token")
    reply, _ = send(door, "GET", f"/?sign_in={code}",
                    extra={"Sec-Fetch-Site": "none"})
    assert reply.status == 303 and reply.getheader("Location").startswith("/#pair=")
    cookie = reply.getheader("Set-Cookie").split(";")[0]
    reply, text = send(door, "GET", "/", extra={"Sec-Fetch-Site": "none",
                                                "Cookie": cookie})
    assert reply.status == 200 and b"/ui/app.js" in text
    reply, text = send(door, "GET", "/ui/app.js")
    assert reply.status == 200 and b"api/events" in text
    assert reply.getheader("Content-Type").startswith("text/javascript")


def read_events(reply, wanted, seconds=20):
    """(kind, data) of the stream's events until `wanted(kind, data)`."""
    found = []
    deadline = time.monotonic() + seconds
    kind = None
    while time.monotonic() < deadline:
        line = reply.fp.readline().decode()
        if not line:
            break
        if line.startswith("event: "):
            kind = line[7:].strip()
        elif line.startswith("data: "):
            data = json.loads(line[6:])
            found.append((kind, data))
            if wanted(kind, data):
                return found
    raise AssertionError(f"not seen; seen {[kind for kind, _ in found]}")


def test_a_new_session_stream_waits_for_an_asleep_server(
        door, paths, tmp_path, monkeypatch):
    from apps.http_door import door as door_module

    monkeypatch.setattr(door_module, "WAKE_LOOK_SECONDS", 0.05)
    launches = []
    door.ensure = lambda: launches.append(True)
    door.guard.make_token = door.ensure
    paths.app_token.write_text("page-token\n")
    cookie = door.guard.set_cookie(
        guard_module.derived("page-token", guard_module.COOKIE_PURPOSE),
    ).split(";", 1)[0]
    assert not paths.socket.exists()

    conn, reply = send(door, "GET", "/api/events", extra={"Cookie": cookie},
                       read=False, timeout_seconds=5)
    try:
        assert reply.status == 200
        assert reply.getheader("Content-Type") == "text/event-stream"
        assert read_events(reply, lambda kind, _: kind == "asleep") == [
            ("asleep", {"why": "no server"}),
        ]
        assert not launches and not paths.socket.exists()

        with server_process(paths, tmp_path, []):
            assert read_events(reply, lambda kind, _: kind == "list") == [
                ("awake", {"after": 0}), ("list", {"sessions": []}),
            ]
            assert not launches
    finally:
        reply.close()
        conn.close()


def test_active_request_wakes_every_sleeping_tab_without_waiting_for_poll(door, paths, tmp_path, monkeypatch):
    monkeypatch.setattr(door_module, "WAKE_LOOK_SECONDS", 120)
    paths.app_token.write_text("tab-token\n")
    cookie = door.guard.set_cookie(
        guard_module.derived("tab-token", guard_module.COOKIE_PURPOSE),
    ).split(";", 1)[0]
    with ExitStack() as opened:
        pages = []
        for _ in range(2):
            conn, reply = send(door, "GET", "/api/events", extra={"Cookie": cookie},
                               read=False, timeout_seconds=5)
            opened.callback(conn.close)
            opened.callback(reply.close)
            read_events(reply, lambda kind, _: kind == "asleep")
            pages.append(reply)
        with server_process(paths, tmp_path, []):
            with door.busy_lock:
                assert len(door.sleeping_streams) == 2
            door.authorize()
            for reply in pages:
                assert read_events(reply, lambda kind, _: kind == "list") == [
                    ("awake", {"after": 0}), ("list", {"sessions": []}),
                ]
            with door.busy_lock:
                assert not door.sleeping_streams


def test_concurrent_tab_wake_shares_launch_and_releases_a_failed_attempt(door, monkeypatch):
    # Hold the launch until every follower has actually joined it.
    joined = threading.Barrier(8)

    class Observed(door_module.Future):
        def result(self):
            if not self.done():
                joined.wait(timeout=5)
            return super().result()

    starts = []

    def start():
        starts.append(True)
        joined.wait(timeout=5)
        raise RuntimeError("server declined")

    monkeypatch.setattr(door_module, "Future", Observed)
    door._ensure = start
    with ThreadPoolExecutor(max_workers=8) as pool:
        attempts = [pool.submit(door.ensure) for _ in range(8)]
        for call in attempts:
            with pytest.raises(RuntimeError, match="server declined"):
                call.result(timeout=6)
    assert starts == [True]
    door._ensure = lambda: "ready"
    assert door.ensure() == "ready"


def test_renewing_a_desktop_pairing_never_starts_a_sleeping_engine(door, paths, monkeypatch):
    from apps.http_door import desktop

    paths.app_token.write_text("renew-while-idle\n", encoding="utf-8")
    opened = []
    monkeypatch.setattr(launcher, "ensure_door", lambda paths: opened.append(paths.home))
    monkeypatch.setattr(launcher, "ensure_server", lambda *a, **kw: pytest.fail("woke up"))
    monkeypatch.setattr(launcher, "web_url", lambda paths: f"http://zero.localhost:{door.port}")
    result = desktop.handle(paths, {"action": "recover"})
    code = result["url"].split("?sign_in=")[1]
    assert opened == [paths.home]
    assert door.guard.sign_in(code).key
    assert not paths.socket.exists()


def test_unpaired_session_stream_refuses_an_asleep_server(door, paths):
    assert not paths.socket.exists()
    reply, _ = send(door, "GET", "/api/events", timeout_seconds=2)
    assert reply.status == 401
    assert reply.getheader("Content-Type") == "application/json"


def test_session_stream_refuses_interrupted_authorization(door, paths):
    paths.make()
    paths.app_token.write_text("page-token\n")
    seen = []
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(str(paths.socket))
        listener.listen()
        listener.settimeout(2)

        def interrupt():
            with listener.accept()[0] as client, client.makefile() as stream:
                seen.append(json.loads(stream.readline()))

        authorizer = threading.Thread(target=interrupt, daemon=True)
        authorizer.start()
        try:
            reply, _ = paired(door, "GET", "/api/events", timeout_seconds=3)
            assert reply.status == 503
            assert reply.getheader("Content-Type") == "application/json"
        finally:
            authorizer.join(2)
    request, = seen
    assert request["message"] == "server/authorize"
    assert request["relayed"] and "relayed_for_pid" not in request


@pytest.mark.parametrize("legacy", [False, True])
def test_cold_door_and_browser_reconnect_during_update_before_waiting_writers(
    tmp_path, monkeypatch, legacy, lab_dir
):
    import home_update
    from apps.tui import config as tui_config
    from paths import Paths

    scripts = lab_dir / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    from protected_homes import fingerprint_home

    check_source = home_update.check_source
    selected_mode = "workspace"
    locked = threading.Event()
    release = threading.Event()
    saving = threading.Event()

    def pause_before_backup(*args):
        locked.set()
        assert release.wait(12)
        return check_source(*args)

    monkeypatch.setattr(home_update, "check_source", pause_before_backup)
    with TemporaryDirectory(prefix="zero-migration-race-", dir="/tmp") as folder:
        parent = Path(folder)
        paths = Paths(parent / "zero")
        sibling = Paths(parent / "sibling")
        paths.home.mkdir(mode=0o700)
        sibling.home.mkdir(mode=0o700)
        first_xdg, second_xdg = tmp_path / "xdg-first", tmp_path / "xdg-second"
        first_xdg.mkdir(mode=0o700)
        second_xdg.mkdir(mode=0o700)
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(first_xdg))
        monkeypatch.setenv("ZERO_HOME", str(paths.home))
        paths.app_token.write_text("migrator-token\n")
        with socket.create_server(("127.0.0.1", 0)) as port_holder:
            port = port_holder.getsockname()[1]
        config_path = paths.home / "config.toml"
        paths.projects.write_text('{"file_format":1,"projects":{}}')
        config_path.write_text(f'mode = "{selected_mode}"\n[http_door]\nport = {port}\n')
        if legacy:
            paths.run.mkdir()
            paths.lock.write_bytes(b"previous server lock\n" * 4500)
            legacy_before = paths.lock.stat()
        home_before = fingerprint_home(paths.home)
        parent_before = fingerprint_home(parent)
        parent_stat = parent.stat()
        processes = []
        started = []
        page = SimpleNamespace(port=port)

        def spawn(argv, **options):
            assert options["cwd"] == "/"
            process = subprocess.Popen(argv, **options)
            processes.append(process)
            return process

        def save_tui():
            saving.set()
            tui_config.save({"mouse": "off"}, config_path)

        def wake(target):
            return server_launcher.ensure_server(
                target, systemd=False, popen=spawn, report=started.append,
            )

        log = None
        with ThreadPoolExecutor(max_workers=3) as pool, ExitStack() as replies:
            update = pool.submit(home_update.update, paths.home)
            try:
                assert locked.wait(5)
                assert home_lock.active_slots(paths.home) == {home_lock.MAINTENANCE}
                monkeypatch.setenv("XDG_RUNTIME_DIR", str(second_xdg))
                command = [sys.executable, str(DOOR_SCRIPT), "serve", "--idle-seconds", "20"]
                assert launcher.ensure_door(paths, command=command, managed=False, popen=spawn)
                log = home_lock.http_door_log_path(paths.home)
                assert log.is_file() and not log.is_relative_to(parent)
                reply, _ = send(page, "GET", "/?sign_in=" + guard_module.sign_in_code("migrator-token"))
                assert reply.status == 303
                browser = {"Cookie": reply.getheader("Set-Cookie").split(";", 1)[0]}
                for reconnect in (False, True):
                    conn, stream = send(page, "GET", "/api/events", extra=browser,
                                        read=False, timeout_seconds=6)
                    with ExitStack() as probe:
                        probe.enter_context(closing(conn))
                        probe.enter_context(closing(stream))
                        assert stream.status == 200
                        assert stream.getheader("Content-Type") == "text/event-stream"
                        assert read_events(stream, lambda kind, _: kind == "asleep") == [
                            ("asleep", {"why": "no server"}),
                        ]
                        if reconnect:
                            replies.enter_context(probe.pop_all())

                force_stop = subprocess.run(
                    [sys.executable, "-I", str(ROOT / "apps/cli/main.py"), "server", "stop", "--force"],
                    capture_output=True, text=True, timeout=5,
                )
                assert force_stop.returncode == 0, force_stop.stderr
                assert "isn't running" in force_stop.stdout
                save = pool.submit(save_tui)
                server = pool.submit(wake, paths)
                assert saving.wait(5)
                wait_for(lambda: home_lock.START in home_lock.active_slots(paths.home))
                assert not save.done() and not server.done()
                assert fingerprint_home(parent) == parent_before
                assert parent.stat().st_mtime_ns == parent_stat.st_mtime_ns
                assert not paths.server_log.exists()
                if legacy:
                    with paths.lock.open("rb") as old_writer:
                        with pytest.raises(BlockingIOError):
                            fcntl.flock(old_writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    observed = paths.lock.stat()
                    assert (observed.st_ino, observed.st_mtime_ns) == (
                        legacy_before.st_ino, legacy_before.st_mtime_ns,
                    )
                else:
                    assert not paths.run.exists()
                sibling_reply = wake(sibling)
                assert server_launcher.hello(sibling)["pid"] == sibling_reply["pid"]
                assert fingerprint_home(paths.home) == home_before

                release.set()
                backup = update.result(timeout=10)
                save.result(timeout=10)
                woken = server.result(timeout=10)
                assert woken["pid"] != sibling_reply["pid"]
                assert woken["mode"] == selected_mode and "mode_choice_required" not in woken
                assert {item.name for item in backup.iterdir()} == {"config.toml", "projects.json"}
                assert (backup / "projects.json").read_bytes() == paths.projects.read_bytes()
                assert (backup / "config.toml").read_text() == f'mode = "{selected_mode}"\n[http_door]\nport = {port}\n'
                saved = tomllib.loads(config_path.read_text())
                assert saved["mode"] == selected_mode
                assert saved["tui"]["mouse"] == "off"
                if legacy:
                    assert paths.lock.stat().st_ino == legacy_before.st_ino
                assert read_events(stream, lambda kind, _: kind == "list") == [
                    ("awake", {"after": 0}), ("list", {"sessions": []}),
                ]
                assert len(started) == 2
            finally:
                release.set()
                replies.close()
                for process in reversed(processes):
                    if process.poll() is None:
                        process.terminate()
                        try:
                            process.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.wait(timeout=5)
                if log is not None:
                    log.unlink(missing_ok=True)


def test_an_open_page_doesnt_keep_the_server_up_and_wakes_with_it(
        door, paths, tmp_path, monkeypatch):
    from apps.http_door import door as door_module

    monkeypatch.setattr(door_module, "WAKE_LOOK_SECONDS", 0.2)
    with server_process(paths, tmp_path, [], idle_minutes=0.05) as process:
        conn, reply = paired(door, "GET", "/api/events", read=False)
        assert reply.status == 200
        read_events(reply, lambda kind, data: kind == "list")
        # The page's watch doesn't hold it: it leaves idle, the page hears
        found = read_events(reply, lambda kind, data: kind == "asleep")
        assert found[-1][1]["why"] == "idle"
        process.wait(10)
    # Any client's request starts a server again: the page hears it
    with server_process(paths, tmp_path, []):
        read_events(reply, lambda kind, data: kind == "awake")
        read_events(reply, lambda kind, data: kind == "list")
    conn.close()


def test_a_session_streams_to_the_page_after_its_seq(door, paths, tmp_path):
    with server_process(paths, tmp_path, [{"content": "hello there"}]):
        reply, text = paired(door, "POST", "/api/request", {
            "message": "session/send", "id": "send-1", "text": "hi",
            "workspace": str(tmp_path / "work"), "source": "web"})
        sid = json.loads(text)["session"]
        conn, reply = paired(door, "GET", f"/api/events?session={sid}&after=0",
                           read=False)
        found = read_events(reply, lambda kind, data: kind == "session" and (
            data.get("record", {}).get("entry", {}).get("type") == "sessions/turn_end"))
        records = [data["record"] for kind, data in found
                   if kind == "session" and "record" in data]
        types = [r["entry"]["type"] for r in records]
        assert [t for t in types if t in (
            "chat/user_message", "chat/assistant_reply", "sessions/turn_end"
        )] == ["chat/user_message", "chat/assistant_reply", "sessions/turn_end"]
        conn.close()
        # Sent twice, it ran once
        again = json.loads(paired(door, "POST", "/api/request", {
            "message": "session/send", "id": "send-1", "text": "hi",
            "workspace": str(tmp_path / "work"), "source": "web"})[1])
        assert again["session"] == sid


def test_a_session_the_server_refuses_is_let_go_and_the_list_goes_on(
        door, paths, tmp_path):
    with server_process(paths, tmp_path, []):
        conn, reply = paired(door, "GET", "/api/events?session=no-such&after=0",
                           read=False)
        found = read_events(reply, lambda kind, data: kind == "session"
                            and data.get("bye") == "refused")
        # Not taken for the server asleep, and the list still streams
        assert all(kind != "asleep" for kind, _ in found)
        paired(door, "POST", "/api/request", {
            "message": "session/send", "id": "send-2", "text": "hi",
            "workspace": str(tmp_path / "work"), "source": "web"})
        read_events(reply, lambda kind, data: kind == "list")
        conn.close()


@pytest.mark.parametrize("method, path, body, extra", CONTROL_REQUESTS)
def test_all_control_paths_refuse_unpaired_and_bearer_requests(door, paths, method, path, body, extra):
    paths.app_token.write_text("page-token")
    for credentials, expected in (({}, 401), ({"Authorization": "Bearer page-token"}, 403)):
        reply, _ = send(door, method, path, body, {**extra, **credentials})
        assert reply.status == expected
        assert reply.getheader("Content-Type") == "application/json"
    assert not paths.socket.exists()


def test_detached_server_refuses_its_reparented_command_on_both_doors(door, paths, tmp_path):
    helper = tmp_path / "check_control.py"
    helper.write_text("""
import http.client
import json
import os
import socket
import sys
import time
from pathlib import Path

socket_path, port, folder = sys.argv[1:4]
folder = Path(folder)
if os.fork():
    os._exit(0)
os.setsid()
if os.fork():
    os._exit(0)
(folder / "helper.pid").write_text(str(os.getpid()))
deadline = time.monotonic() + 4
while not (folder / "check").exists():
    if time.monotonic() >= deadline:
        raise SystemExit(1)
    time.sleep(0.01)
with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
    conn.settimeout(2)
    conn.connect(socket_path)
    request = {"message": "server/authorize", "protocol": int(sys.argv[4])}
    conn.sendall(json.dumps(request).encode() + bytes([10]))
    direct = json.loads(conn.makefile("rb").readline())

conn = http.client.HTTPConnection("127.0.0.1", int(port), timeout=2)
conn.request("POST", "/api/request", json.dumps({"message": "server/hello"}),
             {"Content-Type": "application/json"})
reply = conn.getresponse()
status = reply.status
reply.read()
conn.close()
output = folder / "unfinished.json"
output.write_text(json.dumps({"direct": direct, "http": status}))
output.rename(folder / "checked.json")
""")
    argv = [sys.executable, "-I", str(helper), str(paths.socket), str(door.port), str(tmp_path),
            str(version.PROTOCOL)]
    script = [{"tools": [("run_command", {"command": shlex.join(argv)})]}, {"content": "Checked."}]
    wrapper = []

    def spawn(args, **options):
        process = subprocess.Popen(args, **options)
        wrapper.append(process)
        return process

    try:
        hello = server_launcher.ensure_server(
            paths, command=scripted_server_command(tmp_path, script), popen=spawn,
            systemd=False, seconds=4, report=lambda text: None,
        )
        reaper, = wrapper
        assert parent(hello["pid"]) == reaper.pid
        client = client_connection.Connection(paths)
        assert client.call({"message": "server/authorize"})["ok"]
        assert paired(door, "POST", "/api/request", {"message": "server/hello"})[0].status == 200
        client.send("Check the detached server", mode="full", network="on")
        pid_file = tmp_path / "helper.pid"
        wait_for(lambda: pid_file.exists() and pid_file.stat().st_size, timeout=3)
        helper_pid = int(pid_file.read_text())
        wait_for(lambda: parent(helper_pid) == hello["pid"], timeout=2)
        # Check authorization independently of whether the command sees the socket.
        direct = client_connection.request(paths.socket, {
            "message": "server/authorize", "protocol": version.PROTOCOL,
            "relayed_for_pid": helper_pid,
        })
        assert direct == {"ok": False, "code": AUTHORIZATION_REFUSED, "error": COMMAND_REFUSED}
        (tmp_path / "check").touch()
        checked = tmp_path / "checked.json"
        wait_for(checked.exists, timeout=3)
        result = json.loads(checked.read_text())
        assert result["direct"] == direct
        assert result["http"] == 401
        wait_for(lambda: not Path(f"/proc/{helper_pid}").exists(), timeout=2)
        assert server_launcher.hello(paths)["pid"] == hello["pid"]
    finally:
        for process in wrapper:
            if process.poll() is None:
                process.terminate()
                process.wait(3)


def test_the_door_leaves_when_idle(paths):
    found = Door(paths, 0, idle_seconds=0.3, ensure=lambda: None)
    thread = threading.Thread(target=found.serve, daemon=True)
    started = time.monotonic()
    thread.start()
    thread.join(10)
    assert not thread.is_alive() and time.monotonic() - started < 5


def test_systemds_socket_is_taken_as_handed_over(paths, tmp_path):
    """The service gets the listening socket as fd 3 (LISTEN_FDS) and serves
    on it; the door leaves when idle and the socket stays open for the next."""
    code = (
        "import os, socket, sys; "
        f"sys.path.insert(0, {str(ROOT)!r}); "
        "listener = socket.create_server(('127.0.0.1', 0)); "
        "os.dup2(listener.fileno(), 3); "
        "os.environ.update(LISTEN_PID=str(os.getpid()), LISTEN_FDS='1'); "
        "from operating_system.linux.activation import handed_socket; "
        "handed = handed_socket(); "
        "print(handed.getsockname()[1] == listener.getsockname()[1], "
        "'LISTEN_FDS' in os.environ)"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True,
                          text=True, timeout=30)
    assert done.stdout.split() == ["True", "False"], done.stderr
    assert door_module_handed_nothing()


def test_activated_listener_and_pid_survive_a_generation_change():
    selected = f"""
import os, sys
sys.path.insert(0, {str(ROOT)!r})
from operating_system.linux.activation import handed_socket
with handed_socket() as listener:
    assert os.getpid() == int(sys.argv[1])
    assert listener.getsockname()[1] == int(sys.argv[2])
    assert "LISTEN_FDS" not in os.environ
"""
    activate = f"""
import os, socket, sys
sys.path.insert(0, {str(ROOT)!r})
from operating_system.linux.activation import handed_socket, reenter
listener = socket.create_server(("127.0.0.1", 0))
os.dup2(listener.fileno(), 3)
os.environ.update(LISTEN_PID=str(os.getpid()), LISTEN_FDS="1")
reenter(handed_socket(), [sys.executable, "-I", "-B", "-c", {selected!r},
                         str(os.getpid()), str(listener.getsockname()[1])])
"""
    subprocess.run([sys.executable, "-I", "-B", "-c", activate], check=True, timeout=15)


def door_module_handed_nothing():
    from operating_system.linux.activation import handed_socket

    # Another process's handover isn't this one's
    return handed_socket({"LISTEN_PID": "1", "LISTEN_FDS": "1"}) is None


def test_a_client_starts_the_door_when_nothing_answers(paths, tmp_path):
    port = socket.create_server(("127.0.0.1", 0))
    free = port.getsockname()[1]
    port.close()
    paths.make()
    (paths.home / "config.toml").write_text(f"[http_door]\nport = {free}\n")
    command = [sys.executable, str(DOOR_SCRIPT), "serve", "--idle-seconds", "2"]
    assert launcher.ensure_door(paths, command=command, managed=False) == (
        f"http://127.0.0.1:{free}")
    assert launcher.answers(paths)
    # A second client finds it, and starts none
    assert launcher.ensure_door(paths, command=["false"], managed=False)
    deadline = time.monotonic() + 15
    while launcher.knock(free, 0.2) and time.monotonic() < deadline:
        time.sleep(0.2)
    assert not launcher.knock(free, 0.2)
    log = paths.home / "logs" / "http-door.log"
    wait_for(lambda: log.exists() and "leaving" in log.read_text(encoding="utf-8"))
    assert "HTTP door on" in log.read_text(encoding="utf-8")


def test_another_program_on_the_port_is_said_so(paths):
    other = socket.create_server(("127.0.0.1", 0))
    paths.make()
    (paths.home / "config.toml").write_text(
        f"[http_door]\nport = {other.getsockname()[1]}\n")
    stop = threading.Event()

    def take():
        other.settimeout(0.2)
        while not stop.is_set():
            try:
                conn, _ = other.accept()
                conn.sendall(b"HTTP/1.0 200 OK\r\nServer: nginx\r\n\r\n")
                conn.close()
            except OSError:
                pass

    thread = threading.Thread(target=take, daemon=True)
    thread.start()
    try:
        with pytest.raises(launcher.NotRunning, match="another program"):
            launcher.ensure_door(paths, command=["false"], managed=False)
    finally:
        stop.set()
        thread.join(5)
        other.close()


# systemd's units


class Systemctl:
    """A stand-in for `systemctl --user`, its calls kept."""

    def __init__(self):
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append(argv[2:] if argv[:2] == ["systemctl", "--user"]
                          else argv)
        said = "active" if "is-active" in argv else ""
        return subprocess.CompletedProcess(argv, 0, stdout=said, stderr="")


def test_the_units_hold_the_port_and_run_the_door(paths, tmp_path,
                                                  monkeypatch):
    monkeypatch.setattr(services.shutil, "which", lambda name: name)
    run = Systemctl()
    folder = tmp_path / "units"
    ok, line = activation.install(paths, ["/opt/z ero/bin/zero", "http-door",
                                             "serve"], write_whole, folder, run)
    assert ok and paths.http_door_unit in line
    socket_text = (folder / f"{paths.http_door_unit}.socket").read_text()
    service_text = (folder / f"{paths.http_door_unit}.service").read_text()
    assert f"ListenStream=127.0.0.1:{paths.http_door_port}" in socket_text
    assert "Accept=no" in socket_text and "WantedBy=sockets.target" in socket_text
    assert "ExecStart='/opt/z ero/bin/zero' http-door serve" in service_text
    assert f"ZERO_HOME={paths.home}" in service_text
    assert ["daemon-reload"] in run.calls
    assert ["enable", "--now", f"{paths.http_door_unit}.socket"] in run.calls
    # Written again unchanged: no reload, the socket still enabled
    run.calls.clear()
    activation.install(paths, ["/opt/z ero/bin/zero", "http-door", "serve"],
                          write_whole, folder, run)
    assert ["daemon-reload"] not in run.calls
    assert ["try-restart", f"{paths.http_door_unit}.service"] in run.calls
    assert activation.held(paths, run)
    ok, line = activation.uninstall(paths, folder, run)
    assert ok and not list(folder.iterdir())
    assert ["disable", "--now", f"{paths.http_door_unit}.socket"] in run.calls



def test_uninstall_checks_unit_ownership_and_propagates_service_failures(paths, tmp_path, monkeypatch):
    monkeypatch.setattr(services.shutil, "which", lambda name: name)
    folder = tmp_path / "units"
    assert activation.install(paths, ["zero"], write_whole, folder, Systemctl())[0]
    unit = folder / f"{paths.http_door_unit}.service"
    saved = unit.read_bytes()
    unit.write_text("another service")
    run = Systemctl()
    assert not activation.uninstall(paths, folder, run)[0]
    assert not run.calls and unit.read_text() == "another service"
    unit.write_bytes(saved)

    def broken(argv, **options):
        if "disable" in argv:
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="busy")
        return run(argv, **options)

    ok, message = activation.uninstall(paths, folder, broken)
    assert not ok and "busy" in message and len(list(folder.iterdir())) == 2
    monkeypatch.setattr(door_units, "usual_home", lambda: paths.home)

    def refused(argv, *, check, timeout):
        assert check and argv[-1] == "uninstall"
        raise subprocess.CalledProcessError(1, argv)

    with pytest.raises(OSError, match="HTTP door units"):
        door_units.keep("uninstall", run=refused)


def test_a_failed_door_restart_is_reported(paths, tmp_path, monkeypatch):
    monkeypatch.setattr(services.shutil, "which", lambda name: name)
    successful = Systemctl()

    def run(argv, **kwargs):
        if "try-restart" in argv:
            return subprocess.CompletedProcess(argv, 1, stdout="",
                                               stderr="restart failed")
        return successful(argv, **kwargs)

    ok, line = activation.install(paths, ["zero"], write_whole, tmp_path / "units", run)
    assert not ok
    assert "restart failed" in line
    assert paths.http_door_unit in line

def test_a_percent_in_a_path_is_no_specifier(paths):
    texts = activation.texts(paths, ["/opt/100%/zero", "http-door", "serve"])
    service = texts[f"{paths.http_door_unit}.service"]
    assert "/opt/100%%/zero" in service


def test_no_systemd_no_units(paths, tmp_path, monkeypatch):
    monkeypatch.setattr(services.shutil, "which", lambda name: None)
    ok, line = activation.install(paths, ["zero"], write_whole, tmp_path / "units")
    assert not ok and "no user systemd" in line
    assert not (tmp_path / "units").exists()


def test_an_install_keeps_the_units_of_the_usual_home_only(paths):
    ran = []
    # The test's home is not the usual one: the user's systemd untouched
    assert door_units.keep("install", run=lambda *a, **k: ran.append(a)) is False
    assert ran == []


def test_the_usual_homes_install_runs_the_releases_own_door(paths, monkeypatch):
    # The home is the usual one: the release's zero puts the units in place
    monkeypatch.setattr(door_units, "usual_home", lambda: paths.home)
    ran = []
    command = Path("/opt/zero/launcher/zero")
    assert door_units.keep("install", command,
                           run=lambda argv, **k: ran.append(argv)) is True
    assert door_units.keep("uninstall",
                           run=lambda argv, **k: ran.append(argv)) is True
    assert ran[0] == [str(command), "http-door", "install"]
    assert ran[1][-2:] == [str(door_units.HTTP_DOOR_SCRIPT), "uninstall"]


def test_the_installed_door_runs_through_the_stable_dispatcher(tmp_path):
    install = tmp_path / "share" / "zero"
    release = install / "versions" / "9.9"
    code = release / "zero"
    code.mkdir(parents=True)
    (release / "release.json").write_text('{"version": "9.9"}')
    (code / "CHANGELOG.md").write_text("## 9.9\n")
    command = launcher.door_command(code)
    assert command == [str(install / "launcher" / "zero"), "http-door",
                       "serve"]


# The command line


def test_zero_help_tells_another_agent_how_to_connect(paths, capsys):
    from apps.cli import main as zero

    with pytest.raises(SystemExit):
        zero.main(["--help"])
    said = capsys.readouterr().out
    assert "Connect another agent: zero connect" in said
    assert "/mcp" not in said and "systemctl" not in said


def test_zero_web_and_http_door_exec_the_doors_own_entry(monkeypatch):
    from apps.cli import main as zero

    run = []
    monkeypatch.setattr("os.execv", lambda path, argv: run.append(argv))
    zero.main(["web"])
    zero.main(["http-door", "serve", "--idle-seconds", "5"])
    zero.main(["http-door", "status"])
    prefix = [sys.executable, "-I", "-B", "-X", "utf8", str(zero.HTTP_DOOR_SCRIPT)]
    assert run == [[*prefix, "web"], [*prefix, "serve", "--idle-seconds", "5.0"],
                   [*prefix, "status"]]


def test_the_door_entry_runs_as_a_script(paths):
    done = subprocess.run([sys.executable, str(DOOR_SCRIPT), "status"],
                          cwd="/", capture_output=True, text=True, timeout=30)
    assert "Traceback" not in done.stderr, done.stderr
    assert str(paths.http_door_port) in done.stdout
    assert "/mcp" not in done.stdout


def test_each_home_has_its_own_port(paths, tmp_path, monkeypatch):
    import paths as home_paths

    monkeypatch.setenv("HOME", str(tmp_path))
    assert home_paths.http_door_port(tmp_path / ".zero") == 4747
    other = home_paths.http_door_port(tmp_path / "elsewhere")
    assert 4748 <= other < 4748 + home_paths.HTTP_DOOR_PORTS_OTHER
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "elsewhere" / "config.toml").write_text(
        "[http_door]\nport = 9123\n")
    assert home_paths.http_door_port(tmp_path / "elsewhere") == 9123


def test_browser_pairing_survives_cookie_loss_and_door_restart(door, paths):
    paths.make()
    paths.app_token.write_text("pairing-token\n")
    key = door.guard.sign_in(guard_module.sign_in_code("pairing-token")).key
    assert key != "pairing-token"
    origin = f"http://127.0.0.1:{door.port}"
    reply, _ = send(door, "POST", "/api/browser", {"key": key},
                    {"Origin": origin})
    assert reply.status == 204
    cookie = reply.getheader("Set-Cookie").split(";")[0]
    restarted = Guard(door.port, paths.app_token)
    assert restarted.restore_browser(key)
    signed_in = headers(Host=f"127.0.0.1:{door.port}", Cookie=cookie)
    restarted.authorize(signed_in)
    # Pairing does not depend on a timestamp, and is revoked with the token.
    paths.app_token.write_text("replacement-token\n")
    with pytest.raises(Refused):
        restarted.restore_browser(key)
    with pytest.raises(Refused):
        restarted.authorize(signed_in)


def test_browser_pairing_rejects_other_origins_and_wrong_keys(door, paths):
    paths.make()
    paths.app_token.write_text("pairing-token\n")
    key = door.guard.sign_in(guard_module.sign_in_code("pairing-token")).key
    for origin in ("https://elsewhere.example", "null"):
        reply, _ = send(door, "POST", "/api/browser", {"key": key},
                        {"Origin": origin})
        assert reply.status == 403
    reply, _ = send(door, "POST", "/api/browser", {"key": "wrong"},
                    {"Origin": f"http://127.0.0.1:{door.port}"})
    assert reply.status == 401
    reply, _ = send(door, "POST", "/api/request",
                    {"message": "server/hello"},
                    {"Origin": f"http://127.0.0.1:{door.port}"})
    assert reply.status == 401


def test_clean_address_has_no_port_and_still_checks_the_origin(tmp_path):
    guard = Guard(80, token_file(tmp_path))
    guard.place(headers(Host="zero.localhost"))
    guard.place(headers(Host="zero.localhost", Origin="http://zero.localhost"))
    with pytest.raises(Refused):
        guard.place(headers(Host="zero.localhost",
                            Origin="http://zero.localhost:4747"))


def test_clean_address_units_never_run_the_door_as_root(paths, tmp_path):
    files = activation.clean_address_texts(paths, ["/example/zero",
                                                    "http-door", "serve"])
    socket_text = files["zero-web.socket"]
    service = files["zero-web.service"]
    assert "ListenStream=127.0.0.1:80" in socket_text
    assert f"User={os.getuid()}" in service
    assert "WantedBy=" not in service
    lines = activation.export_clean_address(paths, launcher.door_command(), write_whole, tmp_path / "units")
    assert any("disable --now zero-web.socket" in line for line in lines)
    assert not activation.clean_address_installed(paths, launcher.door_command(), tmp_path / "missing")


def test_internal_notes_and_background_notices_keep_their_authorship():
    from server import replies

    note = build_record(1, "note", fields={
        "kind": "context_size", "text": "model context",
    })
    assert replies.record(note)["audience"] == "model"
    assert note.entry.get("audience") is None
    job = build_record(2, "user", fields={
        "source": "job", "text": "finished", "steer": True,
    })
    shown = replies.record(job)
    assert shown["entry"]["type"] == "sessions/notice"
    assert shown["notice_source"] == "a background job"
    user = build_record(3, "user", fields={"text": "hi"})
    user_shown = replies.record(user)
    assert user_shown["entry"]["type"] == "chat/user_message"
    assert "notice_source" not in user_shown


def test_model_and_mode_switches_are_not_conversation_messages():
    from server import replies

    for seq, (kind, fields) in enumerate((
        ("switch", {"from": {"model": "first"}, "to": {"model": "second"}}),
        ("note", {"kind": "switch", "text": "model-facing prose",
                  "from": {"mode": "workspace"}, "to": {"mode": "readOnly"}}),
    ), 1):
        record = build_record(seq, kind, fields=fields)
        assert replies.record(record)["audience"] == "model"
        assert record.entry.get("audience") is None

@pytest.mark.parametrize("clean", [False, True])
def test_web_opens_the_selected_door_with_a_single_use_code(paths, clean, monkeypatch, tmp_path):
    from apps.http_door import main
    from urllib.parse import parse_qs, urlsplit

    selected = []
    opened = []
    monkeypatch.setattr(activation, "clean_address_installed",
                        lambda home, command: selected.append((home, command)) or clean)
    with server_process(paths, tmp_path, []):
        door = Door(paths, 0, ensure=lambda: None)
        thread = threading.Thread(target=door.serve, daemon=True)
        thread.start()
        try:
            monkeypatch.setattr(launcher, "ensure_door", lambda home: launcher.url(home))
            launch = {"workspace": str(tmp_path / "project & notes"), "view": "new"}
            assert main.web(paths, lambda link: opened.append(link) or True, launch) == 0
            assert selected and all(pair == (paths, launcher.door_command()) for pair in selected)
            link, = opened
            url = urlsplit(link)
            assert url.hostname == "zero.localhost" and url.port == (None if clean else paths.http_door_port)
            fields = parse_qs(url.query)
            code, = fields.pop("sign_in")
            assert fields == {key: [value] for key, value in launch.items()}
            assert code and client_connection.read_token(paths.app_token) not in link
            assert door.guard.sign_in(code)
            with pytest.raises(Refused, match="was used"):
                door.guard.sign_in(code)
        finally:
            door.stop()
            thread.join(10)


def test_link_redemption_survives_restart_and_uses_one_generation(tmp_path, monkeypatch):
    path = token_file(tmp_path)
    now = time.time()
    code = guard_module.sign_in_code("the-token", now=now)
    first = Guard(4747, path)
    reads = iter(["the-token", "next"])
    monkeypatch.setattr(first, "token", lambda: next(reads))
    cookie, key = first.sign_in(code, now=now)
    assert next(reads) == "next"
    restarted = Guard(4747, path)
    with pytest.raises(Refused, match="used"):
        restarted.sign_in(code, now=now)
    assert code.split(".")[-1] not in first.redeemed.read_text(encoding="utf-8")
    reads = iter(["the-token", "next"])
    monkeypatch.setattr(restarted, "token", lambda: next(reads))
    assert restarted.restore_browser(key) == cookie
    assert next(reads) == "next"
    later = now + guard_module.SIGN_IN_SECONDS + 1
    first = Guard(4747, path)
    first.sign_in(guard_module.sign_in_code("the-token", now=later), now=later)
    assert len(json.loads(first.redeemed.read_text(encoding="utf-8"))) == 1


@pytest.mark.parametrize("lengths", [("-1",), ("1", "1"), ("1,2",), ("+2",), ("",),
                                     ("1_0",), ("123" * 100,), ("oops",)])
@pytest.mark.parametrize("path", ["/api/browser", "/api/attachments", "/api/dictation"])
def test_invalid_request_length_is_refused_before_read(control_handler, lengths, path):
    handler = control_handler
    handler.command, handler.path = "POST", path
    for value in lengths:
        handler.headers.add_header("Content-Length", value)
    refused = []
    handler.refuse = lambda status, why: refused.append((status, why))
    handler.route("POST")
    assert refused == [(400, "Expected one decimal Content-Length")]


def test_upload_accepts_only_one_framing(control_handler):
    handler = control_handler
    handler.headers["Transfer-Encoding"] = "chunked"
    assert handler.content_length("POST", "/api/attachments") is None
    handler.headers["Content-Length"] = "3"
    with pytest.raises(Refused):
        handler.content_length("POST", "/api/attachments")


def test_leaving_a_silent_event_source_releases_the_session_watch_before_the_next_write():
    class Silent(EventWatch):
        def __iter__(self):
            started.set()
            assert self.closed.wait(timeout=3)
            yield from ()

    started = threading.Event()
    watches = [Silent([]), Silent([])]
    opened = iter(watches)
    handler = SimpleNamespace(
        server=SimpleNamespace(connection=lambda *, wake: SimpleNamespace(stream=lambda payload: next(opened))),
        write_event=lambda *args: pytest.fail("unexpected SSE frame"),
        write_ping=lambda: pytest.fail("disconnect waited for the keepalive"),
    )
    stream = door_module.Stream(handler, "first", 0)
    reader, page = socket.socketpair()
    with reader, page, ThreadPoolExecutor(max_workers=2) as threads:
        watching = threads.submit(stream.run)
        observing = threads.submit(stream.watch_disconnect, reader)
        assert started.wait(1)
        page.close()
        observing.result(timeout=1)
        watching.result(timeout=1)
    assert all(watch.closed.is_set() for watch in watches)
