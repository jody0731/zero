"""Authentication stays on the original HTTP request and WebSocket handshake."""

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
import socket
from threading import Event, Thread

import httpx2
import openai
import pytest

import paths
from components.model import connect, servers
from components.model import directory
from components.model.apis import APIS, google_interactions
from components.model.apis.stt import STTError
from components.model.apis.stt_live import GoogleLiveSTT, OpenAILiveSTT

KEY = "synthetic-redirect-key"


@contextmanager
def recipient(status, location=None):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            requests.append({name.lower(): value for name, value in self.headers.items()})
            self.send_response(status)
            if location is not None:
                self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_POST = do_GET

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as http:
        thread = Thread(target=http.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{http.server_port}", requests
        finally:
            http.shutdown()
            thread.join(5)


def google_routes(base):
    paths.models_file().write_text(
        f'[speech]\nurl = "{base}/v1beta"\nstt_api = "google_audio"\n'
        'stt_model = "fixture"\n'
        'search_api = "google_search"\nsearch_model = "fixture"\n'
    )
    connect.set_key("speech", KEY)


@pytest.mark.parametrize("status", [302, 307])
def test_loopback_http_directory_and_utility_redirects_never_reach_the_recipient(status):
    with recipient(403) as (sink, leaked):
        with recipient(status, sink + "/other") as (origin, received):
            google_routes(origin)
            with pytest.raises(google_interactions.ModelHTTPError) as error:
                directory.rows(origin + "/v1", KEY, APIS["responses"])
            assert error.value.status_code == status
            service = servers.utility_services("search")["speech"]
            with pytest.raises(google_interactions.SearchError, match=f"HTTP {status}"):
                service.api.search(service, "fixture", 1, 2, None, lambda: None)
    assert received[0]["authorization"] == f"Bearer {KEY}"
    assert received[1]["x-goog-api-key"] == KEY
    assert leaked == []


@pytest.mark.parametrize("status", [302, 307])
def test_loopback_live_stt_redirect_never_reaches_the_recipient(status):
    with recipient(403) as (sink, leaked):
        with recipient(status, sink.replace("http:", "ws:") + "/other") as (origin, received):
            google_routes(origin)
            service = servers.utility_services("stt")["speech"]
            with pytest.raises(STTError, match=f"HTTP {status}.*redirected"):
                GoogleLiveSTT(service, open_timeout=2).connect()
    assert received[0]["x-goog-api-key"] == KEY
    assert leaked == []


@pytest.mark.parametrize("status", [302, 307])
@pytest.mark.parametrize("api", ["chat_completions", "responses", "google_interactions"])
def test_http_clients_stop_at_the_first_origin_with_an_offline_transport(monkeypatch, api, status):
    calls = []

    def respond(request):
        calls.append((request.url.host, request.headers))
        if request.url.host != "origin.example.test":
            pytest.fail("redirected to the second origin")
        return httpx2.Response(status, headers={"Location": "http://sink.example.test/elsewhere"})

    class FixtureClient(httpx2.Client):
        def __init__(self, *args, **kwargs):
            assert kwargs["follow_redirects"] is False
            super().__init__(*args, **kwargs, transport=httpx2.MockTransport(respond))

    monkeypatch.setattr(httpx2, "Client", FixtureClient)
    with pytest.raises((openai.APIStatusError, google_interactions.ModelHTTPError)):
        directory.rows("http://origin.example.test/v1", KEY, APIS[api])
    _, headers = calls[0]
    if api == "google_interactions":
        assert headers["x-goog-api-key"] == KEY
    else:
        assert headers["authorization"] == f"Bearer {KEY}"
    assert len(calls) == 1


class RedirectSocket:
    """A local redirect peer for the real WebSocket handshake and its parser."""

    family = socket.AF_UNIX

    def __init__(self, status, protocol_version):
        self.response = (
            f"{protocol_version} {status} Redirect\r\n"
            "Location: ws://sink.example.test/elsewhere\r\n"
            "Content-Length: 0\r\n\r\n"
        ).encode()
        self.request = b""
        self.sent = Event()
        self.read_fd, self.write_fd = os.pipe()

    def fileno(self):
        return self.read_fd

    def settimeout(self, value):
        pass

    def sendall(self, data):
        self.request += data
        self.sent.set()
        os.write(self.write_fd, b"x")

    def recv(self, size):
        assert self.sent.wait(2)
        part, self.response = self.response[:size], self.response[size:]
        return part

    def shutdown(self, how):
        pass

    def close(self):
        self.sent.set()
        for name in ("read_fd", "write_fd"):
            if (fd := getattr(self, name)) >= 0:
                setattr(self, name, -1)
                os.close(fd)


@pytest.mark.parametrize("status,protocol_version,diagnostic", [
    (302, "HTTP/1.1", "HTTP 302.*redirected"),
    (307, "HTTP/1.1", "HTTP 307.*redirected"),
    (302, "HTTP/1.0", r"valid HTTP/1\.1 handshake"),
])
@pytest.mark.parametrize("adapter,auth_header", [
    (GoogleLiveSTT, f"x-goog-api-key: {KEY}"),
    (OpenAILiveSTT, f"Authorization: Bearer {KEY}"),
])
def test_real_websocket_handshake_refuses_redirect_on_the_original_connection(
    monkeypatch, status, protocol_version, diagnostic, adapter, auth_header,
):
    original = "origin.example.test"
    monkeypatch.setenv("NO_PROXY", "*")
    sockets = []

    def connect_socket(address, **options):
        assert address[0] == original
        sock = RedirectSocket(status, protocol_version)
        sockets.append(sock)
        return sock

    monkeypatch.setattr(socket, "create_connection", connect_socket)
    if adapter is GoogleLiveSTT:
        google_routes(f"http://{original}")
    else:
        paths.models_file().write_text(
            f'[speech]\nurl = "http://{original}/v1"\nstt_api = "openai_audio"\nstt_model = "fixture"\n'
        )
        connect.set_key("speech", KEY)
    service = servers.utility_services("stt")["speech"]
    with pytest.raises(STTError, match=diagnostic):
        adapter(service, open_timeout=2).connect()
    assert len(sockets) == 1
    assert auth_header.lower().encode() in sockets[0].request.lower()
