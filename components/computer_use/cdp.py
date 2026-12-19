"""An isolated Chrome DevTools pipe connection."""

import itertools
import json
import os
import queue
import threading
import time

from operating_system.browser import ready

COMMAND_TIMEOUT_SECONDS = 12
PIPE_POLL_MS = 100
PIPE_READ_BYTES = 65536
MAX_MESSAGE_BYTES = 100 * 1024 * 1024


class BrowserError(ValueError):
    """A browser action did not complete."""


class PipeTransport:
    """Chrome's private pair of NUL-delimited DevTools streams."""

    def __init__(self, read_fd, write_fd):
        os.set_blocking(read_fd, False)
        os.set_blocking(write_fd, False)
        self.read_fd = read_fd
        self.write_fd = write_fd
        self.buffer = bytearray()
        self.read_lock = threading.Lock()
        self.write_lock = threading.Lock()
        self.closed = threading.Event()

    def recv(self):
        with self.read_lock:
            if self.closed.is_set():
                raise EOFError
            offset = 0
            while not self.closed.is_set():
                end = self.buffer.find(b"\0", offset)
                if end != -1:
                    message = bytes(self.buffer[:end])
                    del self.buffer[:end + 1]
                    return message
                offset = len(self.buffer)
                if offset >= MAX_MESSAGE_BYTES:
                    raise BrowserError("Chrome sent an oversized automation message.")
                if ready(self.read_fd, PIPE_POLL_MS):
                    chunk = os.read(self.read_fd, min(PIPE_READ_BYTES, MAX_MESSAGE_BYTES - offset))
                    if not chunk:
                        raise EOFError
                    self.buffer.extend(chunk)
            raise EOFError

    def send(self, message):
        data = memoryview(message.encode() + b"\0")
        deadline = time.monotonic() + COMMAND_TIMEOUT_SECONDS
        with self.write_lock:
            if self.closed.is_set():
                raise EOFError
            while data:
                if self.closed.is_set():
                    raise EOFError
                remaining_ms = int((deadline - time.monotonic()) * 1000)
                if remaining_ms <= 0:
                    raise TimeoutError("Chrome stopped reading its automation pipe.")
                if ready(self.write_fd, min(PIPE_POLL_MS, remaining_ms), write=True):
                    try:
                        count = os.write(self.write_fd, data)
                    except BlockingIOError:
                        count = 0
                    if count:
                        data = data[count:]
                    else:
                        time.sleep(0.005)

    def close(self):
        self.closed.set()
        with self.read_lock, self.write_lock:
            if self.read_fd is not None:
                os.close(self.read_fd)
                os.close(self.write_fd)
                self.read_fd = self.write_fd = None
                self.buffer.clear()


class DevTools:
    def __init__(self, transport):
        self.transport = transport
        self.numbers = itertools.count(1)
        self.pending = {}
        self.lock = threading.Lock()
        self.closed = False
        self.reader = threading.Thread(
            target=self._read, name="computer-browser-cdp", daemon=True,
        )
        self.reader.start()

    def _message(self, method, params, session_id, reply=None):
        with self.lock:
            if self.closed:
                raise BrowserError("Chrome closed its automation connection.")
            number = next(self.numbers)
            if reply is not None:
                self.pending[number] = reply
        message = {"id": number, "method": method, "params": params}
        if session_id is not None:
            message["sessionId"] = session_id
        return message

    def command(self, method, params=None, *, session_id=None, timeout_seconds=COMMAND_TIMEOUT_SECONDS):
        reply = queue.Queue(1)
        message = self._message(method, params or {}, session_id, reply.put_nowait)
        try:
            self.transport.send(json.dumps(message))
            answer = reply.get(timeout=timeout_seconds)
        except (OSError, EOFError):
            raise BrowserError("Chrome closed its automation connection.") from None
        except queue.Empty:
            raise BrowserError(f"Chrome did not answer {method} in time.") from None
        finally:
            with self.lock:
                self.pending.pop(message["id"], None)
        if "error" in answer:
            raise BrowserError(answer["error"]["message"])
        return answer.get("result", {})

    def _read(self):
        try:
            while True:
                message = json.loads(self.transport.recv())
                if "id" in message:
                    with self.lock:
                        reply = self.pending.pop(message["id"], None)
                    if reply is not None:
                        reply(message)
        except (OSError, EOFError, ValueError):
            pass
        finally:
            with self.lock:
                self.closed = True
                pending = list(self.pending.values())
                self.pending.clear()
            for reply in pending:
                reply({"error": {"message": "Chrome closed its automation connection."}})

    def close(self):
        try:
            self.transport.close()
        finally:
            self.reader.join(timeout=1)
