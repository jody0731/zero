"""Live records, inbox controls, parked asks, and the boot repair's new cases."""

import json
import queue
import socket
import threading
import time
from tempfile import TemporaryFile
from types import SimpleNamespace

import pytest

from core import entries, replay, timeline
from helpers import ASK_ALL, assert_history_valid, attach_ask_when, unsent

from client.connection import request
from core.loop import Session
from components.permissions.modes import MODES
from protocol import entries as wire_entries
from protocol.version import PROTOCOL
from dev.evalkit.scripted import ScriptedModel
from server import replies
from server.server import Server
from sessions.lock import SessionLock
from test_control import wait_for
from helpers import bash
from test_runtime import log_of, run_until_idle, send
from test_runtime_resume import cut_off
from test_server import send as socket_send, server


class Watch:
    def __init__(self, paths, sid, after=0, asks=False, protocol=PROTOCOL):
        self.socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.socket.connect(str(paths.socket))
        self.socket.sendall((json.dumps({
            "message": "session/watch", "session": sid, "after": after, "asks": asks,
            "protocol": protocol,
        }) + "\n").encode())
        self.events = queue.Queue()
        self.seen = []
        self.thread = threading.Thread(target=self.read, daemon=True)
        self.thread.start()

    def read(self):
        try:
            with self.socket.makefile(encoding="utf-8") as stream:
                for line in stream:
                    self.events.put(json.loads(line))
        except OSError:
            pass

    def until(self, predicate, timeout=5):
        deadline = time.monotonic() + timeout
        while True:
            event = self.events.get(timeout=max(0, deadline - time.monotonic()))
            self.seen.append(event)
            if predicate(event):
                return event

    def close(self):
        try:
            self.socket.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.socket.close()
        self.thread.join(5)
        assert not self.thread.is_alive()


class Held(ScriptedModel):
    def __init__(self, script):
        super().__init__(script)
        self.entered = threading.Event()
        self.release = threading.Event()

    def create(self, *args, **kwargs):
        if not self.calls:
            self.entered.set()
            assert self.release.wait(5)
        return super().create(*args, **kwargs)


def records_of(watch):
    """What a watch saw of the log; `settled` events come between."""
    return [e["record"] for e in watch.seen if "record" in e]


def ended(event):
    return wire_entries.entry_type(event.get("record")) == "sessions/turn_end"


def test_watch_replays_in_order_then_follows_and_honors_after(server, paths):
    model = Held([{"content": "first"}, {"content": "second"}])
    server.models["q"] = model
    sid = socket_send("q")["session"]
    assert model.entered.wait(5)
    first = Watch(paths, sid)
    second = None
    try:
        user = first.until(
            lambda e: wire_entries.entry_type(e.get("record")) == "chat/user_message"
        )
        after = user["record"]["seq"]
        second = Watch(paths, sid, after=after)
        wait_for(lambda: len(server.runtime.watchers.get(sid, {})) == 2)
        model.release.set()
        first.until(ended)
        second.until(ended)
        records = replies.records(log_of(paths, sid))
        assert records_of(first) == records
        assert records_of(second) == [
            r for r in records if r["seq"] > after
        ]
        assert server.runtime.wait(timeout=5)
        socket_send("follow up", session=sid)
        first.until(ended)
        second.until(ended)
        assert records_of(first) == replies.records(log_of(paths, sid))
    finally:
        model.release.set()
        first.close()
        if second:
            second.close()


def test_read_and_watch_share_the_public_projection(server, paths):
    runtime = server.runtime
    sid = "public"
    runtime.store.admit("turn", sid, "user", "cli", {"text": "Work"}, new_session={
        "title": "Work", "source": "cli", "model": "fixture", "mode": "workspace", "network": "on",
    })
    log = runtime.log(sid)
    log.append("session", system_prompt="Internal prompt", model="fixture",
               mode="workspace", settings={"thinking_effort": "high"})
    log.append("user", source="cli", text="Visible question",
               undeclared="hidden sentinel")
    log.append("future/plugin", undeclared="hidden sentinel")
    log.append("turn_end", outcome="answered", answer="Visible answer", inbox="turn")
    [turn] = runtime.store.rows(sid)
    runtime.store.finish(turn["arrival"], sid, "idle")
    received = request(paths.socket, {
        "message": "session/read", "session": sid, "protocol": PROTOCOL,
    })
    assert received["ok"], received
    assert "hidden sentinel" not in json.dumps(received)
    assert all("entry" in row and "type" not in row for row in received["records"])
    watcher = Watch(paths, sid, protocol=PROTOCOL)
    try:
        watcher.until(ended)
        assert records_of(watcher) == received["records"]
    finally:
        watcher.close()


def test_send_to_a_running_session_delivers_a_steer_once(server, paths):
    model = Held([{"content": "old"}, {"content": "steered answer"}])
    server.models["q"] = model
    sid = socket_send("q")["session"]
    assert model.entered.wait(5)
    reply = socket_send("more", session=sid, id="steer", source="web")
    assert reply["admitted"]
    assert not socket_send("more", session=sid, id="steer")["ok"]
    assert not socket_send("more", session=sid, id="steer", source="web")["admitted"]
    model.release.set()
    assert server.runtime.wait(timeout=5)
    records = log_of(paths, sid)
    steers = [r for r in records if r.entry.get("steer")]
    assert len(steers) == 1
    assert steers[0].entry.get("inbox") == "steer"
    assert steers[0].entry.get("source") == "web"
    assert records[-1].entry.get("answer") == "steered answer"
    assert unsent(model.calls[1][-1]) == {
        "role": "user", "content": f"{replay.MID_TURN}\nmore",
    }
    assert all(r["status"] == "done" for r in server.runtime.store.rows(sid))
    assert_history_valid(replay.replay(records))


def test_socket_stop_is_durable_and_ends_the_command(server, paths, tmp_path):
    server.models["q"] = ScriptedModel([
        bash("echo started > started; sleep 30; echo bad > survived")
    ])
    sid = socket_send("q")["session"]
    wait_for(lambda: (tmp_path / "workspace/started").exists())
    reply = request(paths.socket, {
        "message": "session/stop", "protocol": PROTOCOL,
        "id": "stop-id", "session": sid, "source": "phone",
    })
    assert reply == {
        "ok": True, "stopped": True, "withdrawn": [],
        "stopped_descendants": [], "settled": True,
    }
    assert server.runtime.wait(timeout=5)
    rows = server.runtime.store.rows(sid)
    assert [(r["kind"], r["status"]) for r in rows] == [
        ("user", "done"), ("stop", "done")
    ]
    records = log_of(paths, sid)
    assert records[-1].entry.get("outcome") == "interrupted"
    assert records[-1].entry.get("detail") == "stop from phone"
    assert not (tmp_path / "workspace/survived").exists()
    assert_history_valid(replay.replay(records))
    before = len(rows)
    idle_stop = {
        "message": "session/stop", "protocol": PROTOCOL,
        "id": "idle-stop", "session": sid, "source": "cli",
    }
    assert request(paths.socket, idle_stop) == {
        "ok": True, "stopped": False, "withdrawn": [],
        "stopped_descendants": [], "settled": True,
    }
    rows_after = server.runtime.store.rows(sid)
    assert len(rows_after) == before + 1
    assert rows_after[-1]["id"] == "idle-stop"
    assert (rows_after[-1]["kind"], rows_after[-1]["status"]) == ("stop", "done")
    # Replaying the idle stop id returns the saved receipt without inserting a duplicate row.
    assert request(paths.socket, idle_stop) == {
        "ok": True, "stopped": False, "withdrawn": [],
        "stopped_descendants": [], "settled": True,
    }
    assert len(server.runtime.store.rows(sid)) == before + 1


def prepare_ask(server, paths, script, count=1, consent=()):
    """A session that parks on its first command, with `count` answering watchers;
    the consent check answers from `consent`."""
    from test_park import FakeConsent

    model = Held(script)
    server.models["ask"] = model
    server.runtime.services["permissions"].make_consent = (
        lambda name: FakeConsent(consent)
    )
    sid = socket_send("ask", mode="workspace")["session"]
    assert model.entered.wait(5)
    session = server.runtime.live[sid]
    attach_ask_when(session, ASK_ALL)
    watchers = [Watch(paths, sid, asks=True) for _ in range(count)]
    wait_for(lambda: len(server.runtime.watchers.get(sid, {})) == count)
    model.release.set()
    return sid, model, watchers


def asked(event):
    return wire_entries.entry_type(event.get("record")) == "sessions/ask"


def answered(event):
    return wire_entries.entry_type(event.get("record")) == "sessions/answer"


def test_every_watcher_sees_the_ask_and_one_marked_yes_runs_it(
    server, paths, tmp_path
):
    script = [bash("echo yes > approved"), {"content": "done"},
              {"content": "It already ran."}]
    sid, _, watchers = prepare_ask(server, paths, script, count=2, consent=[True])
    try:
        asks = [w.until(asked)["record"] for w in watchers]
        assert asks[0] == asks[1]
        assert wire_entries.field(asks[0], "command") == "echo yes > approved"
        wait_for(lambda: server.runtime.store.session(sid)["state"] == "waiting")
        assert not (tmp_path / "workspace/approved").exists()
        reply = socket_send("sure", session=sid,
                            reply_to=wire_entries.ask_id(asks[0]),
                            source="terminal-two")
        assert reply["ok"]
        answers = [w.until(answered)["record"] for w in watchers]
        assert {
            (wire_entries.field(a, "yes"), wire_entries.field(a, "source"))
            for a in answers
        } == {(True, "terminal-two")}
        assert server.runtime.wait(timeout=5)
        assert (tmp_path / "workspace/approved").exists()
        late = socket_send("yes", session=sid,
                           reply_to=wire_entries.ask_id(asks[0]))
        assert not late["ok"] and "no longer waits" in late["error"]
    finally:
        for watcher in watchers:
            watcher.close()


def test_a_stop_over_the_socket_leaves_a_parked_turn_waiting(
    server, paths, monkeypatch,
):
    original = server.runtime.store.park
    allow_park = threading.Event()
    parked = threading.Event()
    finish = threading.Event()

    def park(*args):
        assert allow_park.wait(5)
        original(*args)
        parked.set()
        assert finish.wait(5)

    monkeypatch.setattr(server.runtime.store, "park", park)
    sid, _, watchers = prepare_ask(server, paths, [bash("echo x > approved")])
    stop = {"message": "session/stop", "protocol": PROTOCOL,
            "id": "stop", "session": sid, "source": "desk"}
    unchanged = {
        "ok": True, "stopped": False, "withdrawn": [],
        "stopped_descendants": [], "settled": True,
    }
    try:
        watchers[0].until(asked)
        assert server.runtime.store.session(sid)["state"] == "running"
        assert request(paths.socket, stop) == unchanged
        allow_park.set()
        assert parked.wait(5)
        assert request(paths.socket, stop) == unchanged
        assert server.runtime.store.session(sid)["state"] == "waiting"
        assert not any(entries.has(r.entry, "turn_end") for r in log_of(paths, sid))
    finally:
        allow_park.set()
        finish.set()
        for watcher in watchers:
            watcher.close()


def test_a_stop_before_the_question_write_interrupts_without_parking(
    server, paths, monkeypatch,
):
    original = Session.park_turn
    ready = threading.Event()
    allow_park = threading.Event()

    def park(session, turn, **fields):
        ready.set()
        assert allow_park.wait(5)
        original(session, turn, **fields)

    monkeypatch.setattr(Session, "park_turn", park)
    sid, _, watchers = prepare_ask(server, paths, [bash("echo x > approved")])
    try:
        assert ready.wait(5)
        stopped_box = {}

        def send_stop():
            stopped_box["reply"] = request(paths.socket, {
                "message": "session/stop", "protocol": PROTOCOL,
                "id": "stop", "session": sid, "source": "desk",
            })

        stopper = threading.Thread(target=send_stop, daemon=True)
        stopper.start()
        wait_for(lambda: any(row["kind"] == "stop" for row in server.runtime.store.rows(sid)))
        allow_park.set()
        stopper.join(5)
        assert not stopper.is_alive()
        assert stopped_box["reply"] == {
            "ok": True, "stopped": True, "withdrawn": [],
            "stopped_descendants": [], "settled": True,
        }
        assert wire_entries.field(
            watchers[0].until(ended)["record"], "outcome"
        ) == "interrupted"
        assert all(not entries.has(row.entry, "ask") for row in log_of(paths, sid))
    finally:
        allow_park.set()
        for watcher in watchers:
            watcher.close()


def test_the_answer_message_is_gone(server, paths):
    reply = request(paths.socket, {
        "message": "answer", "protocol": PROTOCOL, "session": "s",
    })
    assert not reply["ok"] and "unknown message 'answer'" in reply["error"]


@pytest.mark.parametrize("mode", tuple(MODES))
def test_each_server_mode_starts(server, paths, mode):
    server.models[mode] = ScriptedModel([{"content": "done"}])
    sid = socket_send(mode, mode=mode)["session"]
    assert server.runtime.wait(timeout=5)
    assert log_of(paths, sid)[0].entry.get("mode") == mode
    assert log_of(paths, sid)[-1].entry.get("outcome") == "answered"


def test_boot_with_a_durable_stop_closes_the_turn_without_resuming(
    make_runtime, paths
):
    first = make_runtime({"q": ScriptedModel([bash("true")])})
    sid = send(first, "q", msg_id="m")["session"]
    cut_off(first, sid)
    first.store.admit("stop", sid, "stop", "phone", {"turn": "m"})
    second = make_runtime({})
    run_until_idle(second)
    records = log_of(paths, sid)
    assert records[-1].entry.get("outcome") == "interrupted"
    assert records[-1].entry.get("detail") == "stopped before a restart"
    assert records[-2].entry.get("kind") == "interrupted"
    assert any(r.entry.get("closed") == "unknown" for r in records)
    assert all(r["status"] == "done" for r in second.store.rows(sid))
    assert second.store.session(sid)["state"] == "idle"
    assert second.live == {}
    assert_history_valid(replay.replay(records))


def test_boot_marks_a_durable_steer_done_instead_of_running_it_again(
    make_runtime, paths
):
    # This recovery test leaves room for the shipped tool descriptions.
    (paths.home / "models.toml").write_text("[ollama]\ncontext_window = 65536\n")
    first = make_runtime({"q": ScriptedModel([])})
    sid = send(first, "q", msg_id="m")["session"]
    session = first.harness(sid)
    session.open_turn("q", inbox="m")
    send(first, "more", session=sid, msg_id="steer")
    session.write("user", text="more", steer=True, inbox="steer", source="phone")
    model = ScriptedModel([{"content": "done"}])
    second = make_runtime({"q": model})
    run_until_idle(second)
    records = log_of(paths, sid)
    assert len([r for r in records if r.entry.get("inbox") == "steer"]) == 1
    assert len(model.calls) == 1
    assert [r["status"] for r in second.store.rows(sid)] == ["done", "done"]
    assert len(timeline.turns(records)) == 1


def test_boot_skips_a_session_whose_writer_is_alive(make_runtime, paths, capsys):
    first = make_runtime({"q": ScriptedModel([])})
    sid = send(first, "q", msg_id="m")["session"]
    first.harness(sid).open_turn("q", inbox="m")
    first.store.begin(first.store.rows(sid)[0]["arrival"], sid)
    before_log = first.log(sid).path.read_bytes()
    before_row = first.store.rows(sid)
    before_session = first.store.session(sid)
    lock = SessionLock(paths.locks / f"{sid}.lock")
    lock.acquire()
    try:
        second = make_runtime({})
        run_until_idle(second)
        assert sid in second.blocked
        assert first.log(sid).path.read_bytes() == before_log
        assert second.store.rows(sid) == before_row
        assert second.store.session(sid) == before_session
        assert "Skipping" in capsys.readouterr().out
    finally:
        lock.release()


def test_stop_is_committed_before_the_flag_is_set(make_runtime, monkeypatch):
    model = Held([{"content": "late"}])
    runtime = make_runtime({"q": model})
    sid = send(runtime, "q")["session"]
    runtime.start()
    assert model.entered.wait(5)
    control, _ = runtime.running[sid]
    original = control.stop.set

    def set_stop():
        rows = runtime.store.rows(sid)
        assert rows[-1]["id"] == "stop" and rows[-1]["kind"] == "stop"
        original()

    monkeypatch.setattr(control.stop, "set", set_stop)
    try:
        assert runtime.stop_turn(sid, "stop", "desk") == {
            "stopped": True, "withdrawn": [],
            "stopped_descendants": [], "settled": True,
        }
        assert runtime.wait(timeout=5)
    finally:
        model.release.set()


def test_watch_replays_the_current_log_and_refuses_an_old_log(make_runtime, paths):
    runtime = make_runtime({})
    sid = send(runtime, "q", msg_id="m")["session"]
    row, = runtime.store.rows(sid)
    log = runtime.log(sid)
    header = log.append("session", model="scripted", mode="workspace")
    log.append("user", text="q", inbox="m", source="cli")
    end = log.append("turn_end", outcome="answered", answer="saved answer", seconds=1, inbox="m")
    runtime.store.finish(row["arrival"], sid, "idle", end.seq)
    original = log.path.read_bytes()
    server = Server(runtime, paths)

    def watch_events():
        events = []
        # The watch exits after sending its catch-up when the peer is at EOF.
        with TemporaryFile() as closed_peer:
            connection = SimpleNamespace(
                fileno=closed_peer.fileno, recv=closed_peer.read,
                sendall=lambda data: events.append(json.loads(data)), settimeout=lambda _: None,
            )
            server.watch(connection, {"message": "session/watch", "session": sid})
        return events

    records = [event["record"] for event in watch_events() if "record" in event]
    assert wire_entries.field(records[0], "format") == timeline.LOG_FORMAT
    assert records[0]["entry"]["id"] == header.entry.id
    assert wire_entries.field(records[-1], "answer") == "saved answer"
    assert log.path.read_bytes() == original

    opening, newline, rest = original.partition(b"\n")
    older = json.dumps({**json.loads(opening), "format": 10}).encode() + newline + rest
    log.path.write_bytes(older)
    before = runtime.store.session(sid), runtime.store.rows(sid)
    assert watch_events() == []
    read = server.answered({"message": "session/read", "session": sid}, PROTOCOL)
    assert read["ok"] is False and "zero update --home" in read["error"]
    assert log.path.read_bytes() == older
    assert (runtime.store.session(sid), runtime.store.rows(sid)) == before
    assert not list(paths.sessions.glob("*.format-*.jsonl"))


def test_boot_stop_settles_an_open_turn_and_keeps_replay(make_runtime):
    first = make_runtime({"q": ScriptedModel([])})
    sid = send(first, "q", msg_id="m")["session"]
    session = first.harness(sid)
    session.open_turn("q", inbox="m", source="cli")
    before = tuple(session.log.records())
    context = replay.replay(before)
    first.store.begin(first.store.rows(sid)[0]["arrival"], sid)
    first.store.admit("stop", sid, "stop", "phone", {"turn": "m"})
    model = ScriptedModel([])
    second = make_runtime({"q": model})
    run_until_idle(second)
    records = second.log(sid).records()
    assert records[0].log_format == timeline.LOG_FORMAT
    assert tuple(records[:len(before)]) == before
    assert records[-1].entry.get("outcome") == "interrupted"
    assert second.store.deliveries(sid, ["m", "stop"]) == {"m": "done", "stop": "done"}
    assert not model.calls
    replayed = replay.replay(records)
    assert replayed[:len(context)] == context
    assert_history_valid(replayed)


def test_repeated_stop_id_does_not_stop_a_later_turn(server, paths, tmp_path):
    entered, release = threading.Event(), threading.Event()
    model = ScriptedModel([
        bash("echo started > started; sleep 30"), {"content": "next answer"},
    ])
    original = model.create

    def create(*args, **kwargs):
        if len(model.calls) == 1:
            entered.set()
            assert release.wait(5)
        return original(*args, **kwargs)

    model.create = create
    server.models["q"] = model
    sid = socket_send("q")["session"]
    wait_for(lambda: (tmp_path / "workspace/started").exists())
    stop = {"message": "session/stop", "protocol": PROTOCOL,
            "id": "same-stop", "session": sid,
            "source": "cli"}
    assert request(paths.socket, stop)["stopped"]
    assert server.runtime.wait(timeout=5)
    socket_send("next", session=sid)
    try:
        assert entered.wait(5)
        assert request(paths.socket, stop)["stopped"]
        assert not server.runtime.running[sid][0].stop.is_set()
    finally:
        release.set()
    assert server.runtime.wait(timeout=5)
    assert log_of(paths, sid)[-1].entry.get("answer") == "next answer"
    assert len([r for r in server.runtime.store.rows(sid) if r["kind"] == "stop"]) == 1


@pytest.mark.parametrize("stream", ["session", "list"])
def test_watch_can_still_deliver_events_on_a_high_socket_number(server, stream):
    import fcntl

    server.models["q"] = ScriptedModel([{"content": "Ready."}, {"content": "Again."}])
    sid = socket_send("q")["session"]
    assert server.runtime.wait(timeout=5)
    original, reader = socket.socketpair()
    with original, reader:
        number = fcntl.fcntl(original, fcntl.F_DUPFD_CLOEXEC, 1100)
        writer = socket.socket(fileno=number)
        original.close()

        def follow():
            with writer:
                if stream == "list":
                    server.watch_list(writer, {})
                else:
                    server.watch(writer, {"session": sid})

        thread = threading.Thread(target=follow, daemon=True)
        thread.start()
        reader.settimeout(4)
        with reader.makefile("r") as events:
            initial = "sessions" if stream == "list" else "settled"
            while initial not in json.loads(events.readline()):
                pass
            # Let the watch poll its idle socket at least once.
            thread.join(0.5)
            assert thread.is_alive(), "watch closed while waiting for an event"
            socket_send("another message", session=sid)
            for line in events:
                event = json.loads(line)
                if (stream == "list" and ("upsert" in event or "sessions" in event)
                        or wire_entries.field(
                            event.get("record"), "text"
                        ) == "another message"):
                    break
            else:
                pytest.fail("watch closed before the next event")
        reader.shutdown(socket.SHUT_RDWR)
        thread.join(4)
        assert not thread.is_alive()
