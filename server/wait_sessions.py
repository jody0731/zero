"""Zero-thread multiplexed waiter registry for `session/wait_sessions`.

One server-owned selector thread monitors all parked `session/wait_sessions`
connections (0 OS threads per parked waiter), waking immediately on durable
session updates via a non-blocking socketpair, client EOF, timeout, or server
shutdown. All socket reads and writes remain strictly non-blocking on the
selector loop so a slow reader never stalls other waiters.
"""

import math
import selectors
import socket
import threading
import time
import traceback
from dataclasses import dataclass

from server.services import Refused

DEFAULT_WAIT_FOR = "turn_settled"
WAIT_FOR_VALUES = ("turn_settled", "any_event")
DEFAULT_TIMEOUT_SECONDS = 300.0
MAX_TIMEOUT_SECONDS = 3600.0
REPLY_SEND_TIMEOUT_SECONDS = 5.0
SHUTDOWN_FLUSH_SECONDS = 0.5


def parse_wait_sessions_request(request):
    """Validate and normalize a `session/wait_sessions` request.

    Returns `(entries, wait_for, timeout_seconds, keeps_server_up, allow_missing)`
    where `entries` is a tuple of `(session_id, after_seq_or_None)` pairs
    deduplicated by `session_id` (preserving first-seen order and minimum cursor).
    """
    raw_sessions = request.get("sessions")
    if not isinstance(raw_sessions, list) or not raw_sessions:
        raise Refused("sessions must be a nonempty list of session cursors.")
    order = []
    cursors = {}
    for item in raw_sessions:
        if not isinstance(item, dict):
            raise Refused("each entry in sessions must be an object.")
        extra_keys = set(item) - {"session_id", "after_seq"}
        if extra_keys:
            bad = ", ".join(sorted(extra_keys))
            raise Refused(f"unexpected field in sessions entry: {bad}.")
        sid = item.get("session_id")
        if not isinstance(sid, str) or not sid.strip():
            raise Refused("each sessions entry needs a nonempty session_id string.")
        after_seq = item.get("after_seq")
        if after_seq is not None and (type(after_seq) is not int or after_seq < 0):
            raise Refused("after_seq must be a nonnegative integer or null.")
        if sid not in cursors:
            order.append(sid)
            cursors[sid] = after_seq
        else:
            prev = cursors[sid]
            prev_val = 0 if prev is None else prev
            curr_val = 0 if after_seq is None else after_seq
            if curr_val < prev_val or (curr_val == 0 and prev is not None and after_seq is None):
                cursors[sid] = after_seq
    wait_for = request.get("wait_for", DEFAULT_WAIT_FOR)
    if wait_for is None:
        wait_for = DEFAULT_WAIT_FOR
    if not isinstance(wait_for, str) or wait_for not in WAIT_FOR_VALUES:
        raise Refused(f"wait_for must be one of {', '.join(WAIT_FOR_VALUES)}.")
    timeout_seconds = request.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS)
    if timeout_seconds is None:
        timeout_seconds = DEFAULT_TIMEOUT_SECONDS
    if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float)):
        raise Refused("timeout_seconds must be a number between 0 and 3600.")
    timeout_seconds = float(timeout_seconds)
    if not math.isfinite(timeout_seconds) or timeout_seconds < 0 or timeout_seconds > MAX_TIMEOUT_SECONDS:
        raise Refused("timeout_seconds must be a finite number between 0 and 3600.")
    keeps_server_up = request.get("keeps_server_up", True)
    if not isinstance(keeps_server_up, bool):
        raise Refused("keeps_server_up is true or false.")
    allow_missing = request.get("allow_missing", False)
    if not isinstance(allow_missing, bool):
        raise Refused("allow_missing is true or false.")
    entries = tuple((sid, cursors[sid]) for sid in order)
    return entries, wait_for, timeout_seconds, keeps_server_up, allow_missing


@dataclass
class ParkedWaiter:
    """One detached `session/wait_sessions` connection owned by WaitRegistry."""

    conn: socket.socket
    protocol: int
    entries: tuple
    wait_for: str
    deadline: float
    on_done: object
    unknown_fields: tuple = ()
    waiter_id: int = 0
    write_buf: object = None
    write_deadline: float = 0.0
    _done: bool = False
    custom_evaluate: object = None
    custom_timeout_reply: object = None
    custom_encode: object = None

    def finish_once(self):
        if not self._done:
            self._done = True
            self.on_done()


class WaitRegistry:
    """Multiplexes all parked `session/wait_sessions` sockets on one selector thread."""

    def __init__(self, evaluate, encode_reply, *, write_timeout_seconds=REPLY_SEND_TIMEOUT_SECONDS):
        self._evaluate = evaluate
        self._encode_reply = encode_reply
        self._write_timeout_seconds = float(write_timeout_seconds)
        # Leaf lock: never acquired around state.lock, store I/O, or socket writes.
        self._lock = threading.Lock()
        self._wake_r = None
        self._wake_w = None
        self._selector = None
        # Owned exclusively by the selector loop thread.
        self._waiters = {}
        self._writing = {}
        self._by_sid = {}
        # Shared producer queues guarded only by self._lock.
        self._pending_add = []
        self._dirty_sids = set()
        self._wake_pending = False
        self._closed = False
        self._stop_reason = None
        self._thread = None
        self._next_id = 0

    def _ring_locked(self):
        if not self._wake_pending and self._wake_w is not None:
            self._wake_pending = True
            try:
                self._wake_w.send(b"\x01")
            except OSError:
                pass

    def _ensure_started_locked(self):
        if self._thread is None and not self._closed:
            wake_r, wake_w = socket.socketpair()
            selector = None
            try:
                wake_r.setblocking(False)
                wake_w.setblocking(False)
                selector = selectors.DefaultSelector()
                selector.register(wake_r, selectors.EVENT_READ, data=None)
                self._wake_r = wake_r
                self._wake_w = wake_w
                self._selector = selector
                thread = threading.Thread(
                    target=self._loop,
                    name="zero-wait-sessions",
                    daemon=True,
                )
                thread.start()
            except BaseException:
                self._wake_r = None
                self._wake_w = None
                self._selector = None
                if selector is not None:
                    try:
                        selector.close()
                    except OSError:
                        pass
                for sock in (wake_r, wake_w):
                    try:
                        sock.close()
                    except OSError:
                        pass
                raise
            # Assign _thread only after start() succeeds so close() never joins an unstarted thread.
            self._thread = thread

    def notify(self, sids):
        """Record modified session ids and wake the selector thread without I/O or locks."""
        if not sids:
            return
        with self._lock:
            if self._closed or self._thread is None:
                return
            self._dirty_sids.update(sids)
            self._ring_locked()

    def park(self, waiter):
        """Transfer ownership of `waiter` to the selector loop.

        Returns `(True, None)` once owned, or `(False, reason)` if closed.
        """
        with self._lock:
            if self._closed:
                return False, self._stop_reason or "stopped"
            self._ensure_started_locked()
            self._next_id += 1
            waiter.waiter_id = self._next_id
            # Only enqueue the new waiter; do NOT mark its sessions dirty for
            # existing waiters (avoids O(N^2) re-evaluations on mass parking).
            self._pending_add.append(waiter)
            self._ring_locked()
            return True, None

    def close(self, reason="stopped"):
        """Signal the selector thread to send `bye`, close sockets, and release FDs."""
        with self._lock:
            if not self._closed:
                self._closed = True
                self._stop_reason = reason
            thread = self._thread
            if thread is not None:
                self._ring_locked()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5.0)

    def _close_loop_resources(self):
        """Release selector and wakeup sockets strictly on the loop thread."""
        with self._lock:
            selector = self._selector
            wake_r = self._wake_r
            wake_w = self._wake_w
            self._selector = None
            self._wake_r = None
            self._wake_w = None
        if selector is not None:
            try:
                selector.close()
            except OSError:
                pass
        for sock in (wake_r, wake_w):
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass

    @staticmethod
    def _bye_reply(reason, unknown_fields=()):
        reply = {
            "ok": False,
            "bye": reason,
            "error": f"ZERO's server stopped ({reason}).",
        }
        if unknown_fields:
            reply["unknown_fields"] = list(unknown_fields)
        return reply

    def _register_waiter(self, waiter):
        try:
            waiter.conn.setblocking(False)
            self._selector.register(waiter.conn, selectors.EVENT_READ, data=waiter)
        except (OSError, ValueError):
            self._close_waiter_socket(waiter)
            return False
        self._waiters[waiter.waiter_id] = waiter
        for sid, _ in waiter.entries:
            self._by_sid.setdefault(sid, set()).add(waiter.waiter_id)
        return True

    def _unindex_waiter(self, waiter):
        self._waiters.pop(waiter.waiter_id, None)
        for sid, _ in waiter.entries:
            bucket = self._by_sid.get(sid)
            if bucket is not None:
                bucket.discard(waiter.waiter_id)
                if not bucket:
                    self._by_sid.pop(sid, None)

    def _unregister_selector(self, conn):
        if self._selector is None:
            return
        try:
            self._selector.unregister(conn)
        except (KeyError, ValueError, OSError):
            pass

    @staticmethod
    def _close_waiter_socket(waiter):
        try:
            waiter.conn.close()
        except OSError:
            pass
        waiter.finish_once()

    def _drop_waiter(self, waiter):
        self._unindex_waiter(waiter)
        self._writing.pop(waiter.waiter_id, None)
        self._unregister_selector(waiter.conn)
        self._close_waiter_socket(waiter)

    def _begin_write(self, waiter, reply, *, registered=True, write_timeout=None):
        """Start a strictly non-blocking reply write; register EVENT_WRITE if buffered."""
        if waiter.unknown_fields and "unknown_fields" not in reply:
            reply = {**reply, "unknown_fields": list(waiter.unknown_fields)}
        self._unindex_waiter(waiter)
        try:
            encoder = waiter.custom_encode or self._encode_reply
            payload = encoder(reply, waiter.protocol)
        except Exception:
            traceback.print_exc()
            self._drop_waiter(waiter)
            return
        try:
            waiter.conn.setblocking(False)
            sent = waiter.conn.send(payload)
        except BlockingIOError:
            sent = 0
        except OSError:
            self._drop_waiter(waiter)
            return
        if sent >= len(payload):
            self._drop_waiter(waiter)
            return
        waiter.write_buf = memoryview(payload)[sent:]
        budget = (
            self._write_timeout_seconds
            if write_timeout is None
            else float(write_timeout)
        )
        waiter.write_deadline = time.monotonic() + budget
        try:
            if registered:
                self._selector.modify(waiter.conn, selectors.EVENT_WRITE, data=waiter)
            else:
                self._selector.register(waiter.conn, selectors.EVENT_WRITE, data=waiter)
        except (KeyError, ValueError, OSError):
            self._drop_waiter(waiter)
            return
        self._writing[waiter.waiter_id] = waiter

    def _flush_write(self, waiter):
        buf = waiter.write_buf
        if buf is None or len(buf) == 0:
            self._drop_waiter(waiter)
            return
        try:
            sent = waiter.conn.send(buf)
        except BlockingIOError:
            return
        except OSError:
            self._drop_waiter(waiter)
            return
        if sent <= 0:
            self._drop_waiter(waiter)
            return
        if sent >= len(buf):
            self._drop_waiter(waiter)
            return
        waiter.write_buf = buf[sent:]

    def _safe_evaluate(self, waiter):
        try:
            if waiter.custom_evaluate is not None:
                return waiter.custom_evaluate()
            return self._evaluate(waiter.entries, waiter.wait_for), None
        except Exception as exc:
            traceback.print_exc()
            return None, {"ok": False, "error": f"internal error: {type(exc).__name__}"}

    def _drain_pending(self):
        with self._lock:
            while True:
                try:
                    if not self._wake_r.recv(4096):
                        break
                except BlockingIOError:
                    break
                except OSError:
                    break
            self._wake_pending = False
            added = list(self._pending_add)
            self._pending_add.clear()
            dirty = set(self._dirty_sids)
            self._dirty_sids.clear()
            closed = self._closed
            stop_reason = self._stop_reason
        return added, dirty, closed, stop_reason

    def _drain_shutdown_writes(self, deadline):
        """Flush buffered non-blocking shutdown `bye` writes up to `deadline`."""
        while self._writing:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                events = self._selector.select(timeout=remaining)
            except OSError:
                break
            for key, mask in events:
                waiter = key.data
                if waiter is None or waiter.waiter_id not in self._writing:
                    continue
                if mask & selectors.EVENT_WRITE:
                    self._flush_write(waiter)

    def _next_select_timeout(self):
        deadlines = [
            waiter.deadline for waiter in self._waiters.values()
            if math.isfinite(waiter.deadline)
        ]
        deadlines.extend(waiter.write_deadline for waiter in self._writing.values())
        if not deadlines:
            return None
        # Cap each select sleep so huge finite deadlines never overflow OS select().
        return min(60.0, max(0.0, min(deadlines) - time.monotonic()))

    def _loop(self):
        try:
            while True:
                timeout = self._next_select_timeout()
                try:
                    events = self._selector.select(timeout=timeout)
                except OSError:
                    if self._closed:
                        break
                    continue

                added, dirty, closed, stop_reason = self._drain_pending()

                if closed:
                    reason = stop_reason or "stopped"
                    flush_deadline = time.monotonic() + SHUTDOWN_FLUSH_SECONDS
                    for waiter in added:
                        self._begin_write(
                            waiter,
                            self._bye_reply(reason, waiter.unknown_fields),
                            registered=False,
                            write_timeout=SHUTDOWN_FLUSH_SECONDS,
                        )
                    for waiter in list(self._waiters.values()):
                        self._begin_write(
                            waiter,
                            self._bye_reply(reason, waiter.unknown_fields),
                            registered=True,
                            write_timeout=SHUTDOWN_FLUSH_SECONDS,
                        )
                    self._drain_shutdown_writes(flush_deadline)
                    break

                added_ids = set()
                for waiter in added:
                    if self._register_waiter(waiter):
                        added_ids.add(waiter.waiter_id)

                # Handle non-blocking writes and client EOF / framing errors.
                for key, mask in events:
                    waiter = key.data
                    if waiter is None:
                        continue
                    if waiter.waiter_id in self._writing:
                        if mask & selectors.EVENT_WRITE:
                            self._flush_write(waiter)
                        continue
                    if waiter.waiter_id not in self._waiters:
                        continue
                    if mask & selectors.EVENT_READ:
                        try:
                            chunk = waiter.conn.recv(1)
                        except BlockingIOError:
                            continue
                        except OSError:
                            self._drop_waiter(waiter)
                            continue
                        if not chunk or chunk:
                            self._drop_waiter(waiter)

                # Evaluate newly registered waiters individually plus waiters
                # indexed under genuinely dirty session ids.
                candidate_ids = set(added_ids)
                for sid in dirty:
                    candidate_ids.update(self._by_sid.get(sid, ()))

                for wid in list(candidate_ids):
                    waiter = self._waiters.get(wid)
                    if waiter is None:
                        continue
                    ready, err = self._safe_evaluate(waiter)
                    if err is not None:
                        self._begin_write(waiter, err)
                    elif ready:
                        if waiter.custom_evaluate is not None:
                            self._begin_write(waiter, ready)
                        else:
                            self._begin_write(
                                waiter,
                                {"ok": True, "timed_out": False, "ready": ready},
                            )

                # Expire waiters and slow writers whose deadlines elapsed.
                now = time.monotonic()
                for waiter in list(self._waiters.values()):
                    if now < waiter.deadline:
                        continue
                    ready, err = self._safe_evaluate(waiter)
                    if err is not None:
                        self._begin_write(waiter, err)
                    elif ready:
                        if waiter.custom_evaluate is not None:
                            self._begin_write(waiter, ready)
                        else:
                            self._begin_write(
                                waiter,
                                {"ok": True, "timed_out": False, "ready": ready},
                            )
                    elif waiter.custom_timeout_reply is not None:
                        try:
                            timeout_reply = waiter.custom_timeout_reply()
                        except Exception as exc:
                            traceback.print_exc()
                            timeout_reply = {
                                "ok": False,
                                "error": f"internal error: {type(exc).__name__}",
                            }
                        self._begin_write(waiter, timeout_reply)
                    else:
                        self._begin_write(
                            waiter,
                            {"ok": True, "timed_out": True, "ready": []},
                        )

                for waiter in list(self._writing.values()):
                    if now >= waiter.write_deadline:
                        self._drop_waiter(waiter)
        finally:
            # Drain any waiters still queued or active so every connection
            # releases its socket and invokes on_done() exactly once.
            with self._lock:
                leftover = list(self._pending_add)
                self._pending_add.clear()
            for waiter in leftover:
                self._close_waiter_socket(waiter)
            for waiter in list(self._waiters.values()):
                self._drop_waiter(waiter)
            for waiter in list(self._writing.values()):
                self._drop_waiter(waiter)
            self._close_loop_resources()
