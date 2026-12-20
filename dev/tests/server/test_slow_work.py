"""Design rule 12, the server's side: slow work blocks nobody. Nothing slow
runs under the runtime's door or a session's own lock (a delete's trash, a
rewind's harness), and no service is asked anything under either, so a
service that asks the runtime back can't hang it."""

import json
import socket
import threading
import time

from core import entries, timeline
from dev.evalkit.scripted import ScriptedModel
from paths import Paths
from server import runtime as rt
from server import server as server_module
from server import trash
from server.services import Service
from test_rewind_and_fork import run_until_idle, send, two_turns
from test_server import send as socket_send, server as server


class OwnedLock:
    """A lock of the runtime's, knowing which thread holds it."""

    def __init__(self):
        self.inner = threading.Lock()
        self.owner = None

    def acquire(self, blocking=True, timeout=-1):
        got = self.inner.acquire(blocking, timeout)
        if got:
            self.owner = threading.get_ident()
        return got

    def release(self):
        self.owner = None
        self.inner.release()

    __enter__ = acquire

    def __exit__(self, *exc):
        self.release()

    def locked(self):
        return self.inner.locked()

    def held_here(self):
        return self.owner == threading.get_ident()


class Watchful(Service):
    """A service that checks it is never asked under the runtime's door or a
    session's own lock, and asks the runtime back as the subagents' service
    does (turn_busy)."""

    name = "watchful"

    def __init__(self):
        self.asked_under_lock = []

    def check(self, what, sid=None):
        held = self.runtime.door.held_here() or any(
            state.lock.held_here() for _, state in list(self.runtime.states.items()))
        if held:
            self.asked_under_lock.append(what)
            return
        if sid is not None:
            self.runtime.turn_busy(sid)

    def busy_with(self):
        self.check("busy_with")
        return {}

    def refuse_delete(self, sid):
        self.check("refuse_delete", sid)

    def refuse_rewind(self, sid):
        self.check("refuse_rewind", sid)

    def session_files(self, sid):
        self.check("session_files")
        return []

    def settled(self, sid):
        self.check("settled", sid)
        return {}


def watched(runtime):
    runtime.door = OwnedLock()
    runtime.activity = threading.Condition(runtime.door)
    runtime.make_lock = OwnedLock
    for _, state in runtime.all_states():
        state.lock = OwnedLock()
    service = Watchful()
    service.attach(runtime)
    runtime.services[service.name] = service
    return service


def test_no_service_is_asked_anything_under_the_runtimes_lock(make_runtime):
    runtime, _, sid = two_turns(make_runtime)
    service = watched(runtime)
    runtime.rewind(sid, runtime.rewind_points(sid)[0]["seq"])
    runtime.close_if_idle()
    runtime.accepting = True
    runtime.delete(sid)
    assert service.asked_under_lock == []


def test_a_slow_delete_lets_another_session_send_meanwhile(make_runtime,
                                                         monkeypatch):
    runtime, _, sid = two_turns(make_runtime)
    other = send(runtime, "q")["session"]
    run_until_idle(runtime)
    moving, done = threading.Event(), threading.Event()
    move = trash.move

    def slow(paths, files):
        moving.set()
        done.wait(10)
        return move(paths, files)

    monkeypatch.setattr(trash, "move", slow)
    deleting = threading.Thread(target=runtime.delete, args=(sid,))
    deleting.start()
    try:
        assert moving.wait(5)
        started = time.monotonic()
        sent = send(runtime, "again", session=other)
        assert time.monotonic() - started < 1
        assert sent["handled_as"] == "started"
        # The session being deleted takes no turn meanwhile
        assert runtime.turn_busy(sid)
    finally:
        done.set()
        deleting.join(10)
    run_until_idle(runtime)
    assert runtime.store.session(sid) is None


def test_a_watcher_too_far_behind_is_let_go_not_grown():
    watcher = rt.Watcher(most=3)
    # Drafts replace each other and never fill it
    for step in range(10):
        watcher.put({"draft": {"step": step}})
    watcher.put({"record": {"seq": 1}})
    assert watcher.bye is None and len(watcher.events) == 2
    for seq in range(2, 10):
        watcher.put({"record": {"seq": seq}})
    assert watcher.bye == rt.BEHIND and not watcher.events
    # A stop after says nothing new: the watch ends as it was let go
    watcher.close("stopped")
    assert watcher.bye == rt.BEHIND


def test_a_watch_whose_client_reads_nothing_is_let_go(server, monkeypatch):
    monkeypatch.setattr(server_module, "WATCH_SEND_SECONDS", 0.5)
    server.models["q"] = ScriptedModel([{"content": "one"}])
    sid = socket_send("q")["session"]
    runtime = server.runtime
    assert runtime.wait(timeout=10)
    from protocol import version

    stalled = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stalled.connect(str(Paths().socket))
    stalled.sendall((json.dumps({
        "message": "session/watch", "protocol": version.PROTOCOL,
        "id": "w1", "session": sid,
    }) + "\n").encode())
    try:
        deadline = time.monotonic() + 5
        while not runtime.watchers.get(sid) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert runtime.watchers.get(sid)
        # More than a socket's buffers hold, never read
        for seq in range(1000, 1400):
            note = entries.root("note", "system", text="x" * 4000)
            runtime.publish(sid, {"record": timeline.LogRecord(seq, note)})
        deadline = time.monotonic() + 10
        while runtime.watchers.get(sid) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not runtime.watchers.get(sid)
    finally:
        stalled.close()


def test_no_query_or_commit_runs_under_the_door(make_runtime):
    runtime, _, sid = two_turns(make_runtime)
    watched(runtime)
    under = []
    store = runtime.store

    def checked(name, work):
        def through(*args, **kwargs):
            if runtime.door.held_here():
                under.append(name)
            return work(*args, **kwargs)
        return through

    store.query = checked("query", store.query)
    store.write = checked("write", store.write)
    other = send(runtime, "q")["session"]
    send(runtime, "again", session=sid)
    run_until_idle(runtime)
    runtime.sessions()
    runtime.busy_with()
    runtime.services["context"].compact(sid)
    run_until_idle(runtime)
    runtime.delete(other)
    assert under == []


def test_a_message_to_one_session_never_waits_on_anothers(make_runtime):
    runtime, _, sid = two_turns(make_runtime)
    other = send(runtime, "q")["session"]
    run_until_idle(runtime)
    held, done = threading.Event(), threading.Event()

    def hold():
        # The session's own lock held, as over a slow commit of its row
        with runtime.state(sid).lock:
            held.set()
            done.wait(10)

    holder = threading.Thread(target=hold)
    holder.start()
    try:
        assert held.wait(5)
        started = time.monotonic()
        sent = send(runtime, "again", session=other)
        assert time.monotonic() - started < 1
        assert sent["handled_as"] == "started"
    finally:
        done.set()
        holder.join(10)
    run_until_idle(runtime)
