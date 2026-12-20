"""The local request transport shared by single queries and long-lived clients."""

import json
import math
import os
import time

from operating_system import door
from protocol import PROTOCOL


class NotRunning(Exception):
    pass


class ServerAsleep(NotRunning):
    """The socket is missing or has no listener."""


class NoAnswer(NotRunning):
    """Connected, but no reply in time: a server that hangs, or one still
    starting."""


class WaitDisconnected(NotRunning):
    """A parked `session/wait_sessions` call ended cleanly with a server `bye`."""

    def __init__(self, reason, message=None):
        super().__init__(message or f"ZERO's server closed wait ({reason})")
        self.reason = reason


class AuthorizationRefused(Exception):
    """The server refused a relayed caller's control access."""


class ProtocolError(Exception):
    def __init__(self, *args, model_failure=None, over_limit=False, code=None, draft=None):
        super().__init__(*args)
        self.model_failure = model_failure
        self.draft = draft
        self.over_limit = bool(over_limit)
        self.code = code


MAX_SOCKET_CHUNK_TIMEOUT_SECONDS = 60.0


def _clamp_socket_timeout(timeout):
    """Clamp finite socket timeout chunks so huge finite deadlines never overflow `settimeout`."""
    if timeout is None:
        return None
    val = float(timeout)
    if not math.isfinite(val):
        return MAX_SOCKET_CHUNK_TIMEOUT_SECONDS
    return min(max(val, 0.001), MAX_SOCKET_CHUNK_TIMEOUT_SECONDS)


def connect(path, timeout=30):
    try:
        return door.connect(path, timeout)
    except (FileNotFoundError, ConnectionRefusedError) as error:
        raise ServerAsleep(
            f"ZERO's server isn't running (no server at {path}): {error}"
        ) from None
    except TimeoutError:
        raise NoAnswer(f"ZERO's server did not accept a connection at {path}") from None


def exchange(path, payload, timeout=30, *, on_socket=None, pool=None):
    buf = bytearray()
    read_deadline = None if timeout is None else time.monotonic() + float(timeout)
    try:
        connect_timeout = None
        if read_deadline is not None:
            connect_timeout = read_deadline - time.monotonic()
            if connect_timeout <= 0:
                raise NoAnswer(f"ZERO's server did not accept a connection at {path}")
        reusable = False
        if pool is None:
            conn = connect(path, connect_timeout)
        else:
            payload = {**payload, "keep_alive": True}
            conn = pool.acquire(connect_timeout)
        try:
            if pool is not None:
                conn.settimeout(connect_timeout)
            if on_socket is not None:
                on_socket(conn, True)
            try:
                def set_remaining_timeout():
                    if read_deadline is not None:
                        remaining = read_deadline - time.monotonic()
                        if remaining <= 0:
                            raise NoAnswer(f"ZERO's server did not answer at {path}")
                        conn.settimeout(_clamp_socket_timeout(remaining))

                view = memoryview((json.dumps(payload) + "\n").encode("utf-8"))
                while view:
                    set_remaining_timeout()
                    try:
                        sent = conn.send(view)
                    except TimeoutError:
                        if read_deadline is None or time.monotonic() < read_deadline:
                            continue
                        raise
                    if sent <= 0:
                        raise BrokenPipeError("socket send returned 0 bytes")
                    view = view[sent:]
                while True:
                    set_remaining_timeout()
                    try:
                        chunk = conn.recv(65536)
                    except TimeoutError:
                        if read_deadline is None or time.monotonic() < read_deadline:
                            continue
                        raise
                    if not chunk:
                        break
                    buf.extend(chunk)
                    if b"\n" in chunk:
                        break
            finally:
                if on_socket is not None:
                    on_socket(conn, False)
            reply = decode_reply(buf)
            if pool is not None and isinstance(reply, dict):
                reusable = reply.pop("keep_alive", False) is True
            return reply
        finally:
            if pool is None:
                conn.close()
            else:
                pool.release(conn, reusable)
    except TimeoutError:
        raise NoAnswer(f"ZERO's server did not answer at {path}") from None
    except (ConnectionResetError, BrokenPipeError, OSError):
        # A server that stopped listening as this connected (its idle exit),
        # or a local cancel() aborting an abandoned waiter socket.
        raise NotRunning("ZERO's server closed the connection") from None


def decode_reply(buf):
    nl = buf.find(b"\n")
    if nl < 0:
        raise NotRunning("ZERO's server closed the connection without a complete reply")
    raw_line = bytes(buf[:nl])
    try:
        line = raw_line.decode("utf-8")
    except UnicodeDecodeError:
        raise ProtocolError("ZERO's server sent an invalid UTF-8 reply") from None
    try:
        return json.loads(line)
    except ValueError:
        raise ProtocolError("ZERO's server sent an invalid JSON reply") from None


def read_token(path):
    """The app token's text, or None where there is no file to read."""
    if path is None:
        return None
    try:
        with open(path, encoding="utf-8") as stream:
            return stream.read().strip() or None
    except OSError:
        return None


def default_home():
    return os.path.abspath(os.path.expanduser(os.environ.get("ZERO_HOME") or "~/.zero"))


def passive_status(engine, *, terminal=False):
    """Try a read against a running copy with its own lease. Fall back to normal launch."""
    home = default_home()
    payload = {"protocol": PROTOCOL, "message": "server/status", "source": "cli", "engine": engine}
    if terminal:
        payload["terminal"] = True
    token = read_token(os.path.join(home, "app-token"))
    if token:
        payload["token"] = token
    try:
        reply = exchange(door.socket_path(home), payload, 2)
    except (NotRunning, ProtocolError):
        return None
    if reply.get("ok") and not reply.get("unknown_fields"):
        return reply
    return None
