"""Session subscriptions, reply drafts, and list notifications."""

import selectors
import socket
import threading
import time
import weakref
from collections import deque

from core.llm import text_since
from server.services import Refused

# A watcher further behind reconnects and reads the log for catch-up.
WATCH_QUEUE_MAX = 2000
# Short-lived signals for the creator's first watch. Never replay these
# on reconnect or to a reader who has already read the turn.
FIRST_WATCH_SECONDS = 15
FIRST_WATCH_MAX = 64
# Bounded diff ring buffer for incremental session/list watches (design rule 12).
LIST_DIFF_MAX = 2000
BEHIND = "behind"
DELETED = "deleted"


class DraftBuffer:
    """One streaming step's text and metadata, shared by its watch signals."""

    def __init__(self, generation, step, draft):
        self.lock = threading.Lock()
        self.generation = generation
        self.step = step
        self.draft_ref = weakref.ref(draft)
        self.after_seq = None
        self.chunks = []
        self.total_len = 0
        self.reasoning = 0
        self.reasoning_chunks = []
        self.calls = ()

    def full_text(self):
        return "".join(self.chunks)

    def slice_since(self, offset):
        return text_since(self.chunks, self.total_len, offset)

    def event(self, offset=None, reasoning_offset=0):
        """Read the text and metadata together while holding the buffer lock."""
        fields = {"step": self.step, "reasoning": self.reasoning, "calls": list(self.calls)}
        if offset is None:
            if self.reasoning:
                fields["reasoning_text"] = "".join(self.reasoning_chunks)
            return {"draft": {**fields, "text": self.full_text()}}
        if self.reasoning > reasoning_offset:
            fields["reasoning_delta"] = text_since(self.reasoning_chunks, self.reasoning, reasoning_offset)
        return {"draft_delta": {
            **fields, "offset": offset, "delta": self.slice_since(offset),
        }}


def _is_draft(event):
    return isinstance(event, DraftBuffer) or "draft" in event


def peer_ready(conn, timeout=0):
    # Watches have one request. Further readability means EOF or a protocol violation.
    with selectors.DefaultSelector() as selector:
        selector.register(conn, selectors.EVENT_READ)
        return bool(selector.select(timeout))


class Watcher:
    """One watching connection's queue: records and events, in order, at
    most `most` of them (design rule 12: every queue has a cap)."""

    def __init__(self, most=None, *, draft_deltas=False, connection=None):
        self.events = deque()
        self.most = WATCH_QUEUE_MAX if most is None else most
        self.ready = threading.Condition()
        self.connection = connection
        self._wake = None
        self.draft_deltas = draft_deltas
        self.draft_cursor = None
        self.after = 0
        # Why the server closes this watch: a `bye` reason, once it does
        self.bye = None

    def put(self, event):
        with self.ready:
            if self.bye is not None:
                return
            # One signal is enough to read everything buffered for a draft.
            if _is_draft(event) and self.events and _is_draft(self.events[-1]):
                self.events[-1] = event
            elif len(self.events) >= self.most:
                # Too far behind: let go, to follow again from the log
                self.events.clear()
                self.bye = BEHIND
            else:
                self.events.append(event)
            self._notify()

    def close(self, reason):
        with self.ready:
            self.bye = self.bye or reason
            self._notify()

    def _notify(self):
        self.ready.notify_all()
        if self._wake is not None:
            # One byte per blocked wait, even for a burst of draft updates.
            self._wake.send(b"\x01")
            self._wake = None

    def listening(self):
        # EOF can arrive while the writer is sending history or a slow draft.
        try:
            return not self.bye and (self.connection is None or not peer_ready(self.connection))
        except (OSError, ValueError):
            return False

    def batches(self):
        """Wait for queued work and peer departure together, without polling."""
        reader, writer = socket.socketpair()
        with reader, writer, selectors.DefaultSelector() as selector:
            writer.setblocking(False)
            selector.register(self.connection, selectors.EVENT_READ)
            selector.register(reader, selectors.EVENT_READ)
            while True:
                # Drain anything queued during the history read before waiting
                # for a new event. A producer can also arrive during delivery.
                yield self.take(0)
                with self.ready:
                    waiting = not (self.events or self.bye)
                    if waiting:
                        self._wake = writer
                try:
                    signals = selector.select(None if waiting else 0)
                finally:
                    with self.ready:
                        self._wake = None
                if any(key.fileobj is self.connection for key, _ in signals):
                    return
                if waiting and signals:
                    reader.recv(1)

    def take(self, timeout):
        """What came since the last take, waiting up to `timeout` for any."""
        with self.ready:
            self.ready.wait_for(lambda: self.events or self.bye, timeout)
            events = list(self.events)
            self.events.clear()
        # Materializing text here keeps it out of the producer's queue lock.
        found = []
        for event in events:
            if isinstance(event, DraftBuffer):
                # A history read may already have caught up to the draft's record.
                if event.after_seq is not None and event.after_seq < self.after:
                    continue
                event = self._take_draft(event)
                if event is None:
                    continue
            elif "record" in event or "settled" in event:
                self.draft_cursor = None
                record = event.get("record")
                seq = getattr(record, "seq", None) if record is not None else None
                if isinstance(seq, int) and seq > self.after:
                    self.after = seq
            found.append(event)
        return found

    def _take_draft(self, buffer):
        with buffer.lock:
            cursor = (buffer.generation, buffer.step, buffer.total_len,
                      buffer.reasoning, buffer.calls)
            if cursor == self.draft_cursor:
                return None
            offset = None
            reasoning_offset = 0
            if self.draft_deltas and self.draft_cursor is not None:
                sent_generation, sent_step, sent_offset, sent_reasoning, _ = self.draft_cursor
                if (sent_generation, sent_step) == (buffer.generation, buffer.step):
                    offset = sent_offset
                    reasoning_offset = sent_reasoning
            event = buffer.event(offset, reasoning_offset)
            self.draft_cursor = cursor
            return event


class WatcherHub:
    def __init__(self, runtime=None, *, list_diff_max=LIST_DIFF_MAX):
        self.runtime = runtime
        self.list_version = 0
        self.list_changed = threading.Condition()
        self.list_diffs = deque(maxlen=list_diff_max)
        self._wait_listeners_lock = threading.Lock()
        self._wait_listeners = {}

    def add_wait_listener(self, listener):
        """Register a lock-free wait listener and return an opaque removal token."""
        token = object()
        with self._wait_listeners_lock:
            self._wait_listeners[token] = listener
        return token

    def remove_wait_listener(self, token):
        """Remove a previously registered wait listener by its opaque token."""
        with self._wait_listeners_lock:
            self._wait_listeners.pop(token, None)

    def _notify_waiters(self, sids):
        if not sids:
            return
        with self._wait_listeners_lock:
            listeners = tuple(self._wait_listeners.values())
        for listener in listeners:
            listener(sids)

    def notify_list_changed(self, changed_sids=()):
        if not changed_sids:
            return
        touched = frozenset(changed_sids)
        with self.list_changed:
            self.list_version += 1
            self.list_diffs.append((self.list_version, touched))
            self.list_changed.notify_all()
        self._notify_waiters(touched)

    def list_changes_since(self, since_version):
        """Return `(current_version, touched_sids_or_None)`.

        `touched` is `None` when `since_version` fell past the bounded diff
        ring buffer (`LIST_DIFF_MAX`) and the caller must resync in full.
        """
        with self.list_changed:
            current = self.list_version
            if current <= since_version:
                return current, frozenset()
            if not self.list_diffs:
                return current, None
            oldest_version = self.list_diffs[0][0]
            if since_version < oldest_version - 1:
                return current, None
            touched = set()
            for ver, sids in self.list_diffs:
                if ver > since_version:
                    touched.update(sids)
            return current, frozenset(touched)

    def wait_list(self, version, timeout):
        """The list's version once it passes `version`, or after `timeout`."""
        with self.list_changed:
            self.list_changed.wait_for(
                lambda: self.list_version != version, timeout
            )
            return self.list_version

    def meter(self, sid, log=None):
        """Publish changes to the current branch's cached context meter."""
        runtime = self.runtime
        state = runtime.state(sid)
        before = state.meter
        now = runtime.context_meter(sid, log=log)
        state.meter = now
        if now is not None and now != before:
            runtime.publish(sid, {"context": now})

    def draft(self, sid, step, draft):
        """Buffer new text and signal the watchers until a record ends the draft."""
        state = self.runtime.state(sid)
        reasoning = draft.reasoning_length
        calls = tuple(call["name"] for _, call in sorted(draft.calls.items()))
        while True:
            previous = state.draft
            buffer = previous
            if buffer is None or buffer.step != step or buffer.draft_ref() is not draft:
                buffer = DraftBuffer(state.draft_generation + 1, step, draft)
            with buffer.lock:
                text = draft.content_since(buffer.total_len)
                summary = draft.reasoning_since(buffer.reasoning)
                with state.watch_lock:
                    if state.draft is not previous:
                        # A side record ended the draft while the text was sliced.
                        continue
                    if text:
                        buffer.chunks.append(text)
                        buffer.total_len += len(text)
                    if summary:
                        buffer.reasoning_chunks.append(summary)
                    buffer.reasoning = reasoning
                    buffer.calls = calls
                    if buffer is not previous:
                        buffer.after_seq = state.last_record_seq
                        state.draft = buffer
                        state.draft_generation = buffer.generation
                    self._publish(state, buffer)
                    return

    def current_draft(self, sid):
        """The draft event of the reply streaming in now, or None."""
        state = self.runtime.states.get(sid)
        buffer = None if state is None else state.draft
        if buffer is not None:
            with buffer.lock:
                return buffer.event()
        return None

    def live_audience(self, sid, turn_seq):
        """Bind work for this turn to its original listeners, including the
        reserved first subscription. A later reconnect cannot revive it.
        """
        state = self.runtime.state(sid)
        with state.watch_lock:
            tokens = tuple(state.watchers) or (state.first_watch_token,)

        def listening():
            with state.watch_lock:
                if state.first_watch_token is not None:
                    opening = state.opening_events
                    return opening is None or (opening[0] == turn_seq and time.monotonic() < opening[1])
                watchers = state.watchers
            # Probe sockets outside the session lock, then confirm membership.
            for token in tokens:
                watcher = watchers.get(token)
                if watcher and watcher.listening():
                    with state.watch_lock:
                        if state.watchers.get(token) is watcher:
                            return True
            return False

        return listening

    def subscribe(self, sid, *, after=0, draft_deltas=False, connection=None):
        """Subscribe before reading the log and seed the opening draft in order."""
        runtime = self.runtime
        if runtime.store.session(sid) is None:
            raise Refused(f"no session {sid!r}")
        watcher = Watcher(draft_deltas=draft_deltas, connection=connection)
        state = runtime.state(sid)
        with state.watch_lock:
            token = state.first_watch_token or object()
            state.first_watch_token = None
            if state.opening_events is not None:
                seq, expires, events = state.opening_events
                state.opening_events = None
                if after < seq and time.monotonic() < expires:
                    for event in events:
                        watcher.put(event)
                else:
                    # This watch missed the opening burst.
                    token = object()
            state.watchers = {**state.watchers, token: watcher}
            if state.draft is not None:
                # Taking the signal captures the snapshot and its cursor together.
                watcher.put(state.draft)
        return token, watcher

    def unsubscribe(self, sid, token):
        runtime = self.runtime
        state = runtime.states.get(sid)
        if state is None:
            return
        with state.watch_lock:
            state.watchers = {k: w for k, w in state.watchers.items() if k is not token}

    def publish(self, sid, event, *, turn_seq=None):
        runtime = self.runtime
        state = runtime.states.get(sid)
        if state is not None:
            with state.watch_lock:
                if (record := event.get("record")) is not None:
                    state.draft = None
                    state.last_record_seq = record.seq
                if turn_seq is not None and state.first_watch_token is not None:
                    now = time.monotonic()
                    if state.opening_events is None or state.opening_events[0] != turn_seq:
                        state.opening_events = (turn_seq, now + FIRST_WATCH_SECONDS, [])
                    _, expires, events = state.opening_events
                    if now >= expires or len(events) >= FIRST_WATCH_MAX:
                        state.opening_events = None
                        state.first_watch_token = None
                    else:
                        events.append(event)
                self._publish(state, event)
        self._notify_waiters((sid,))

    def _publish(self, state, event):
        for watcher in state.watchers.values():
            watcher.put(event)

    def close_watchers(self, reason):
        """Every watch ends with a `bye` and its reason."""
        runtime = self.runtime
        for _, state in runtime.all_states():
            for watcher in state.watchers.values():
                watcher.close(reason)

    def forget(self, sid):
        """A deleted session's state let go of: its watches end with a `bye`
        "deleted", its harness and draft go with it."""
        runtime = self.runtime
        with runtime.door:
            state = runtime.states.pop(sid, None)
        if state is not None:
            for watcher in state.watchers.values():
                watcher.close(DELETED)
        self._notify_waiters((sid,))
