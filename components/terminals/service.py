"""A leased, user-only terminal is live state, never conversation history.

The private host redeems the ticket once. Browsers only see a document ID,
terminal ID and epoch. An output frame is retained until xterm renders it.
Each direction has its own byte window, independent of character encoding.
"""

import base64
from collections import OrderedDict, deque
from contextlib import ExitStack
from dataclasses import dataclass, field
import hashlib
import json
import re
import secrets
import socket
import threading
import time

from core import attribution
from server.services import Refused, Service


MAX_TERMINALS = 8
CHUNK = 16 * 1024
WINDOW = 256 * 1024
GRACE_SECONDS = 15
HEARTBEAT_SECONDS = 2


def identity(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,80}", value):
        raise Refused("Invalid terminal identifier.")
    return value


def geometry(request):
    cols, rows = request.get("cols"), request.get("rows")
    if type(cols) is not int or type(rows) is not int or not (1 <= cols <= 1000 and 1 <= rows <= 600):
        raise Refused("Invalid terminal dimensions.")
    return cols, rows


def user(request, principal):
    if (request.get("source") != "web" or not principal.relayed
            or not attribution.is_user_actor(principal.actor)
            or principal.max_mode is not None or principal.max_network is not None):
        raise Refused("Interactive terminals are available to the human workbench.")


def byte_count(data):
    if isinstance(data, str) and len(data) <= 4 * ((CHUNK + 2) // 3):
        try:
            size = len(base64.b64decode(data, validate=True))
            if 0 < size <= CHUNK:
                return size
        except ValueError:
            pass
    raise Refused("Expected a base64 terminal chunk of 1 to 16384 bytes.")


@dataclass
class Terminal:
    document: str
    terminal: str
    checkout: dict
    lease: ExitStack
    dimensions: tuple
    epoch: str = field(default_factory=lambda: secrets.token_hex(16))
    ticket: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    host: object = None
    expiry: threading.Timer | None = None
    closing: bool = False
    last_seen: float = field(default_factory=time.monotonic)
    output: deque = field(default_factory=deque)
    seq: int = 0
    total: int = 0
    rendered: int = 0
    credit: int = 0
    inputs: deque = field(default_factory=deque)
    input_sizes: deque = field(default_factory=deque)
    pending: int = 0
    resize: tuple | None = None

    def append(self, kind, **fields):
        self.seq += 1
        self.output.append(dict(kind=kind, seq=self.seq, terminal=self.terminal,
                                epoch=self.epoch, offset=self.total, **fields))

    def receive(self, frame):
        if not isinstance(frame, dict):
            raise Refused("Invalid terminal frame.")
        kind = frame.get("kind")
        if kind == "data":
            length = byte_count(frame.get("data"))
            if self.total + length - self.rendered > WINDOW:
                raise Refused("Terminal output exceeds its window.")
            self.total += length
            self.append("data", data=frame["data"])
        elif kind == "written" and self.input_sizes:
            self.pending -= self.input_sizes.popleft()
        elif kind != "ping":
            raise Refused("Unexpected terminal frame.")

    def apply(self, action, request):
        if action == "terminal/close":
            self.closing = True
        elif self.closing:
            raise Refused("Terminal is closing.")
        elif action == "terminal/resize":
            self.resize = geometry(request)
        elif action == "terminal/input":
            size = byte_count(request.get("data"))
            if self.pending + size > WINDOW or len(self.input_sizes) >= 1024:
                raise Refused("Terminal input is full. Wait for the shell to read it.")
            self.inputs.append(request["data"])
            self.input_sizes.append(size)
            self.pending += size
        elif action == "terminal/ack":
            offset = request.get("offset")
            if type(offset) is not int or not 0 <= offset <= self.total:
                raise Refused("Invalid terminal output offset.")
            if offset <= self.rendered:
                return
            if not any(record["offset"] == offset for record in self.output):
                raise Refused("A terminal acknowledgement ends at a frame boundary.")
            while self.output and self.output[0]["offset"] <= offset:
                self.output.popleft()
            self.rendered = offset

    def next_command(self):
        if self.closing or time.monotonic() - self.last_seen > GRACE_SECONDS:
            self.closing = True
            return {"kind": "close"}
        if self.rendered > self.credit:
            self.credit = self.rendered
            return {"kind": "ack", "offset": self.credit}
        if self.resize:
            (cols, rows), self.resize = self.resize, None
            return {"kind": "resize", "cols": cols, "rows": rows}
        if self.inputs:
            return {"kind": "input", "data": self.inputs.popleft()}


class Terminals(Service):
    name = "terminals"
    features = ("interactive_terminal",)
    volatile_replies = principal_messages = (
        "terminal/open", "terminal/input", "terminal/resize", "terminal/ack", "terminal/close",
    )

    def __init__(self):
        self.changed = threading.Condition()
        self.active = {}
        self.closed = OrderedDict()
        self.receipts = OrderedDict()
        self.opening = set()
        self.stopping = False

    def messages(self):
        return dict.fromkeys(self.principal_messages, self.command)

    def streaming_messages(self):
        return {"terminal/host": self.host, "terminal/watch": self.watch}

    def busy_with(self):
        with self.changed:
            return {"terminals": sorted(term for _, term in (self.active.keys() | self.opening))}

    def _remember(self, key, digest, reply):
        self.receipts[key] = digest, reply
        while len(self.receipts) > 2048:
            self.receipts.popitem(last=False)

    def command(self, request, principal):
        user(request, principal)
        if {"command", "env", "environment", "shell", "cwd", "argv"} & request.keys():
            raise Refused("The interactive shell starts in the verified checkout.")
        action = request["message"]
        document = identity(request.get("document"))
        key = document, identity(request.get("terminal"))
        message = document, request["id"]
        digest = hashlib.sha256(json.dumps(request, sort_keys=True).encode()).digest()
        with self.changed:
            if self.stopping:
                raise Refused("The server is closing.")
            if message in self.receipts:
                fingerprint, reply = self.receipts[message]
                if digest != fingerprint:
                    raise Refused("This terminal request ID was already used.")
                return dict(reply)
            record = self.active.get(key)
            if action != "terminal/open":
                if not record or record.epoch != request.get("epoch"):
                    if action == "terminal/close" and not record:
                        return {"ok": True}
                    raise Refused("This terminal has ended.")
                record.apply(action, request)
                if record.closing and record.host is None:
                    self._finish(key, record, 0)
                self._remember(message, digest, {"ok": True})
                self.changed.notify_all()
                return {"ok": True}
            dimensions = geometry(request)
            if record or key in self.opening or key in self.closed:
                raise Refused("Choose a new terminal ID.")
            if len(self.opening) + len(self.active) >= MAX_TERMINALS:
                raise Refused("Close another terminal first.")
            self.opening.add(key)

        try:
            with self.runtime.door:
                if not self.runtime.accepting:
                    raise Refused("The server is closing.")
                self.runtime.admissions += 1
            with ExitStack() as stack:
                checkout = stack.enter_context(self.runtime.services["worktrees"].lease_checkout(
                    request.get("session"), request.get("directory"),
                ))
                with self.changed:
                    if self.stopping:
                        raise Refused("The server is closing.")
                    record = Terminal(*key, checkout, stack, dimensions)
                    timer = threading.Timer(GRACE_SECONDS, self._expire, args=(key, record))
                    timer.daemon = True
                    record.expiry = timer
                    timer.start()
                    record.lease = stack.pop_all()
                    self.active[key] = record
                    reply = {"ok": True, "epoch": record.epoch}
                    self._remember(message, digest, reply)
                    return {**reply, "ticket": record.ticket}
        except (ValueError, OSError) as error:
            raise Refused(str(error)) from None
        finally:
            with self.changed:
                self.opening.discard(key)
                self.changed.notify_all()

    def _expire(self, key, record):
        with self.changed:
            if record.host is not None:
                return
            record.closing = True
        self._finish(key, record, 1, "Terminal startup timed out.")

    def _finish(self, key, record, code, error=None):
        with self.changed:
            if self.active.get(key) is not record:
                return
            if record.expiry:
                record.expiry.cancel()
            record.append("exit", code=code, **({"error": error} if error else {}))
            # Release takes only the worktree service's leaf lock. Observers
            # seeing the exit may immediately clean up their checkout.
            record.lease.close()
            del self.active[key]
            self.closed[key] = tuple(record.output)
            if len(self.closed) > MAX_TERMINALS:
                self.closed.popitem(last=False)
            self.changed.notify_all()

    def _commands(self, record, conn, emit):
        deadline = time.monotonic() + HEARTBEAT_SECONDS
        try:
            while True:
                with self.changed:
                    if time.monotonic() >= deadline:
                        command = {"kind": "ping"}
                        deadline = time.monotonic() + HEARTBEAT_SECONDS
                    elif (command := record.next_command()) is None:
                        self.changed.wait(deadline - time.monotonic())
                        continue
                emit(command)
                if command["kind"] == "close":
                    return
        except OSError:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def host(self, conn, request, protocol, principal, emit):
        user(request, principal)
        key = identity(request.get("document")), identity(request.get("terminal"))
        with self.changed:
            record = self.active.get(key)
            ticket = request.get("ticket")
            if (not record or record.host is not None or record.closing
                    or record.epoch != request.get("epoch") or not isinstance(ticket, str)
                    or not ticket.isascii() or not secrets.compare_digest(ticket, record.ticket)):
                raise Refused("This terminal admission has expired.")
            record.expiry.cancel()
            record.expiry = None
            record.ticket = ""
            record.host = conn
        code, reason = 1, "The terminal host disconnected."
        try:
            cols, rows = record.dimensions
            emit({"kind": "start", "cols": cols, "rows": rows, **record.checkout})
            writer = threading.Thread(target=self._commands, args=(record, conn, emit), daemon=True)
            writer.start()
            conn.settimeout(GRACE_SECONDS)
            with conn.makefile("rb") as stream:
                while raw := stream.readline(2 * CHUNK):
                    frame = json.loads(raw)
                    if isinstance(frame, dict) and frame.get("kind") == "exit":
                        if type(frame.get("code")) is int:
                            code, reason = frame["code"], None
                        return
                    with self.changed:
                        record.receive(frame)
                        self.changed.notify_all()
        except (OSError, ValueError, Refused):
            pass
        finally:
            with self.changed:
                record.closing = True
                self.changed.notify_all()
            self._finish(key, record, code, reason)

    def watch(self, conn, request, protocol, principal, emit):
        user(request, principal)
        document = identity(request.get("document"))
        positions = request.get("positions")
        if not isinstance(positions, dict) or len(positions) > MAX_TERMINALS:
            raise Refused("Expected terminal positions for this document.")
        cursor = {}
        for key, position in positions.items():
            if (not isinstance(position, dict) or type(position.get("seq")) is not int
                    or position["seq"] < 0):
                raise Refused("Invalid terminal sequence.")
            cursor[identity(key)] = identity(position.get("epoch")), position["seq"]
        deadline = time.monotonic()
        while cursor:
            with self.changed:
                if self.stopping:
                    return
                records = []
                now = time.monotonic()
                # Membership is fixed at admission. An older stream cannot see
                # or renew a shell whose open reply is still in flight.
                for key, (epoch, seq) in list(cursor.items()):
                    pair = (document, key)
                    record = self.active.get(pair)
                    frames = record.output if record else self.closed.get(pair, ())
                    if (record.epoch if record else frames and frames[-1]["epoch"]) != epoch:
                        records.append({"kind": "expired", "terminal": key, "epoch": epoch})
                        del cursor[key]
                        continue
                    if record:
                        record.last_seen = now
                    records.extend(frame for frame in frames if frame["seq"] > seq)
                    if not record:
                        del cursor[key]
                    elif frames:
                        cursor[key] = epoch, max(seq, frames[-1]["seq"])
                if not records and now < deadline and cursor:
                    self.changed.wait(deadline - now)
                    continue
                deadline = now + HEARTBEAT_SECONDS
            if not records and cursor:
                emit({"kind": "ping"})
            for frame in records:
                emit(frame)

    def shutdown(self):
        with self.changed:
            self.stopping = True
            pending = []
            for key, record in self.active.items():
                record.closing = True
                if record.host is None:
                    pending.append((key, record))
            self.changed.notify_all()
        for key, record in pending:
            self._finish(key, record, 1, "Server stopped.")
