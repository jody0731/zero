"""The local browser's HTTP door.

    GET  /                 the web UI's page (signed in; /?sign_in=CODE signs in)
    GET  /ui/NAME          its files (apps/web_ui/)
    POST /api/request      one of the protocol's messages, whole; the server's
                           reply as it came
    GET  /api/events       the page's one stream (Server-Sent Events): the
                           session list, and one session's events after a seq

Every request passes the guard first (guard.py). Active requests start
ZERO's server if none answers. The page's watches are sent with
keeps_server_up false. A page that connects while the server is asleep or
stays open through its idle exit hears `asleep`. The door looks now and
then for a server again and sends `awake` when one answers.

The system holds the door's port: systemd's socket unit hands the listening
socket over at the first knock (LISTEN_FDS); else the door binds it itself.
The door leaves after its idle seconds with no request in flight
and no open page stream. Systemd starts it again at the next request.
"""

import base64
from concurrent.futures import Future
import json
import queue
import re
import secrets
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlencode, urlsplit

from apps.http_door.guard import Guard, Refused
from client import launcher
from client.connection import (
    AuthorizationRefused, Connection, NoAnswer, NotRunning, ProtocolError, RelayPool, ServerAsleep,
)
from operating_system.terminal import launch_host
from protocol import version
from protocol.messages import MESSAGES, request as build

# The web UI's files, served as they are
WEB_UI = Path(__file__).resolve().parents[1] / "web_ui"
COMPONENTS_ROOT = Path(__file__).resolve().parents[2]
FILE_TYPES = {".html": "text/html; charset=utf-8",
              ".css": "text/css; charset=utf-8",
              ".js": "text/javascript; charset=utf-8",
              ".svg": "image/svg+xml"}
COMPONENT_FILE_TYPES = {".css": "text/css; charset=utf-8",
                        ".js": "text/javascript; charset=utf-8",
                        ".svg": "image/svg+xml"}
# Minutes with nothing to do before the door leaves (the server's own
# default idle time)
IDLE_SECONDS = 300
# How often the door looks whether to leave
IDLE_LOOK_SECONDS = 1.0
# The largest request body taken (the server's own cap)
MAX_BODY = 1 << 20
# Streaming attachment relay chunk size (fits MAX_BODY after base64 encoding)
ATTACHMENT_CHUNK_BYTES = 512 * 1024
# Strict allowlist of media types safe to display inline in a browser.
SAFE_INLINE_EXACT = frozenset({
    "image/png", "image/jpeg", "image/webp", "image/gif", "application/pdf",
})
SAFE_INLINE_PREFIXES = ("audio/", "video/")
ATTACHMENT_CSP = "sandbox; default-src 'none'"
SVG_MEDIA_TYPE = "image/svg+xml"
SVG_HEADER_BYTES = 65_536
RANGE_RE = re.compile(r"^(\d*)-(\d*)$")
# A stream's keepalive, under every client's idle read timeout
PING_SECONDS = 15
SSE_QUEUE_MAX = 256
# While the server is asleep, how often an open page's stream looks for one
WAKE_LOOK_SECONDS = 2.0
# What every response carries: the page loads only its own files, runs no
# inline script, is framed by no one, and sends no referrer
SECURITY_HEADERS = (
    ("Content-Security-Policy",
     "default-src 'self'; script-src 'self'; style-src 'self'; "
     "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; "
     "base-uri 'none'; form-action 'self'"),
    ("X-Content-Type-Options", "nosniff"),
    ("Referrer-Policy", "no-referrer"),
    ("Cross-Origin-Resource-Policy", "same-origin"),
)
# Systemd's socket handover: the first socket passed is fd 3
# Names in the session list a source takes
WEB_SOURCE = "web"
CONTROL_PATHS = frozenset({
    "/api/request", "/api/events", "/api/attachments", "/api/dictation",
    "/api/speech", "/api/terminals",
})
CONTROL_PREFIXES = ("/api/attachments/", "/api/dictation/")

_MIME_TOKEN_RE = re.compile(
    r"^[a-z0-9!#$%&'*+\-.^_`|~]{1,127}/[a-z0-9!#$%&'*+\-.^_`|~]{1,127}$"
)


def sanitize_media_type(value, *, default="application/octet-stream"):
    """Validate strict RFC MIME type/subtype syntax; reject CR/LF and controls."""
    if not isinstance(value, str) or not value:
        return default
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        return default
    essence = value.split(";", 1)[0].strip().lower()
    if not essence or _MIME_TOKEN_RE.fullmatch(essence) is None:
        return default
    return essence


def is_safe_inline_media(media_type):
    """True only for explicitly allowlisted browser-safe inline media types."""
    clean = (media_type or "").split(";")[0].strip().lower()
    if clean in SAFE_INLINE_EXACT:
        return True
    return any(clean.startswith(prefix) for prefix in SAFE_INLINE_PREFIXES)


# Keep the prolog check aligned with attachment metadata at ingest.
def _doctype_end(text, start):
    brackets = 0
    while start < len(text):
        char = text[start]
        if char in "\"'":
            marker, start = char, start + 1
        elif text.startswith("<!--", start):
            marker, start = "-->", start + 4
        elif text.startswith("<?", start):
            marker, start = "?>", start + 2
        else:
            if char == "[":
                brackets += 1
            elif char == "]" and brackets:
                brackets -= 1
            elif char == ">" and brackets == 0:
                return start + 1
            start += 1
            continue
        end = text.find(marker, start)
        if end == -1:
            break
        start = end + len(marker)
    return len(text)


def _has_svg_header(head):
    at_limit = len(head) >= SVG_HEADER_BYTES
    head = head[:SVG_HEADER_BYTES]
    encoding = "utf-16" if head.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
    text = head.decode(encoding, "replace")
    index = 0
    while index < len(text):
        if text[index].isspace():
            index += 1
            continue
        if text.startswith("<?", index):
            marker, start = "?>", index + 2
        elif text.startswith("<!--", index):
            marker, start = "-->", index + 4
        elif text[index:index + 9].upper() == "<!DOCTYPE":
            index = _doctype_end(text, index + 9)
            continue
        else:
            if text[index] != "<":
                return False
            end = index + 1
            while end < len(text) and not (
                text[end].isspace() or text[end] in "/>"
            ):
                end += 1
            if end == len(text):
                break
            prefix, colon, name = text[index + 1:end].rpartition(":")
            return name.lower() == "svg" and (
                not colon or (bool(prefix) and ":" not in prefix)
            )
        end = text.find(marker, start)
        if end == -1:
            break
        index = end + len(marker)
    # An unresolved prefix may hide an SVG root beyond the scan limit.
    return at_limit


def _attachment_media_type(meta, connection, attachment_id, session):
    """Check the authorized file prefix before serving a stored inline type."""
    name = meta.get("name") or ""
    if name.lower().endswith(".svg"):
        return SVG_MEDIA_TYPE
    media_type = sanitize_media_type(meta.get("media_type"))
    if media_type == SVG_MEDIA_TYPE or not meta.get("size_bytes"):
        return media_type
    head, _, _ = connection.read_attachment_chunk(
        attachment_id, session=session, length=SVG_HEADER_BYTES,
    )
    if _has_svg_header(head):
        return SVG_MEDIA_TYPE
    return media_type


def content_disposition(name, *, inline):
    """Build a safe Content-Disposition header with ASCII + RFC 5987 filename."""
    raw = (name or "file").replace("\\", "/").rsplit("/", 1)[-1]
    clean = "".join(ch for ch in raw if ord(ch) >= 32 and ord(ch) != 127) or "file"
    ascii_name = "".join(
        ch if 32 <= ord(ch) < 127 and ch not in ('"', "\\", ";") else "_"
        for ch in clean
    ) or "file"
    kind = "inline" if inline else "attachment"
    encoded = quote(clean, safe="")
    return f'{kind}; filename="{ascii_name}"; filename*=UTF-8\'\'{encoded}'


def parse_byte_range(header_value, total_size):
    """Parse one HTTP byte Range header into `(start, end)` inclusive, or None.

    Returns `None` for non-bytes units or comma-separated multi-range headers
    (serving 200 OK full representation per RFC 9110), and `"invalid"` for
    malformed or unsatisfiable single byte ranges (serving 416).
    """
    if not header_value:
        return None
    spec = header_value.strip()
    unit, sep, rest = spec.partition("=")
    if not sep:
        return "invalid"
    if unit.strip().lower() != "bytes":
        return None
    if "," in rest:
        return None
    match = RANGE_RE.fullmatch(rest.strip())
    if not match:
        return "invalid"
    start_s, end_s = match.groups()
    if total_size <= 0 or (not start_s and not end_s):
        return "invalid"
    if not start_s:
        suffix = int(end_s)
        if suffix <= 0:
            return "invalid"
        start = max(0, total_size - suffix)
        end = total_size - 1
        return start, end
    start = int(start_s)
    end = int(end_s) if end_s else total_size - 1
    if start >= total_size or start > end:
        return "invalid"
    return start, min(end, total_size - 1)


def component_ui_roots(root=None):
    """Return {name: web_ui_dir} for every component with web_ui/ui.js."""
    parent = (Path(root) if root is not None else COMPONENTS_ROOT) / "components"
    if not parent.is_dir():
        return {}
    roots = {}
    for folder in sorted(parent.iterdir()):
        if not folder.is_dir() or folder.name.startswith((".", "_")):
            continue
        ui_dir = folder / "web_ui"
        if ui_dir.is_dir() and (ui_dir / "ui.js").is_file():
            roots[folder.name] = ui_dir.resolve()
    return roots


def discover_web_ui(root=None):
    """Return JSON descriptors for discovered component web UI bundles."""
    found = []
    for name, ui_dir in component_ui_roots(root).items():
        has_style = (ui_dir / "style.css").is_file()
        found.append({
            "name": name,
            "module": f"/ui/components/{name}/ui.js",
            "style": f"/ui/components/{name}/style.css" if has_style else None,
        })
    return found


class Door(ThreadingHTTPServer):
    """The door's HTTP server: its guard, its count of what keeps it up, and
    how it reaches ZERO's server."""

    daemon_threads = True
    request_queue_size = 64

    def __init__(self, paths, port, listener=None, idle_seconds=IDLE_SECONDS,
                 ensure=None, guard=None, components_root=None):
        self.paths = paths
        self.idle_seconds = idle_seconds
        self.components_root = (
            Path(components_root) if components_root is not None
            else COMPONENTS_ROOT
        )
        self._ensure = ensure or (lambda: launcher.ensure_server(paths))
        self.starting = None
        self.sleeping_streams = set()
        self.pool = RelayPool(paths.socket)
        self.busy_lock = threading.Lock()
        # Requests in flight and streams open: each keeps the door up
        self.busy = 0
        self.last_busy = time.monotonic()
        self.leaving = threading.Event()
        super().__init__(("127.0.0.1", port), Handler,
                         bind_and_activate=listener is None)
        if listener is not None:
            self.socket.close()
            self.socket = listener
        # The port it listens on (a test's 0 is the one the system picked)
        self.port = self.socket.getsockname()[1]
        self.guard = guard or Guard(self.port, paths.app_token, make_token=self.ensure)

    def handle_error(self, request, client_address):
        # A client that went mid-reply is no error of the door's
        error = sys.exc_info()[1]
        if isinstance(error, (ConnectionError, TimeoutError)):
            return
        super().handle_error(request, client_address)

    def server_bind(self):
        # Another door's port in use says so at once, not after a wait
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        super().server_bind()

    def ensure(self):
        """All requests that meet the same cold server share one launch."""
        with self.busy_lock:
            first = self.starting is None
            if first:
                self.starting = Future()
            launch = self.starting
        if first:
            try:
                launch.set_result(self._ensure())
            except BaseException as error:
                launch.set_exception(error)
            finally:
                with self.busy_lock:
                    self.starting = None
        return launch.result()

    def connection(self, *, wake=True):
        connection = Connection(
            self.paths, ensure=self.ensure if wake else None, source=WEB_SOURCE, relayed=True,
            pool=self.pool,
        )
        # The authorization request already proved a live listener. Retry
        # through ensure_server only if this server has since exited.
        connection.checked = self.pool.authorized.is_set()
        return connection

    def server_close(self):
        self.pool.close()
        super().server_close()

    def authorize(self, *, wake=True):
        """Check control access and start an absent server if requested."""
        request = build("server/authorize")
        try:
            self.connection(wake=False).call(request)
        except NoAnswer:
            raise
        except NotRunning:
            if not wake:
                raise
            self.connection().call(request)
        self.pool.authorized.set()
        # Wake all tabs, including those that did not originate this request.
        if wake:
            with self.busy_lock:
                for signal in self.sleeping_streams:
                    signal.set()

    def hold(self):
        with self.busy_lock:
            self.busy += 1

    def let_go(self):
        with self.busy_lock:
            self.busy -= 1
            self.last_busy = time.monotonic()

    def watch_idle(self, retire):
        """Leave once nothing has kept the door busy for its idle seconds."""
        while not self.leaving.wait(IDLE_LOOK_SECONDS):
            if retire is not None and retire():
                self.leaving.set()
                break
            with self.busy_lock:
                quiet = time.monotonic() - self.last_busy
                if self.busy == 0 and quiet >= self.idle_seconds:
                    self.leaving.set()
                    print(f"ZERO's HTTP door: idle for {self.idle_seconds:g} s, "
                          "leaving.", flush=True)
        self.shutdown()

    def serve(self, retire=None):
        """Serve until idle or asked to hand the port to another generation."""
        threading.Thread(target=self.watch_idle, args=(retire,), daemon=True).start()
        try:
            self.serve_forever(poll_interval=0.2)
        finally:
            self.server_close()

    def stop(self):
        self.leaving.set()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    # Small local replies and stream frames should not wait for a delayed ACK.
    disable_nagle_algorithm = True
    server_version = "ZERO"
    sys_version = ""
    # A keep-alive connection's own quiet time
    timeout = 120

    def log_message(self, format, *args):
        # Each request a line on stderr (the unit's journal), its query left
        # out: a sign-in code is in one
        line = format % args
        print(f"ZERO's HTTP door: {line.split('?')[0]}", file=sys.stderr)

    # Every method goes through one place
    def do_GET(self):
        self.route("GET")

    def do_HEAD(self):
        self.route("HEAD")

    def do_POST(self):
        self.route("POST")

    def do_DELETE(self):
        self.route("DELETE")

    def do_OPTIONS(self):
        self.route("OPTIONS")

    def do_PUT(self):
        self.route("PUT")

    def route(self, method):
        self.server.hold()
        try:
            self.routed(method)
        except Refused as refusal:
            self.refuse(refusal.status, str(refusal))
        except AuthorizationRefused as refusal:
            self.refuse(403, str(refusal))
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        finally:
            self.server.let_go()

    def routed(self, method):
        url = urlsplit(self.path)
        path = url.path
        self.body_length = self.content_length(method, path)
        guard = self.server.guard
        if path == "/" and method == "GET":
            return self.page(parse_qs(url.query))
        if path == "/ui/components.json" and method == "GET":
            guard.place(self.headers)
            return self.send_json(
                200, discover_web_ui(self.server.components_root),
            )
        if path.startswith("/ui/components/") and method == "GET":
            guard.place(self.headers)
            return self.component_file(path[len("/ui/components/"):])
        if path.startswith("/ui/") and method == "GET":
            guard.place(self.headers)
            return self.file(path[len("/ui/"):])
        if path == "/api/browser" and method == "POST":
            guard.place(self.headers)
            if self.headers.get("Origin") not in guard.origins:
                raise Refused(403, "browser pairing needs this page's origin")
            payload = self.json_body()
            if not isinstance(payload, dict):
                raise Refused(400, "browser pairing is a JSON object")
            if "sign_in" in payload:
                value, key = guard.sign_in(payload["sign_in"])
                body = json.dumps({"key": key}).encode()
                self.send_response(200)
                self.send_header("Set-Cookie", guard.set_cookie(value))
                self.send_header("Content-Type", "application/json")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.security_headers()
                self.end_headers()
                self.wfile.write(body)
                return
            value = guard.restore_browser(payload.get("key"))
            self.send_response(204)
            self.send_header("Set-Cookie", guard.set_cookie(value))
            self.send_header("Content-Length", "0")
            self.security_headers()
            self.end_headers()
            return
        if path not in CONTROL_PATHS and not path.startswith(CONTROL_PREFIXES):
            guard.place(self.headers)
            return self.refuse(404, "nothing here")
        is_session_stream = method == "GET" and path == "/api/events"
        guard.authorize(self.headers, wake=not is_session_stream)
        try:
            self.server.authorize(wake=not is_session_stream)
        except NotRunning as error:
            if not (is_session_stream and isinstance(error, ServerAsleep)):
                raise Refused(503, str(error)) from None
        except (ProtocolError, launcher.Hung) as error:
            raise Refused(503, str(error)) from None
        if path == "/api/terminals" and method == "POST":
            return self.terminal_events()
        if path == "/api/request" and method == "POST":
            return self.api_request()
        if path == "/api/attachments" and method == "POST":
            return self.upload_attachment(parse_qs(url.query))
        if path.startswith("/api/attachments/") and method in ("GET", "HEAD"):
            aid = unquote(path[len("/api/attachments/"):])
            return self.get_attachment(
                aid, parse_qs(url.query), head_only=method == "HEAD",
            )
        if path == "/api/dictation" and method == "POST":
            return self.dictation_start()
        if path.startswith("/api/dictation/"):
            tail = path[len("/api/dictation/"):]
            return self.dictation_route(
                method, tail, parse_qs(url.query),
            )
        if path == "/api/speech" and method == "POST":
            return self.speech_synthesize()
        if is_session_stream:
            return self.events(parse_qs(url.query))
        if path in (
            "/api/request", "/api/events", "/api/attachments",
            "/api/dictation", "/api/speech",
        ):
            want = "GET" if path.endswith("events") else "POST"
            return self.refuse(405, f"{path} takes {want}", allow=want)
        if path.startswith("/api/attachments/"):
            return self.refuse(405, f"{path} takes GET", allow="GET, HEAD")
        return self.refuse(404, "nothing here")

    # The page

    def page(self, query):
        guard = self.server.guard
        guard.place(self.headers)
        code = (query.get("sign_in") or [None])[0]
        if code is not None:
            value, key = guard.sign_in(code)
            self.send_response(303)
            launch = {name: values[0] for name, values in query.items()
                      if name in ("workspace", "session", "model", "mode", "network",
                                  "thinking_effort", "view") and values}
            launch["pair"] = key
            self.send_header("Location", "/#" + urlencode(launch))
            self.send_header("Set-Cookie", guard.set_cookie(value))
            self.send_header("Content-Length", "0")
            self.security_headers()
            self.end_headers()
            return
        # The public shell restores paired browsers. It contains no session data.
        return self.file("index.html")

    def file(self, name):
        root = WEB_UI.resolve()
        found = (WEB_UI / name).resolve()
        if (not found.is_relative_to(root) or found.suffix not in FILE_TYPES
                or not found.is_file()):
            return self.refuse(404, "nothing here")
        body = found.read_bytes()
        if found == root / "index.html":
            # Only the terminal renderer needs per-instance glyph measurements.
            # Authorize its styles for this document alone, keeping scripts static.
            nonce = secrets.token_urlsafe(24)
            body = body.replace(b'<link rel="stylesheet"', f'<link nonce="{nonce}" rel="stylesheet"'.encode())
            return self.send_body(200, body, FILE_TYPES[found.suffix], style_nonce=nonce)
        self.send_body(200, body, FILE_TYPES[found.suffix], cache="no-cache")

    def component_file(self, tail):
        name, sep, relpath = tail.partition("/")
        if not name or not sep or not relpath or name in (".", ".."):
            return self.refuse(404, "nothing here")
        ui_dir = component_ui_roots(self.server.components_root).get(name)
        if ui_dir is None:
            return self.refuse(404, "nothing here")
        found = (ui_dir / relpath).resolve()
        if (not found.is_relative_to(ui_dir)
                or found.suffix not in COMPONENT_FILE_TYPES
                or not found.is_file()):
            return self.refuse(404, "nothing here")
        self.send_body(
            200, found.read_bytes(), COMPONENT_FILE_TYPES[found.suffix],
            cache="no-cache",
        )

    # One message, whole

    def content_length(self, method, path):
        lengths = self.headers.get_all("Content-Length", [])
        transfer = self.headers.get_all("Transfer-Encoding", [])
        upload = method == "POST" and path == "/api/attachments"
        if transfer:
            if lengths or not upload or len(transfer) != 1 or transfer[0].strip().lower() != "chunked":
                raise Refused(400, "Unexpected transfer encoding")
            return None
        if not lengths:
            return None
        raw = lengths[0].strip(" \t")
        if len(lengths) != 1 or len(raw) > 20 or not raw.isascii() or not raw.isdecimal():
            raise Refused(400, "Expected one decimal Content-Length")
        length = int(raw)
        if length and method not in ("POST", "PUT"):
            raise Refused(400, "Unexpected request body")
        if not upload and length > MAX_BODY:
            raise Refused(413, f"a request is at most {MAX_BODY} bytes")
        return length

    def body(self):
        length = self.body_length or 0
        data = self.rfile.read(length)
        if len(data) != length:
            raise Refused(400, "Body ended before Content-Length")
        return data

    def json_body(self):
        kind = (self.headers.get("Content-Type") or "").split(";")[0].strip()
        if kind.lower() != "application/json":
            raise Refused(415, "the body is JSON (Content-Type: "
                          "application/json)")
        try:
            return json.loads(self.body())
        except ValueError:
            raise Refused(400, "the body isn't JSON") from None

    def api_request(self):
        payload = self.json_body()
        if not isinstance(payload, dict):
            raise Refused(400, "a request is a JSON object")
        protocol = payload.get("protocol", version.PROTOCOL)
        if type(protocol) is not int:
            raise Refused(400, "protocol is a whole number")
        if protocol < version.OLDEST:
            raise Refused(400, f"Update the client to protocol {version.PROTOCOL}.")
        name = payload.get("message")
        if not isinstance(name, str) or name not in MESSAGES:
            raise Refused(400, "a request is one of the protocol's messages: "
                          "{\"message\": NAME, ...}")
        payload["message"] = name
        if name == "session/watch" or (name == "session/list"
                                       and payload.get("watch")):
            raise Refused(400, "a watch goes through /api/events")
        if name in ("terminal/host", "terminal/watch"):
            raise Refused(400, "Terminal output goes through /api/terminals.")
        if name == "dictation/watch":
            raise Refused(
                400, "dictation streams go through /api/dictation/<id>/events",
            )
        if name == "attachment/add":
            raise Refused(
                403,
                "attachment/add reads a local host path and is not permitted "
                "over HTTP; upload bytes through POST /api/attachments",
            )
        if name == "media/transcribe" and payload.get("path"):
            raise Refused(
                403,
                "media/transcribe with a local host path is not permitted over HTTP",
            )
        # The door supplies the transport and user identity.
        payload.pop("token", None)
        payload.pop("relayed_for_pid", None)
        payload.pop("relayed", None)
        payload.pop("actor", None)
        payload.pop("ceiling", None)
        # routed() already admitted this request. A keypress must never
        # rediscover the launcher or reissue an input against a new server.
        connection = self.server.connection(wake=False) if name.startswith("terminal/") else self.server.connection()
        if "source" in MESSAGES[name]["fields"]:
            payload["source"] = WEB_SOURCE
        try:
            reply = connection.reply_to(
                payload, MESSAGES[name].get("timeout_seconds", 30))
            if name == "terminal/open" and (ticket := reply.pop("ticket", None)):
                admission = dict(document=payload["document"], terminal=payload["terminal"],
                                 epoch=reply["epoch"], ticket=ticket)
                try:
                    launch_host(Path(__file__).with_name("terminal_host.py"), self.server.paths.home, admission)
                except OSError:
                    admission.pop("ticket")
                    connection.reply_to(build("terminal/close", **admission, id=secrets.token_hex(16)))
                    reply = {"ok": False, "error": "Could not launch the interactive shell."}
        except NotRunning as error:
            reply = {"ok": False, "error": str(error)}
        except ProtocolError as error:
            reply = {"ok": False, "error": str(error)}
        status = (
            403
            if reply.get("ok") is False and reply.get("code") == "requires_user"
            else 200
        )
        self.send_json(status, reply)

    # Streaming attachment relay

    def _stream_request_chunks(self):
        """Yield raw HTTP request body slices (<= 512 KiB) without buffering."""
        transfer = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in transfer:
            while True:
                line = self.rfile.readline(65536)
                if not line:
                    raise Refused(400, "unexpected end of chunked upload")
                size_text = line.split(b";", 1)[0].strip()
                try:
                    if len(size_text) > 16 or size_text.translate(None, b"0123456789abcdefABCDEF"):
                        raise ValueError
                    chunk_size = int(size_text, 16)
                except ValueError:
                    raise Refused(400, "invalid chunked encoding") from None
                if chunk_size == 0:
                    while True:
                        trailer = self.rfile.readline(65536)
                        if not trailer or trailer in (b"\r\n", b"\n"):
                            break
                    return
                remaining = chunk_size
                while remaining > 0:
                    piece = self.rfile.read(min(ATTACHMENT_CHUNK_BYTES, remaining))
                    if not piece:
                        raise Refused(400, "unexpected end of chunked upload")
                    remaining -= len(piece)
                    yield piece
                crlf = self.rfile.read(2)
                if crlf != b"\r\n":
                    raise Refused(400, "invalid chunk terminator")
        remaining = self.body_length
        if remaining is None:
            raise Refused(411, "Content-Length is required for attachment upload")
        while remaining > 0:
            piece = self.rfile.read(min(ATTACHMENT_CHUNK_BYTES, remaining))
            if not piece:
                raise Refused(400, "upload body ended before Content-Length")
            remaining -= len(piece)
            yield piece

    def upload_attachment(self, query):
        """POST /api/attachments: stream file bytes in <= 512 KiB chunks."""
        name = (
            (query.get("name") or [None])[0]
            or unquote(self.headers.get("X-Attachment-Name") or "")
            or "file"
        )
        media_hint = (
            (query.get("media_type") or [None])[0]
            or (self.headers.get("Content-Type") or "").split(";")[0].strip()
            or None
        )
        raw_override = (
            (query.get("allow_over_limit") or [None])[0]
            or self.headers.get("X-Allow-Over-Limit")
            or ""
        ).strip().lower()
        allow_over_limit = raw_override in ("1", "true", "yes")
        expected_size = self.body_length
        connection = self.server.connection()
        try:
            attachment = connection.upload_attachment_chunks(
                name,
                self._stream_request_chunks(),
                expected_size=expected_size,
                media_type=media_hint,
                allow_over_limit=allow_over_limit,
                chunk_bytes=ATTACHMENT_CHUNK_BYTES,
            )
        except ProtocolError as error:
            self.close_connection = True
            status = 413 if error.over_limit else 400
            payload = {"ok": False, "error": str(error)}
            if error.over_limit:
                payload["over_limit"] = True
            body = json.dumps(payload, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.security_headers()
            self.end_headers()
            self.wfile.write(body)
            return
        except NotRunning as error:
            self.close_connection = True
            return self.refuse(503, str(error))
        self.send_json(200, {"ok": True, "attachment": attachment})

    def get_attachment(self, attachment_id, query, *, head_only=False):
        """GET/HEAD /api/attachments/<id>: stream with Range 206 & XSS hygiene."""
        if not attachment_id or "/" in attachment_id:
            return self.refuse(404, "nothing here")
        session = (query.get("session") or [None])[0] or None
        force_download = (
            (query.get("download") or [""])[0].strip().lower()
            in ("1", "true", "yes")
        )
        connection = self.server.connection()
        try:
            meta = connection.get_attachment(attachment_id, session=session)
            media_type = _attachment_media_type(
                meta, connection, attachment_id, session,
            )
        except ProtocolError as error:
            return self.refuse(404, str(error))
        except NotRunning as error:
            return self.refuse(503, str(error))
        total = int(meta.get("size_bytes") or 0)
        inline = is_safe_inline_media(media_type) and not force_download
        range_header = self.headers.get("Range")
        byte_range = parse_byte_range(range_header, total)
        if byte_range == "invalid":
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{total}")
            self.send_header("Content-Length", "0")
            self.send_header("Accept-Ranges", "bytes")
            self.security_headers()
            self.end_headers()
            return
        if byte_range is not None:
            start, end = byte_range
            status = 206
            length = end - start + 1
        else:
            start = 0
            end = total - 1 if total > 0 else -1
            status = 200
            length = total
        self.send_response(status)
        self.send_header("Content-Type", media_type)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", "private, no-store")
        self.send_header(
            "Content-Disposition",
            content_disposition(meta.get("name"), inline=inline),
        )
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
        if inline:
            self.security_headers()
        else:
            self.send_header("Content-Security-Policy", ATTACHMENT_CSP)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.end_headers()
        if head_only or length <= 0:
            return
        try:
            for chunk in connection.iter_attachment(
                attachment_id,
                session=session,
                start=start,
                end=end,
                chunk_bytes=ATTACHMENT_CHUNK_BYTES,
            ):
                self.wfile.write(chunk)
                self.wfile.flush()
        except (NotRunning, ProtocolError):
            self.close_connection = True

    # Dictation and speech relays

    def _relay_media(self, message_name, fields):
        connection = self.server.connection()
        payload = build(message_name, **fields)
        if "source" in MESSAGES[message_name]["fields"]:
            payload["source"] = WEB_SOURCE
        try:
            reply = connection.reply_to(
                payload, MESSAGES[message_name].get("timeout_seconds", 60),
            )
        except (NotRunning, ProtocolError) as error:
            reply = {"ok": False, "error": str(error)}
        status = 200 if reply.get("ok") else 400
        self.send_json(status, reply)

    def dictation_start(self):
        payload = self.json_body() if self.body_length else {}
        if not isinstance(payload, dict):
            raise Refused(400, "dictation start expects a JSON object")
        allowed = ("session", "model", "stt_service", "language", "mode")
        fields = {
            k: payload[k]
            for k in allowed
            if k in payload and payload[k] is not None
        }
        self._relay_media("dictation/start", fields)

    def dictation_route(self, method, tail, query):
        parts = tail.split("/")
        if len(parts) != 2 or not parts[0]:
            return self.refuse(404, "nothing here")
        did = unquote(parts[0])
        action = parts[1]
        if action == "chunk":
            if method != "POST":
                return self.refuse(405, "chunk takes POST", allow="POST")
            raw_ctype = self.headers.get("Content-Type") or ""
            ctype = raw_ctype.split(";")[0].strip().lower()
            if ctype == "application/json":
                payload = self.json_body()
                if not isinstance(payload, dict):
                    raise Refused(400, "dictation chunk expects a JSON object")
                fields = {
                    "dictation_id": did,
                    "seq": payload.get("seq"),
                    "data": payload.get("data"),
                }
                if payload.get("sample_rate") is not None:
                    fields["sample_rate"] = payload["sample_rate"]
            else:
                raw_bytes = self.body()
                try:
                    seq = int((query.get("seq") or [""])[0])
                except ValueError:
                    raise Refused(400, "seq must be an integer") from None
                fields = {
                    "dictation_id": did,
                    "seq": seq,
                    "data": base64.b64encode(raw_bytes).decode("ascii"),
                }
                if raw_rate := (query.get("sample_rate") or [None])[0]:
                    try:
                        fields["sample_rate"] = int(raw_rate)
                    except ValueError:
                        raise Refused(400, "sample_rate must be an integer") from None
            return self._relay_media("dictation/chunk", fields)
        if action == "stop":
            if method != "POST":
                return self.refuse(405, "stop takes POST", allow="POST")
            payload = self.json_body() if self.body_length else {}
            if not isinstance(payload, dict):
                raise Refused(400, "dictation stop expects a JSON object")
            return self._relay_media("dictation/stop", {
                "dictation_id": did, "allow_draft": payload.get("allow_draft", False),
            })
        if action == "cancel":
            if method != "POST":
                return self.refuse(405, "cancel takes POST", allow="POST")
            return self._relay_media("dictation/cancel", {"dictation_id": did})
        if action == "events":
            if method != "GET":
                return self.refuse(405, "events takes GET", allow="GET")
            return self.dictation_events(did)
        return self.refuse(404, "nothing here")

    def dictation_events(self, dictation_id):
        connection = self.server.connection()
        try:
            watch = connection.watch_dictation(dictation_id, keeps_server_up=False)
        except (NotRunning, ProtocolError) as error:
            return self.refuse(400, str(error))
        events_box = queue.Queue(maxsize=SSE_QUEUE_MAX)
        closed = threading.Event()

        def reader():
            try:
                for event in watch:
                    if not put_until_closed(events_box, event, closed):
                        return
                end = {"event": "done", "bye": watch.bye or "done"}
            except (AuthorizationRefused, ProtocolError) as error:
                end = {"event": "error", "error": str(error), "bye": "error"}
            except (OSError, ValueError):
                end = {"event": "done", "bye": "lost"}
            put_until_closed(events_box, end, closed)

        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Accel-Buffering", "no")
            self.security_headers()
            self.end_headers()
            self.close_connection = True
            threading.Thread(target=reader, daemon=True).start()
            while True:
                try:
                    ev = events_box.get(timeout=PING_SECONDS)
                except queue.Empty:
                    self.write_ping()
                    continue
                kind = ev.get("event") or "message"
                self.write_event(kind, ev)
                if "bye" in ev or kind == "done":
                    return
        except OSError:
            return
        finally:
            closed.set()
            watch.close()

    def speech_synthesize(self):
        payload = self.json_body()
        if not isinstance(payload, dict):
            raise Refused(400, "speech request expects a JSON object")
        allowed = ("session", "reply_entry_id", "text", "voice", "service", "model")
        fields = {
            k: payload[k]
            for k in allowed
            if k in payload and payload[k] is not None
        }
        self._relay_media("speech/synthesize", fields)

    # The page's stream

    def terminal_events(self):
        payload = self.json_body()
        if not isinstance(payload, dict) or set(payload) != {"document", "positions"}:
            raise Refused(400, "A terminal stream needs its document and positions.")
        connection = self.server.connection(wake=False)
        with connection.stream(build("terminal/watch", **payload, keeps_server_up=False)) as channel:
            self.event_headers()
            try:
                for event in channel:
                    self.write_event("terminal", event)
            except ProtocolError:
                self.write_event("error", {"error": "The terminal subscription ended."})

    def events(self, query):
        session = (query.get("session") or [None])[0]
        try:
            after = int((query.get("after") or ["0"])[0])
        except ValueError:
            raise Refused(400, "after is a record's seq") from None
        self.event_headers()
        stream = Stream(self, session, after)
        if session:
            # A closed EventSource need not fail the next write. Relay the
            # reader's departure to the server even during a silent turn.
            threading.Thread(target=stream.watch_disconnect, args=(self.connection,), daemon=True).start()
        try:
            stream.run()
        finally:
            if session:
                try:
                    self.connection.shutdown(socket.SHUT_RD)
                except OSError:
                    pass

    def event_headers(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.security_headers()
        self.end_headers()
        self.close_connection = True

    def write_event(self, kind, data):
        text = json.dumps(data, ensure_ascii=False)
        self.wfile.write(f"event: {kind}\ndata: {text}\n\n".encode())
        self.wfile.flush()

    def write_ping(self):
        self.wfile.write(b": ping\n\n")
        self.wfile.flush()

    # Replies

    def security_headers(self, *, style_nonce=None):
        for name, value in SECURITY_HEADERS:
            if style_nonce and name == "Content-Security-Policy":
                value = value.replace("style-src 'self'", f"style-src 'self' 'nonce-{style_nonce}'")
            self.send_header(name, value)

    def send_body(self, status, body, kind, cache="no-store", *, style_nonce=None):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.security_headers(style_nonce=style_nonce)
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, status, data):
        body = json.dumps(data, ensure_ascii=False).encode()
        self.send_body(status, body, "application/json")

    def refuse(self, status, why, allow=None):
        """A refusal, and the connection closed: a body it didn't read
        would be taken for the next request."""
        body = json.dumps({"ok": False, "error": why}).encode()
        self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        if allow:
            self.send_header("Allow", allow)
        self.security_headers()
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)


def put_until_closed(events, item, closed):
    while not closed.is_set():
        try:
            events.put(item, timeout=0.1)
        except queue.Full:
            continue
        return not closed.is_set()
    return False


class Stream:
    """One page's stream: the session list and, when the page shows one, a
    session's events after the seq it holds, each from a watch on ZERO's
    server that doesn't keep the server up. When the server leaves idle the
    page hears `asleep`; the stream then looks for a server now and then and
    says `awake` when one answers. Ends when the page goes."""

    def __init__(self, handler, session, after):
        self.handler = handler
        self.connection = handler.server.connection(wake=False)
        self.session = session
        self.after = after
        self.events = queue.Queue(maxsize=SSE_QUEUE_MAX)
        self.stop_event = threading.Event()
        self.watches = []
        self.departed = threading.Event()
        self.retry = threading.Event()

    def watch_disconnect(self, connection):
        # The response owns this connection through EOF (no keep-alive).
        while not self.departed.is_set():
            try:
                connection.recv(1)
            except TimeoutError:
                continue
            except OSError:
                pass
            self.departed.set()
            self.retry.set()
            try:
                self.events.put_nowait(None)
            except queue.Full:
                pass

    def run(self):
        write = self.handler.write_event
        try:
            awake = self.opened()
            if not awake:
                write("asleep", {"why": "no server"})
            while True:
                if not awake:
                    self.wait_for_server()
                    write("awake", {"after": self.after})
                awake = self.pump()
        except AuthorizationRefused as error:
            write("error", {"error": str(error)})
        except OSError:
            # The page went (its socket closed)
            return
        finally:
            self.departed.set()
            self.close()

    def opened(self):
        """Whether the watches opened, each read in a thread into one
        queue; False where no server answers."""
        self.close()
        self.events = queue.Queue(maxsize=SSE_QUEUE_MAX)
        self.stop_event = threading.Event()
        try:
            watches = [("list", self.connection.stream(build(
                "session/list", watch=True, archived=None, keeps_server_up=False)))]
            self.watches.append(watches[0][1])
            if self.session:
                watches.append(("session", self.connection.stream(build(
                    "session/watch", session=self.session, after=self.after,
                    keeps_server_up=False, draft_deltas=True))))
                self.watches.append(watches[-1][1])
        except (NotRunning, ProtocolError):
            self.close()
            return False
        for kind, watch in watches:
            threading.Thread(
                target=self.read, args=(kind, watch, self.events, self.stop_event),
                daemon=True,
            ).start()
        return True

    @staticmethod
    def read(kind, watch, events, stop_event):
        try:
            for event in watch:
                if not put_until_closed(events, (kind, event), stop_event):
                    return
            end = {"bye": watch.bye or "lost"}
        except AuthorizationRefused as error:
            end = {"bye": "authorization_refused", "error": str(error)}
        except ProtocolError as error:
            # The server refused the watch (a session it doesn't have)
            end = {"bye": "refused", "error": str(error)}
        except (OSError, ValueError):
            end = {"bye": "lost"}
        put_until_closed(events, (kind, end), stop_event)

    def close(self):
        self.stop_event.set()
        for watch in self.watches:
            watch.close()
        self.watches = []

    def pump(self):
        """The watches' events to the page until the server goes; False
        then (the page told it is asleep)."""
        write = self.handler.write_event
        while True:
            try:
                if self.departed.is_set():
                    raise BrokenPipeError
                item = self.events.get(timeout=PING_SECONDS)
            except queue.Empty:
                self.handler.write_ping()
                continue
            if item is None or self.departed.is_set():
                raise BrokenPipeError
            kind, event = item
            if "bye" not in event:
                record = event.get("record")
                if kind == "session" and record is not None:
                    self.after = max(self.after, record.get("seq", 0))
                write(kind, event)
                continue
            bye = event["bye"]
            if bye == "authorization_refused":
                raise AuthorizationRefused(event["error"])
            # A session gone or refused: the page lets it go, the list
            # goes on
            if kind == "session" and bye in ("deleted", "refused"):
                write("session", event)
                self.session = None
                continue
            # A newer build, or a page that read too slowly: the watches
            # again from where the page is
            if bye in ("restart", "behind") and self.opened():
                write("awake", {"why": bye})
                continue
            self.close()
            write("asleep", {"why": bye})
            return False

    def wait_for_server(self):
        """Ping the page until a server answers and the watches open."""
        door = self.handler.server
        ping = time.monotonic() + PING_SECONDS
        with door.busy_lock:
            door.sleeping_streams.add(self.retry)
        try:
            while True:
                # Subscribe before checking. A request can start the server
                # between the last watch closing and this stream going idle.
                self.retry.clear()
                if self.departed.is_set():
                    raise BrokenPipeError
                if self.opened():
                    return
                if time.monotonic() >= ping:
                    self.handler.write_ping()
                    ping = time.monotonic() + PING_SECONDS
                # The bounded poll also notices a CLI starting the server.
                self.retry.wait(WAKE_LOOK_SECONDS)
        finally:
            with door.busy_lock:
                door.sleeping_streams.discard(self.retry)
