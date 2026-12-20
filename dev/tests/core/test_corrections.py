"""Regressions, each reproduced before its correction."""

from core import entries
from helpers import wire_history
import ast
import inspect
import threading
from datetime import datetime

import pytest
from helpers import Reader, ASK_ALL, assert_history_valid

from apps.cli import main as zero
from client.follower import Follower
from apps.tui.controller import SessionInput
from client.connection import NotRunning
from client.render import Renderer
from core import timeline
from core.control import Control
from components.permissions.approval import AskApproval, UserApproval
from server import replies
from server.store import Store
from dev.evalkit.scripted import ScriptedModel
from helpers import bash
from test_server import send as socket_send, server
from test_server_control import Watch, ended

NOW = "2026-10-27T12:00:00+00:00"



def test_show_before_the_first_log_has_no_invented_records(paths):
    paths.make()
    info = {"title": "q", "source": "cli", "model": "scripted",
            "mode": "workspace", "network": "on"}
    Store(paths.db).admit("m", "s", "user", "cli", {"text": "q"}, new_session=info)
    info, records = zero.read_session(Reader(paths), "s")
    assert info["id"] == "s"
    assert records == []
    assert not (paths.sessions / "s.jsonl").exists()


def test_watch_before_the_first_log_gets_the_real_header_first(
    server, paths, monkeypatch
):
    entered, release, polled = (threading.Event() for _ in range(3))
    runner = server.runtime.runner
    from server.runtime import Watcher

    take = Watcher.take

    def held(sid, state):
        entered.set()
        assert release.wait(5)
        runner(sid, state)

    def waiting(watcher, timeout):
        polled.set()
        return take(watcher, timeout)

    monkeypatch.setattr(server.runtime, "runner", held)
    monkeypatch.setattr(Watcher, "take", waiting)
    server.models["q"] = ScriptedModel([{"content": "real answer"}])
    sid = socket_send("q")["session"]
    watcher = None
    try:
        assert entered.wait(5)
        watcher = Watch(paths, sid)
        assert polled.wait(5)
        assert not server.runtime.log(sid).path.exists()
        release.set()
        watcher.until(ended)
        assert server.runtime.wait(timeout=5)
        records = server.runtime.log(sid).records()
        # Drafts come between the records; the records are the log's
        watched = [e["record"] for e in watcher.seen if "record" in e]
        assert watched == replies.records(records)
        assert watcher.seen[0]["record"] == replies.record(records[0])
        assert (
            entries.has(records[0].entry, "header")
            and records[0].entry.get("model") == "scripted"
        )
    finally:
        release.set()
        if watcher is not None:
            watcher.close()


class FakeStream:
    def __init__(self, events, ready=None, failure=None, bye=None):
        self.events = events
        self.ready = ready
        self.failure = failure
        # The server's reason for closing the watch, as Watch keeps it
        self.bye = bye
        self.closed = threading.Event()

    def __iter__(self):
        yield from self.events
        if self.ready is not None:
            self.ready.set()
            assert self.closed.wait(5), "the terminal did not close its watch"
        if self.failure is not None:
            raise self.failure

    def close(self):
        self.closed.set()


class ReconnectingConnection:
    source = "desk"

    def __init__(self, failure=None, start_failure=False, bye=None):
        self.bye = bye
        self.calls = []
        self.streams = []
        self.ready = threading.Event()
        self.failure = failure
        self.start_failure = start_failure
        self.records = [
            {"seq": 11, "time": NOW, "entry": {
                "type": "chat/user_message", "origin": "user",
                "fields": {"text": "q", "source": "phone"},
            }},
            {"seq": 12, "time": NOW, "entry": {
                "type": "chat/assistant_reply", "origin": "model", "fields": {},
                "entries": [{"type": "chat/text", "fields": {"text": "progress"}}],
            }},
            {"seq": 13, "time": NOW, "entry": {
                "type": "chat/assistant_reply", "origin": "model", "fields": {},
                "entries": [{"type": "chat/text", "fields": {"text": "done"}}],
            }},
            {"seq": 14, "time": NOW, "entry": {
                "type": "sessions/turn_end",
                "fields": {"outcome": "answered", "seconds": 1},
            }},
        ]

    def watch(self, session, after=0):
        self.calls.append((session, after))
        if len(self.calls) == 1:
            stream = FakeStream(
                [{"record": r} for r in self.records[:2]], failure=self.failure,
                bye=self.bye,
            )
            if self.bye in ("stopped", "deleted"):
                self.ready.set()
        else:
            if self.start_failure:
                self.ready.set()
                raise NotRunning("test server could not start")
            events = [{"record": r} for r in self.records if r["seq"] > after]
            stream = FakeStream(events, ready=self.ready)
        self.streams.append(stream)
        return stream


def run_fake_terminal(connection, monkeypatch, ends_itself=False):
    """The CLI's follower for the session in view (the screen runs one
    per session it shows), until the fake server has said all it will.
    `ends_itself`: a follower that stops following on its own (a bye
    "stopped", a server that can't start), let finish before it is told to
    stop, as threads truly side by side (free-threaded Python) race."""
    follower = Follower(
        connection, SessionInput(connection, "s"), Renderer("desk"), after=10
    )
    thread = threading.Thread(target=follower.run, daemon=True)
    thread.start()
    connection.ready.wait(2)
    if ends_itself:
        thread.join(5)
    follower.stop()
    thread.join(5)
    assert not thread.is_alive()


@pytest.mark.parametrize("failure", [None, ConnectionResetError("server crashed")])
def test_terminal_reconnects_from_the_last_rendered_sequence(
    monkeypatch, capsys, failure
):
    connection = ReconnectingConnection(failure=failure)
    run_fake_terminal(connection, monkeypatch)
    assert connection.calls == [("s", 10), ("s", 12)]
    assert capsys.readouterr().out.splitlines() == [
        "phone> q", "progress", "(the server restarted; following again)", "done",
        "(1 s)",
    ]
    assert all(stream.closed.is_set() for stream in connection.streams)


def test_a_bye_stopped_leaves_the_server_down_and_restart_follows_again(
    monkeypatch, capsys
):
    connection = ReconnectingConnection(bye="stopped")
    run_fake_terminal(connection, monkeypatch, ends_itself=True)
    # Stopped by hand: the terminal doesn't start it again by watching
    assert connection.calls == [("s", 10)]
    assert capsys.readouterr().out.splitlines()[0:3] == [
        "phone> q", "progress",
        "(ZERO's server was stopped; it starts again when you send something)",
    ]
    connection = ReconnectingConnection(bye="restart")
    run_fake_terminal(connection, monkeypatch)
    assert connection.calls == [("s", 10), ("s", 12)]
    assert "(the server restarts with newer code)" in capsys.readouterr().out


def test_a_bye_deleted_ends_the_follow(monkeypatch, capsys):
    connection = ReconnectingConnection(bye="deleted")
    run_fake_terminal(connection, monkeypatch, ends_itself=True)
    # Nothing to follow again
    assert connection.calls == [("s", 10)]
    assert capsys.readouterr().out.splitlines() == [
        "phone> q", "progress", "(s was deleted)"]


def test_terminal_reports_a_failed_watch_restart_and_gives_up(monkeypatch, capsys):
    connection = ReconnectingConnection(start_failure=True)
    run_fake_terminal(connection, monkeypatch, ends_itself=True)
    assert connection.calls == [("s", 10), ("s", 12)]
    lines = capsys.readouterr().out.splitlines()
    assert lines.count("(the server restarted; following again)") == 1
    assert any("could not follow" in line and "test server could not start" in line
               for line in lines)
    assert all(stream.closed.is_set() for stream in connection.streams)


def test_plain_approval_has_no_unused_refusal_lifecycle(scripted):
    session, _ = scripted(
        [bash("true"), {"content": "done"}], mode="workspace", ask_when=ASK_ALL,
        ask=lambda call, why: None,
    )
    assert session.run_turn("q") == "answered"
    # default's approver hands the user's asks to UserApproval
    approval = next(p for p in session.hooks.hooks
                    if isinstance(p, AskApproval)).user
    assert not {"_refusal_streak", "_refusals"}.intersection(vars(approval))
    assert "turn_start" not in vars(UserApproval)
    assert "after_tool" not in vars(UserApproval)
    result = next(
        r for r in session.log.records() if entries.has(r.entry, "tool_result")
    )
    assert not result.entry.get(
        "ran"
    ) and "nobody is here to answer" in result.entry.get("result")
    assert_history_valid(wire_history(session))


@pytest.mark.parametrize("when", ["reply_accepted", "answer_logged"])
def test_a_late_stop_does_not_overwrite_an_answer(scripted, monkeypatch, when):
    session, _ = scripted([{"content": "done"}])
    control = Control()
    if when == "reply_accepted":
        call = session.call_model

        def reply(step):
            result = call(step)
            control.stop.set()
            return result

        monkeypatch.setattr(session, "call_model", reply)
    else:
        write = session.write

        def logged(kind, **fields):
            record = write(kind, **fields)
            if kind == "assistant":
                control.stop.set()
            return record

        monkeypatch.setattr(session, "write", logged)
    assert session.run(session.open_turn("q", control=control)) == "answered"
    records = session.log.records()
    assert control.stop.is_set()
    assert (
        records[-1].entry.get("outcome") == "answered"
        and records[-1].entry.get("answer") == "done"
    )
    assert not any(r.entry.get("kind") == "interrupted" for r in records)
    assert_history_valid(wire_history(session))


@pytest.mark.parametrize("steer, expected", [
    (False, ["you> already in scrollback"]), (True, []),
])
def test_renderer_does_not_repeat_its_own_prompt_line(steer, expected):
    # The CLI's input isn't left in the scrollback, so a new turn's line
    # is printed from the log; a steer or a reply was echoed as it was sent
    renderer = Renderer("desk")
    assert renderer.event({"record": {
        "seq": 1, "time": NOW, "entry": {
            "type": "chat/user_message", "origin": "user",
            "fields": {"text": "already in scrollback", "source": "desk",
                       "steer": steer},
        },
    }}) == expected
    if not steer:
        renderer.event({"record": {
            "seq": 2, "time": NOW, "entry": {
                "type": "sessions/harness_note",
                "fields": {"kind": "restarted", "text": "back"},
            },
        }})
        assert renderer.event({"record": {
            "seq": 3, "time": "2026-10-27T12:00:24+00:00", "entry": {
                "type": "sessions/turn_end",
                "fields": {"outcome": "answered", "seconds": 1},
            },
        }}) == ["(24 s in all, resumed once)"]


def test_zero_documents_every_command_mode_and_storage_location():
    # The modes are the server's to name (its hello): the help says where
    # they are listed, and names none of its own
    text = inspect.getdoc(zero)
    required = [
        "zero new", "zero -r", "zero -p TEXT", "--json", "--session ID",
        "Ctrl+J", "Alt+Enter", "Alt+Down", "Ctrl+O", "PgUp", "/help", "Tab",
        "Shift+Enter",
        "zero server status", "zero server stop", "zero server", "zero server hello",
        "zero session", "zero mcp serve", "--events", "--cd DIR",
        "zero install", "zero uninstall",
        "zero server start", "app-token", "/mode",
        "~/.zero/", "$ZERO_HOME", "state.sqlite",
        "sessions/", "locks/", "server.log", "~/.zero/state/", "~/.zero/run/",
        "zero.sock", "server.lock", "start.lock", "~/.local/bin/zero",
        "config.toml", "custody/", "models.toml", "Every turn runs in the server",
        "every command reaches it through its socket", "workspace",
    ]
    missing = [item for item in required if item not in text]
    assert not missing, missing
    from components.permissions.modes import MODES
    named = [mode for mode in MODES if f" {mode} (" in text]
    assert not named, named


def test_zero_explains_the_socket_path_limit_on_oserror():
    assert (
        "# The socket's folder, say: a Unix socket's path can't pass 107 bytes"
        in inspect.getsource(zero.main)
    )


def test_restart_note_keeps_its_text_with_even_literal_lines():
    source = inspect.getsource(timeline.restart_note)
    tree = ast.parse(source)
    returned = next(n for n in ast.walk(tree) if isinstance(n, ast.Return))
    expression = ast.get_source_segment(source, returned.value)
    widths = [len(line.strip()) for line in expression.splitlines()]
    assert max(widths) - min(widths) <= 16, widths
    record = timeline.LogRecord(1, entries.make("step", created_at=NOW))
    assert timeline.restart_note([record], datetime.fromisoformat(NOW)) == (
        "<notice from=\"environment\">\nThis turn was cut off 0 seconds ago when the session stopped. The session has "
        "just restarted. Nothing has come from the user since.\n</notice>"
    )
