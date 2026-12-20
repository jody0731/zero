"""The full screen: what it shows and where keys go, the server's side of it (seen,
the live list, follow-ups, a stop's give-back, continue, settled, the history
window, housekeeping), and the screen itself driven through a pipe."""

import asyncio
import json
import sqlite3
import subprocess
import sys
import threading
import time

import pytest

import settings
from apps.tui import config, controller
from apps.tui.controller import COMMANDS, SessionInput
from client import render, session_list
from client.connection import NotRunning, ProtocolError
from core import attribution, entries, timeline
from helpers import entry_records
import assembly
from server import replies as wire
from server import runtime as rt
from server.store import Store
from dev.evalkit.scripted import ScriptedModel
from test_control import wait_for
from test_server import send as socket_send, server as server
from test_jobs import bg, held as held, release as release, serving as serving, settle
from helpers import bash
from test_park import TOUCH_ASKS, FakeConsent, park, parking as parking
from test_runtime import log_of, send


def row(sid, title=None, workspace="/w", state="idle", updated_at=0.0, ask=None,
        unseen=False, archived=False, **extra):
    return {
        "id": sid, "title": title or sid, "workspace": workspace, "state": state,
        "updated_at": updated_at, "ask": ask, "unseen": unseen, "archived": archived,
        "mode": "workspace", "network": "on", "model": "deepseek/swift", "jobs": 0,
        "seen_seq": 0, **extra,
    }


def ask(created_at):
    return {"id": f"ask-{created_at}", "tool": "run_command", "command": "x", "why": "y",
            "created_at": created_at}


def wire_event(event):
    """Project an event fixture through the native-record protocol boundary."""
    if "record" in event:
        record, = entry_records([event["record"]])
        event = {**event, "record": record}
    return wire.event(event)


# ------------------------------------------------------------ what it shows


def test_the_attention_line_names_asks_then_news_three_at_most():
    from apps.tui.widgets import attention_line

    sessions = [
        row("here", ask=ask(1)),
        row("news-old", unseen=True, updated_at=10),
        row("ask-new", ask=ask(30)),
        row("news-new", unseen=True, updated_at=20),
        row("ask-old", ask=ask(5)),
        row("hidden", ask=ask(2), archived=True),
        row("quiet"),
    ]
    order = [r["id"] for r in session_list.needs_you(sessions, current="here")]
    # Alt+↓'s order: asks first, the oldest first; then news, the oldest first
    assert order == ["ask-old", "ask-new", "news-old", "news-new"]
    line = attention_line(sessions, "here", 120, "Alt+↓", home="/home/u")
    assert line == (
        "? ask-old (/w) waits for you   ? ask-new (/w) waits for you   "
        "● news-old (/w) has news   +1 more   Alt+↓"
    )
    assert attention_line([row("here", ask=ask(1))], "here", 80, "Alt+↓") == ""
    compact = attention_line(sessions, "here", 35, "Alt+N")
    assert compact == "? ask-old   +3 more   Alt+N"
    sessions[4]["title"] = "A long name " * 5
    narrow = attention_line(sessions, "here", 32, "Alt+N")
    assert len(narrow) <= 32 and narrow.endswith("…   +3 more   Alt+N")


def test_the_list_keeps_manual_order_when_someone_needs_you():
    sessions = [
        row("a", "clash check", pinned=True, sort_order="1", updated_at=50),
        row("b", "download test", ask=ask(9), sort_order="2", updated_at=100),
        row("c", "why is the eval slow", workspace="/p/Proj-X", sort_order="3", updated_at=90),
    ]

    def visible(typed=""):
        [(project, pairs)] = session_list.project_groups(sessions, [], typed)
        assert project is None
        return [item["id"] for item, _ in pairs]

    assert visible() == ["c", "b", "a"]
    assert session_list.pinned_sessions(sessions) == [sessions[0]]
    assert visible("proj-x") == ["c"]
    assert visible("DOWN") == ["b"]
    assert session_list.needs_you(sessions) == [sessions[1]]
    sessions[1]["ask"] = None
    assert visible() == ["c", "b", "a"]
    assert session_list.pinned_sessions(sessions) == [sessions[0]]


def test_which_session_a_bare_zero_opens():
    sessions = [
        row("old-here", workspace="/p", updated_at=1),
        row("new-here", workspace="/p", updated_at=9),
        row("archived", workspace="/p", updated_at=99, archived=True),
        row("child", workspace="/p/sub", updated_at=50),
        row("root", workspace="/", updated_at=5),
    ]
    # Elsewhere: the latest whose workspace is exactly that folder
    assert session_list.session_to_open("/p", None, sessions) == ("new-here", False)
    assert session_list.session_to_open("/p/sub", None, sessions) == ("child", False)
    # None there (a parent's session doesn't count): a new one, on the first line
    assert session_list.session_to_open("/p/sub/deeper", None, sessions) == (
        None, False)
    # At /: the last one the user worked in, wherever it is; else the list
    assert session_list.session_to_open("/", "child", sessions) == ("child", False)
    assert session_list.session_to_open("/", None, sessions) == (None, True)
    assert session_list.session_to_open("/", "archived", sessions) == (None, True)
    assert session_list.session_to_open("/", None, []) == (None, False)


def test_the_box_waits_a_second_after_the_last_keystroke():
    client = SessionInput(None, "s")
    assert not client.box_open(last_key=0, now=100)
    client.event(wire_event({"record": {"type": "ask", "ask": "a1", "tool": "run_command"}}))
    assert not client.box_open(last_key=99.5, now=100)
    assert client.box_open(last_key=99.0, now=100)


def test_slash_commands_and_paths_that_start_with_a_slash():
    assert controller.command("/rename  clash check ") == ("/rename", "clash check")
    assert controller.command("/new") == ("/new", "")
    # A path is a message, not a command
    assert controller.command("/usr/share: how big is it?") is None
    # A word that is no command is a message to ZERO like any other
    assert controller.command("/undo") is None
    assert controller.completions("/ren") == [("/rename", COMMANDS["/rename"])]
    assert controller.completions("/re") == [(name, COMMANDS[name]) for name in ("/rename", "/rewind")]
    assert controller.completions("/h") == [("/help", COMMANDS["/help"])]
    # Gone: /model has the effort, a scroll to the top the earlier records
    assert "/effort" not in COMMANDS and "/history" not in COMMANDS
    assert controller.completions("hello") == []


def test_init_sends_zero_the_request_to_learn_the_user_and_machine():
    assert controller.command("/init") == ("/init", "")
    # The user's own words, sent as a message: the memory tool's changes are
    # asked about as any other
    assert "memory tool" in controller.INIT
    assert "The user" in controller.INIT and "Machines" in controller.INIT


def test_the_status_line_drops_pieces_from_the_right_as_it_narrows():
    client = SessionInput(None, "s", workspace="/home/u/p")
    client.event(wire_event({"record": {"type": "user", "text": "q"}}))
    client.event(wire_event({"record": {"type": "assistant", "message": {
        "tool_calls": [{
            "id": "c1",
            "function": {
                "name": "run_command", "arguments": json.dumps({"command": "du -sh"}),
            },
    }]}}}))
    client.since -= 4
    pieces = controller.status_pieces(
        client, row("s", workspace="/home/u/p", jobs=1), {}, home="/home/u",
        older=True,
    )
    assert pieces == [
        "workspace", "swift", "~/p", "working", "the server runs older code",
    ]
    assert controller.fit(pieces, 200) == " · ".join(pieces)
    assert controller.fit(pieces, 24) == "workspace · swift · ~/p"
    client.event(wire_event({"record": {"type": "ask", "ask": "a"}}))
    assert controller.state_text(client, None) == "waiting for you"
    assert controller.state_text(SessionInput(None), None) == "new session"


def test_the_progress_line_says_what_zero_does_and_its_jobs():
    client = SessionInput(None, "s")
    assert controller.progress(client, row("s")) == []
    client.event(wire_event({"record": {"type": "user", "text": "q"}}))
    client.since -= 3
    assert controller.progress(client, row("s"), time.monotonic())[0].startswith(
        "thinking 3 s"
    )
    client.event(wire_event({"record": {"type": "assistant", "message": {
        "tool_calls": [{
            "id": "c1",
            "function": {
                "name": "run_command", "arguments": json.dumps({"command": "du\n-sh"}),
            },
    }]}}}))
    client.since -= 4
    assert controller.progress(client, row("s", jobs=2)) == [
        "running 4 s: $ du -sh", "2 jobs running",
    ]
    # A model call that failed and is tried again says so, until a reply
    client.event(wire_event({"record": {"type": "tool", "result": "ok"}}))
    client.event(wire_event({"record": {
        "type": "retry", "retry": 1, "error": "no reply from the model in 45 s",
    }}))
    assert controller.progress(client, row("s"))[1:] == [
        "retry 1: no reply from the model in 45 s",
    ]
    client.event(wire_event(
        {"record": {"type": "assistant", "message": {"content": "x"}}}))
    assert len(controller.progress(client, row("s"))) == 1
    # Waiting for an answer, only the jobs: the ask's box says the rest
    client.event(wire_event({"record": {"type": "ask", "ask": "a"}}))
    assert controller.progress(client, row("s", jobs=1)) == ["1 job running"]


def test_a_follow_up_line_is_sent_to_wait_and_only_own_lines_come_back():
    class Connection:
        source = "terminal-1"
        sent = []

        def send(self, text, **options):
            self.sent.append((text, options))
            return {"session": "s", "handled_as": "queued"}

    connection = Connection()
    client = SessionInput(connection, "s")
    client.line("after that, the logs", follow_up=True)
    assert connection.sent[0][1]["when_busy"] == "queue"
    client.event(wire_event({"withdrawn": [
        {"id": "mine", "text": "mine", "source": "terminal-1"},
        {"id": "theirs", "text": "theirs", "source": "terminal-2"},
    ]}))
    assert [message["text"] for message in client.take_withdrawn()] == ["mine"]
    assert client.take_withdrawn() == []


def test_switching_helpers_mode_cycle_models_and_the_status_line():
    # The cycle is the server's: its modes that a key steps to, in order
    assert controller.next_mode("workspace", MODES) == "readOnly"
    assert controller.next_mode("readOnly", MODES) == "workspace"
    # full is never stepped into, only left, to the first
    assert controller.next_mode("full", MODES) == "readOnly"
    # A server that names no modes: nothing to step to
    assert controller.next_mode("workspace", []) == "workspace"
    # ...and offered by name, as the server's hello names it; the full
    # screen knows no modes of its own
    from apps.tui.app import ZeroApp

    app = ZeroApp(FakeZeroServer([], {}), "/w", defaults={"modes": MODES})
    assert app.modes()[-1] == "full"
    assert ZeroApp(FakeZeroServer([], {}), "/w").modes() == []
    rows = [row("a", model="deepseek/swift"), row("b", model="orchid:9b")]
    choices = controller.model_choices(
        "deepseek/swift", rows, ["orchid:9b", "x"]
    )
    assert choices == ["deepseek/swift", "orchid:9b", "x"]
    switch = {"entry": {
        "type": "sessions/switch_note",
        "fields": {"from": {"mode": "workspace"}, "to": {"mode": "readOnly"}},
    }}
    assert render.switch_text(switch) == (
        "mode: workspace → readOnly"
    )
    client = SessionInput(None, "s")
    pending = row("s", mode="readOnly", pending=["mode"])
    assert controller.status_pieces(client, pending, {})[:2] == [
        "readOnly (next turn)", "swift",
    ]
    assert controller.status_pieces(client, row("s", network="on", pending=["network"]), {})[:2] == [
        "workspace", "swift",
    ]


def test_a_workspace_typed_for_a_new_session(tmp_path):
    assert controller.resolve_workspace("", "/x") == "/"
    assert controller.resolve_workspace("sub", str(tmp_path)) == str(tmp_path / "sub")
    assert controller.resolve_workspace("~", "/x").startswith("/")


# ------------------------------------------------------------ the server's side


def test_seen_news_and_the_last_session_worked_in(serving, paths):
    runtime = serving({"q": ScriptedModel([{"content": "one"}]),
                       "r": ScriptedModel([{"content": "two"}])})
    first = send(runtime, "q")["session"]
    settle(runtime)
    second = send(runtime, "r")["session"]
    settle(runtime)
    rows = {r["id"]: r for r in runtime.sessions()}
    # A turn ended after the user last looked: news, until they see it
    assert rows[first]["unseen"] and rows[second]["unseen"]
    assert runtime.last() is None
    end = log_of(paths, first)[-1].seq
    runtime.mark_seen(first, end)
    runtime.mark_seen(second, 1)
    rows = {r["id"]: r for r in runtime.sessions()}
    assert not rows[first]["unseen"] and rows[second]["unseen"]
    assert runtime.last() == second
    # Seen never goes back
    runtime.mark_seen(first, 1)
    assert runtime.store.session(first)["seen_seq"] == end


def test_a_follow_up_waits_for_the_answer_then_starts_the_next_turn(
    serving, paths, tmp_path
):
    model = ScriptedModel([
        bash(held("go", "echo one")), {"content": "first"}, {"content": "second"},
    ])
    runtime = serving({"q": model})
    ack = send(runtime, "q")
    sid = ack["session"]
    assert ack["handled_as"] == "started"
    wait_for(
        lambda: any(entries.has(r.entry, "assistant_reply") for r in log_of(paths, sid))
    )
    assert send(runtime, "a steer", session=sid)["handled_as"] == "steered"
    queued = send(runtime, "after", session=sid, when_busy="queue")
    assert queued["handled_as"] == "queued"
    release(runtime, tmp_path, "go")
    settle(runtime)
    records = log_of(paths, sid)
    users = [(r.entry.get("text"), bool(r.entry.get("steer"))) for r in records
             if entries.has(r.entry, "user_message")]
    assert users == [("q", False), ("a steer", True), ("after", False)]
    ends = [r.entry.get("answer") for r in records if entries.has(r.entry, "turn_end")]
    assert ends == ["first", "second"]
    assert send(runtime, "idle again", session=sid,
                msg_id="late")["handled_as"] == "started"


def test_a_message_to_a_parked_session_is_its_reply(parking, paths):
    runtime = parking({"q": ScriptedModel([
        bash("touch made"), {"content": "done"},
    ])}, FakeConsent([True]))
    sid = park(runtime)
    asked = runtime.store.open_ask(sid)
    ack = send(runtime, "yes", session=sid, reply_to=asked["id"])
    assert ack["handled_as"] == "reply"
    runtime.dispatch()
    assert runtime.wait(timeout=10)
    runtime.stop(timeout=5)


def test_a_stop_gives_back_its_untaken_steers_and_follow_ups(
    serving, paths, tmp_path
):
    model = ScriptedModel([bash(held("never", "true")), {"content": "x"}])
    runtime = serving({"q": model})
    sid = send(runtime, "q")["session"]
    wait_for(
        lambda: any(entries.has(r.entry, "assistant_reply") for r in log_of(paths, sid))
    )
    send(runtime, "look at /var too", session=sid, source="terminal-1")
    send(runtime, "then the logs", session=sid, source="terminal-1",
         when_busy="queue")
    token, watcher = runtime.subscribe(sid)
    try:
        reply = runtime.stop_turn(sid, "stop-1", "terminal-1")
        assert reply["stopped"]
        assert [(m["text"], m["follow_up"]) for m in reply["withdrawn"]] == [
            ("look at /var too", False), ("then the logs", True),
        ]
        settle(runtime)
        events = watcher.take(1)
    finally:
        runtime.unsubscribe(sid, token)
    assert {"withdrawn": reply["withdrawn"]} in events
    records = log_of(paths, sid)
    # Neither reached the model, and nothing started another turn
    assert [
        r.entry.get("text") for r in records if entries.has(r.entry, "user_message")
    ] == ["q"]
    assert [
        r.entry.get("outcome") for r in records if entries.has(r.entry, "turn_end")
    ] == ["interrupted"]
    assert runtime.store.waiting_sessions() == []


def test_continue_goes_on_after_a_stop_or_a_failure_and_is_refused_otherwise(
    serving, paths
):
    # This recovery test leaves room for the shipped tool descriptions.
    (paths.home / "models.toml").write_text("[ollama]\ncontext_window = 65536\n")
    model = ScriptedModel([
        {"raise": RuntimeError("the API is down")}, {"content": "back again"},
    ])
    runtime = serving({"q": model, "r": ScriptedModel([{"content": "fine"}])})
    sid = send(runtime, "q")["session"]
    settle(runtime)
    assert log_of(paths, sid)[-1].entry.get("outcome") == "crashed"
    ack = runtime.continue_turn(sid, "go-1", "terminal-1")
    assert ack["admitted"] and ack["handled_as"] == "started"
    # The same id again is the same continue
    assert not runtime.continue_turn(sid, "go-1", "terminal-1")["admitted"]
    settle(runtime)
    records = log_of(paths, sid)
    opened = [r for r in records if attribution.is_turn_input(r.entry)][-1]
    assert opened.entry.get("continue") and opened.entry.get("text") == rt.CONTINUE
    assert records[-1].entry.get("answer") == "back again"
    with pytest.raises(rt.Refused, match="answered"):
        runtime.continue_turn(sid, "go-2", "terminal-1")
    other = send(runtime, "r")["session"]
    settle(runtime)
    with pytest.raises(rt.Refused, match="no session"):
        runtime.continue_turn("nope", "go-3", "terminal-1")
    assert log_of(paths, other)[-1].entry.get("outcome") == "answered"


def test_continue_is_refused_while_a_turn_runs_or_parks(
    serving, parking, paths, tmp_path
):
    runtime = serving({"q": ScriptedModel([
        bash(held("go", "true")), {"content": "x"},
    ])})
    sid = send(runtime, "q")["session"]
    wait_for(
        lambda: any(entries.has(r.entry, "assistant_reply") for r in log_of(paths, sid))
    )
    with pytest.raises(rt.Refused, match="running"):
        runtime.continue_turn(sid, "go-1", "t")
    release(runtime, tmp_path, "go")
    settle(runtime)
    runtime.stop(timeout=5)
    parked = parking({"p": ScriptedModel([bash("touch made")])})
    psid = park(parked, "p")
    with pytest.raises(rt.Refused, match="question is waiting"):
        parked.continue_turn(psid, "go-2", "t")
    parked.stop(timeout=5)


def test_settled_follows_the_last_turn_a_queued_message_or_a_notice_starts(
    serving, paths
):
    model = ScriptedModel([
        bg("sleep 0.3; echo done"), {"content": "started"},
        {"content": "the job is done"},
    ])
    runtime = serving({"q": model})
    sid = send(runtime, "q")["session"]
    token, watcher = runtime.subscribe(sid)
    seen = []

    def ends_turn(event):
        record = event.get("record")
        return record is not None and entries.has(record.entry, "turn_end")

    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            seen += watcher.take(0.2)
            ends = [event for event in seen if ends_turn(event)]
            if len(ends) == 2 and seen[-1].get("settled") is not None:
                break
    finally:
        runtime.unsubscribe(sid, token)
    kinds = [("end" if ends_turn(e) else
              "settled" if "settled" in e else None) for e in seen]
    kinds = [k for k in kinds if k]
    # The first turn's end leaves a job running; its notice starts a second
    # turn, and only after that does the session settle with nothing running
    assert kinds[-2:] == ["end", "settled"]
    assert seen[-1]["settled"] == {"ask": None, "jobs": [],
                                   "subagents": []}
    assert runtime.settled(sid) == {"ask": None, "jobs": [],
                                    "subagents": []}


def test_settled_names_the_waiting_question(parking):
    runtime = parking({"q": ScriptedModel([bash("touch made")])})
    sid = park(runtime)
    settled = runtime.settled(sid)
    assert settled["ask"]["command"] == "touch made" and settled["jobs"] == []
    runtime.stop(timeout=5)


def test_history_is_a_window_that_pages_back(serving, paths):
    runtime = serving({"q": ScriptedModel([{"content": str(n)} for n in range(6)])})
    sid = send(runtime, "q")["session"]
    settle(runtime)
    for n in range(5):
        send(runtime, f"again {n}", session=sid)
        settle(runtime)
    total = len(log_of(paths, sid))
    records, earlier_count = runtime.history(sid, limit=5)
    assert [r.seq for r in records] == list(range(total - 4, total + 1))
    assert earlier_count == total - 5
    earlier, earlier_count = runtime.history(sid, limit=5, before=records[0].seq)
    assert [r.seq for r in earlier] == list(range(total - 9, total - 4))
    assert earlier_count == total - 10


def test_rename_archive_and_delete_to_the_trash(serving, paths, tmp_path):
    runtime = serving({
        "q": ScriptedModel([{"content": "x"}]),
        "j": ScriptedModel([bg(held("go", "true")),
                            {"content": "started"}, {"content": "ended"}]),
    })
    sid = send(runtime, "q")["session"]
    settle(runtime)
    runtime.rename(sid, "  port ledger notes  ")
    assert runtime.store.session(sid)["title"] == "port ledger notes"
    with pytest.raises(rt.Refused, match="empty"):
        runtime.rename(sid, " ")
    runtime.archive(sid)
    assert [r["id"] for r in runtime.sessions(archived=True)] == [sid]
    assert runtime.sessions(archived=False) == []
    runtime.archive(sid, False)
    assert runtime.sessions(workspace="/elsewhere") == []
    log = paths.sessions / f"{sid}.jsonl"
    content = log.read_bytes()
    where = runtime.delete(sid)
    assert not log.exists()
    trashed = list((paths.trash).rglob(f"{sid}.jsonl"))
    assert where.startswith(str(paths.trash))
    assert len(trashed) == 1 and trashed[0].read_bytes() == content
    assert runtime.store.session(sid) is None and runtime.sessions() == []
    # A session whose job runs isn't deleted until the job ends
    busy = send(runtime, "j")["session"]
    # Its turn ended on "started" while the job holds (under load the turn
    # can still be running when the job has started)
    wait_for(lambda: runtime.services["jobs"].store.jobs(busy, running=True)
             and busy not in runtime.runners
             and busy not in runtime.store.waiting_sessions())
    with pytest.raises(rt.Refused, match="job"):
        runtime.delete(busy)
    release(runtime, tmp_path, "go")
    settle(runtime)
    runtime.delete(busy)
    assert list((paths.trash).rglob("job-*"))


def test_the_server_streams_the_list_and_takes_the_new_messages(server, paths):
    from client.connection import Connection

    server.models["q"] = ScriptedModel([{"content": "one"}])
    connection = Connection(paths)
    stream = connection.watch_list()
    lists = []
    by_id = {}
    current = []

    def follow():
        for event in stream:
            lists.append(event)
            current[:] = session_list.apply_list_event(by_id, event)

    reader = threading.Thread(target=follow, daemon=True)
    reader.start()
    try:
        wait_for(lambda: lists and lists[0] == {"sessions": []})
        sid = socket_send("q")["session"]
        wait_for(lambda: current and current[0]["unseen"])
        assert "upsert" in lists[-1]
        connection.mark_seen(sid, 99)
        wait_for(lambda: current and not current[0]["unseen"])
        connection.rename(sid, "renamed")
        wait_for(lambda: current and current[0]["title"] == "renamed")
        assert connection.hello()["last_session"] == sid
        connection.archive(sid)
        wait_for(lambda: current == [])
        assert "remove" in lists[-1]
        # An archived session is no longer the one a bare `zero` at / opens
        assert connection.hello()["last_session"] is None
        assert [r["id"] for r in connection.sessions(archived=True)] == [sid]
        records, earlier_count = connection.history(sid, limit=1)
        assert earlier_count > 0 and len(records) == 1
        with pytest.raises(Exception, match="answered"):
            connection.continue_session(sid)
        assert connection.set(sid, mode="readOnly")["set"] == {"mode": "readOnly"}
        with pytest.raises(Exception, match="unknown mode"):
            connection.set(sid, mode="reckless")
        assert "trash" in connection.delete(sid)
    finally:
        stream.close()
        reader.join(5)


def test_a_switch_reaches_the_next_turn_and_the_model_is_told(serving, paths):
    model = ScriptedModel([{"content": "one"}, {"content": "two"}])
    runtime = serving({"q": model})
    sid = send(runtime, "q")["session"]
    settle(runtime)
    updated = runtime.set_session(sid, mode="readOnly", model="other")
    assert updated["set"] == {"mode": "readOnly", "model": "other"}
    assert updated["next_turn"] is False
    assert updated["effective_pins"]["mode"] == "readOnly"
    assert updated["effective_pins"]["model"] == "other"
    row = runtime.sessions()[0]
    assert (row["mode"], row["model"], row["pending"]) == ("readOnly", "other", [])
    send(runtime, "r", session=sid)
    settle(runtime)
    records = log_of(paths, sid)
    [switch] = [r for r in records if timeline.is_switch(r)]
    assert switch.entry.get("to") == {"mode": "readOnly", "model": "other"}
    assert switch.entry.get("settings")["mode"] == "readOnly"
    text = switch.entry.get("text")
    assert text.splitlines() == [
        '<notice from="environment">',
        "The user changed these session settings.",
        "- mode: workspace → readOnly — permission requests for tool calls are refused "
        "(sandbox: on, read-only. Commands can write to $TMPDIR. The sandbox hides this instance's "
        "home, runtime files and credentials, with selected skills, session files and managed worktrees shared back. "
        "Ordinary host files are readable. Writable folders include Git metadata and project instructions. "
        "Managed worktrees keep their host-owned links and shared repository read-only.)",
        "- model: scripted → other",
        "</notice>",
    ]
    assert text.startswith('<notice from="environment">')
    assert "network:" not in text and "workspace:" not in text
    system = model.calls[-1][0]["content"]
    assert "sandbox: on, read-only" in system
    assert "- mode: readOnly — permission requests for tool calls are refused" in system
    # Before the turn's own message, so the model reads it first
    assert records[records.index(switch) + 1].entry.get("text") == "r"
    assert text in [m["content"] for m in model.calls[-1]]
    assert timeline.running_with(records)["mode"] == "readOnly"
    assert timeline.settings_now(records)["mode"] == "readOnly"
    assert runtime.live[sid].settings["mode"] == "readOnly"
    assert runtime.store.session(sid)["switch"] is None
    # A third turn has nothing new to say
    send(runtime, "s", session=sid)
    settle(runtime)
    assert len([r for r in log_of(paths, sid) if timeline.is_switch(r)]) == 1


def test_a_switch_waits_for_the_turn_that_runs(serving, paths, tmp_path):
    model = ScriptedModel([
        bash(held("go", "echo one")), {"content": "first"}, {"content": "second"},
    ])
    runtime = serving({"q": model})
    sid = send(runtime, "q")["session"]
    wait_for(
        lambda: any(entries.has(r.entry, "assistant_reply") for r in log_of(paths, sid))
    )
    assert runtime.set_session(sid, mode="readOnly")["next_turn"] is True
    assert runtime.sessions()[0]["pending"] == ["mode"]
    release(runtime, tmp_path, "go")
    settle(runtime)
    records = log_of(paths, sid)
    assert not any(timeline.is_switch(r) for r in records)
    assert records[0].entry.get("settings")["mode"] == "workspace"
    send(runtime, "r", session=sid)
    settle(runtime)
    records = log_of(paths, sid)
    switch = next(r for r in records if timeline.is_switch(r))
    first_end = next(r for r in records if entries.has(r.entry, "turn_end"))
    assert switch.seq > first_end.seq
    assert runtime.sessions()[0]["pending"] == []


def test_a_switch_names_a_known_mode_and_a_real_folder(serving, tmp_path):
    runtime = serving({"q": ScriptedModel([{"content": "one"}])})
    sid = send(runtime, "q")["session"]
    settle(runtime)
    for values, error in [
        ({"mode": "reckless"}, "unknown mode"),
        ({"model": " "}, "needs a name"),
        ({"workspace": "relative"}, "absolute"),
        ({"workspace": str(tmp_path / "missing")}, "no folder"),
        ({}, "nothing to set"),
    ]:
        with pytest.raises(rt.Refused, match=error):
            runtime.set_session(sid, **values)
    with pytest.raises(rt.Refused, match="no session"):
        runtime.set_session("nope", mode="readOnly")
    assert runtime.set_session(sid, workspace=str(tmp_path))["set"] == {
        "workspace": str(tmp_path),
    }


# ------------------------------------------------------------ the screen


class Stream:
    """A watch that yields its events, then waits until it is closed."""

    def __init__(self, events):
        # As the server sends them (server/replies.py)
        self.events = [wire_event(event) for event in events]
        self.bye = None
        self.closed = threading.Event()

    def __iter__(self):
        yield from self.events
        self.closed.wait(10)

    def close(self):
        self.closed.set()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


# The thread the full screen draws on while `drive` runs it: a call an app
# module makes to the server from it is design rule 12 broken
# The modes as the server's hello names them
MODES = assembly.mode_rows()
DRAWING = {"thread": None}


class FakeZeroServer:
    source = "terminal-1"

    def __getattribute__(self, name):
        found = object.__getattribute__(self, name)
        if name.startswith("_") or not callable(found):
            return found
        seen = object.__getattribute__(self, "on_drawing_thread")

        def called(*args, **options):
            if threading.get_ident() == DRAWING["thread"]:
                caller = sys._getframe(1).f_globals.get("__name__", "")
                if caller.startswith("apps."):
                    seen.append(f"{caller}: {name}")
            return found(*args, **options)

        return called

    def __init__(self, sessions, logs):
        self.rows = sessions
        self.logs = logs
        # What the full screen asked on its drawing thread: nothing, ever
        self.on_drawing_thread = []
        self.sent = []
        self.seen_calls = []
        self.streams = []
        self.sets = []
        # What `set` changed, by session
        self.now = {}

    def sessions(self, archived=None, workspace=None):
        return [r for r in self.rows if archived is None
                or r["archived"] == archived]

    def history(self, sid, after=0, limit=None, before=None):
        # As the server pages its log: before a seq, the last `limit`, and how
        # many earlier ones there are
        selected = [r for r in self.logs.get(sid, [])
                    if r.get("seq", 0) > after
                    and (before is None or r.get("seq", 0) < before)]
        records = wire.records(entry_records(selected))
        if limit is not None and len(records) > limit:
            return records[-limit:], len(records) - limit
        return records, 0

    def watch(self, sid, after=0):
        stream = Stream([])
        self.streams.append(stream)
        return stream

    def watch_list(self, *, archived):
        stream = Stream([{"sessions": self.sessions(archived=archived)}])
        self.streams.append(stream)
        return stream

    def mark_seen(self, sid, seq):
        self.seen_calls.append((sid, seq))

    def send(self, text, **options):
        self.sent.append((text, options))
        handled_as = "reply" if options.get("reply_to") else "steered"
        return {"session": options["session"] or "made",
                "handled_as": handled_as, "id": f"m{len(self.sent)}"}

    def stop(self, sid):
        return {"stopped": True, "withdrawn": []}

    def set(self, sid, **values):
        self.sets.append((sid, values))
        self.now.setdefault(sid, {}).update(values)
        return {"set": values, "next_turn": False}

    def model_window(self, model):
        return {
            "url": "http://fixture.invalid/v1",
            "context_window": 32_768,
            "source": "catalog",
            "automatic_window": 32_768,
        }

    def set_model_window(self, model, url, context_window):
        return {"ok": True}

    def utilities(self, model=None):
        return {
            "ok": True,
            "active_server": None,
            "capabilities": {
                "search_service": {
                    "capability": "search",
                    "implemented": True, "available": True,
                    "auto_service": None,
                    "services": [
                        {
                            "name": "tavily",
                            "title": "Tavily",
                            "label": "Tavily",
                            "keyless": False,
                            "available": True,
                        },
                    ],
                },
                "stt_service": {
                    "capability": "stt",
                    "implemented": True, "available": False,
                    "auto_service": None, "services": [],
                },
                "tts_service": {
                    "capability": "tts",
                    "implemented": False, "available": False,
                    "auto_service": None, "services": [],
                },
                "image_service": {
                    "capability": "image",
                    "implemented": False, "available": False,
                    "auto_service": None, "services": [],
                },
                "video_service": {
                    "capability": "video",
                    "implemented": False, "available": False,
                    "auto_service": None, "services": [],
                },
            },
        }

    def runs_with(self, sid):
        """What a session's next turn runs with, as the server says it."""
        row = next(r for r in self.rows if r["id"] == sid)
        return {"mode": row["mode"], "model": row["model"],
                "workspace": row["workspace"], "thinking_effort": "high",
                **self.now.get(sid, {})}

    def continue_session(self, sid):
        raise ProtocolError("its last turn was answered; send a message instead")

    def settings(self):
        """As the server serves them: config.toml as it stands."""
        config = settings.Config()
        return config.listing(), config.error

    def servers(self):
        # New sessions' model can start: no "Connect a model" in front
        return {"ok": True, "servers": [], "default": "deepseek/swift",
                "not_ready_reason": None}

    def read(self, sid, *, limit, include_usage):
        return {"runs_with": self.runs_with(sid)}

    # What the fixture declares for each route.
    measured = {}
    effort_support = {}

    def features(self, model, test=False, *, cached_only=False, tools=False):
        found = self.measured.get(model, {})
        support = self.effort_support.get((model, tools), {
            "low": True, "high": True, "medium": True, "xhigh": True,
        })
        values = [value for value, accepted in support.items() if accepted]
        return {"ok": True, "model": model, "api": "chat_completions",
                "measured_at": "now", "features": found, "thinking_effort": {
                    "status": "verified_values" if values else "unknown",
                    "values": values, "thinking_toggle": False,
                    "exhaustive": False, "evidence": support,
                }}

    def set_setting(self, name, value):
        problem = settings.Config().set(name, value)
        if problem:
            raise ProtocolError(problem)
        return {"set": {name: value}}

    def jobs(self, sid):
        raise ValueError("a bug in the server's reply")

    def user_messages(self, sid):
        return [{"seq": r["seq"], "time": r["time"], "text": r["text"]}
                for r in reversed(self.logs.get(sid, [])) if r["type"] == "user"]

    def rewind(self, sid, seq):
        self.rewound = (sid, seq)
        log = self.logs[sid]
        text = next(r["text"] for r in log if r["seq"] == seq)
        record = {"seq": log[-1]["seq"] + 1, "type": "rewind", "parent": seq - 1,
                  "left_from": seq, "left_to": log[-1]["seq"], "text": "[Rewound]",
                  "time": "2026-11-09T10:00:00+00:00"}
        self.logs[sid] = [r for r in log if r["seq"] < seq] + [record]
        return {"rewind": record, "text": text}

    def compact(self, sid, instructions=None):
        self.compacted = (sid, instructions)
        return {"compacting": "now"}

    def fork(self, sid, seq=None):
        self.forked = (sid, seq)
        new = row("b", "here")
        new["parent"] = sid
        self.rows.append(new)
        self.logs["b"] = [r for r in self.logs[sid] if seq is None or r["seq"] < seq]
        text = "" if seq is None else next(
            r["text"] for r in self.logs[sid] if r["seq"] == seq)
        return {"session": new, "text": text}


@pytest.fixture(autouse=True)
def dark_desktop(monkeypatch):
    # The screen tests never ask the real desktop for its theme
    from apps.tui import app
    monkeypatch.setattr(app.terminal, "GDBUS", None)


def drive(app, steps, size=(100, 30)):
    """Run the CLI headless (Textual's pilot) through `steps(pilot)`, once
    what it asked the server as it opened has come back. No call to the
    server is made on the drawing thread meanwhile (design rule 12)."""

    async def run():
        async with app.run_test(size=size) as pilot:
            await until(pilot, lambda: app.requests.open == 0)
            await pilot.pause()
            await steps(pilot)

    DRAWING["thread"] = threading.get_ident()
    try:
        asyncio.run(run())
    finally:
        DRAWING["thread"] = None
    assert getattr(app.connection, "on_drawing_thread", []) == []


async def until(pilot, predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "condition did not become true"
        await pilot.pause(0.05)


def shown(widget):
    return str(widget.render())


def said(app):
    """The user's messages in the transcript, in order."""
    return [w.said for w in app.view.query(".you .words")]


ASK_LOG = [
    {"seq": 1, "type": "session", "time": "2026-10-29T10:00:00+00:00"},
    {"seq": 2, "type": "user", "text": "download it", "time":
     "2026-10-29T10:00:00+00:00"},
    {"seq": 3, "type": "assistant", "message": {"content": "", "tool_calls": [{
        "id": "c9", "function": {"name": "run_command", "arguments": json.dumps({
            "command": "curl -o /tmp/x URL", "outside_sandbox": True,
        })},
    }]}},
    {"seq": 4, "type": "ask", "ask": "ask-b", "call": "c9", "tool": "run_command",
     "command": "curl -o /tmp/x URL", "why": "the sandbox has no network",
     "reason": "the sandbox has no network",
     "notes": {"rule": {"rule": "outside_sandbox"}},
     "time": "2026-10-29T10:00:01+00:00"},
]


def test_alt_down_goes_to_the_ask_and_its_box_takes_the_reply_marked_for_it():
    from apps.tui.app import ZeroApp

    zero = FakeZeroServer([
        row("a", "here", updated_at=5),
        row("b", "download test", state="waiting", ask=ask(1), seen_seq=0),
        row("c", "eval notes", unseen=True, updated_at=3),
    ], {"a": [], "b": ASK_LOG})
    app = ZeroApp(zero, "/w", session="a")

    async def steps(pilot):
        await until(pilot, lambda: app.lists.sessions)
        await pilot.pause(0.3)
        attention = shown(app.view.query_one("#attention"))
        assert "? download test (/w) waits for you" in attention
        assert "● eval notes (/w) has news" in attention
        await pilot.press("alt+down")
        await until(pilot, lambda: app.client.session == "b")
        assert render.entries.ask_id(app.client.ask) == "ask-b"
        app.last_key = 0
        await until(pilot, app.box_showing)
        await pilot.pause(0.3)
        assert app.focused.id == "reply"
        assert "curl -o /tmp/x URL" in shown(app.view.query_one("#askbox .head"))
        # Typing in the box doesn't close it (its delay is for the input's keys)
        await pilot.press(*"sure, go ahead")
        assert app.box_showing()
        await pilot.press("enter")
        await until(pilot, lambda: zero.sent)
        text, options = zero.sent[0]
        assert text == "sure, go ahead"
        assert options["session"] == "b" and options["reply_to"] == "ask-b"
        assert ("b", 4) in zero.seen_calls
        # The command and the agent's reason; nothing the rules put before it
        assert shown(app.view.query_one("#askbox .head")) == (
            "$ curl -o /tmp/x URL\nthe sandbox has no network\n"
            "? Do you want to proceed?\n› 1. Yes\n  2. No\n"
            "  ↑/↓ and Enter, a number, or type an answer"
        )
        # The pending command is visible. Its permission receipt stays out of chat.
        assert app.view.query(".tool.waiting")
        assert "sure, go ahead" not in said(app)
        app.followed(wire_event({"record": {
            "seq": 5, "type": "answer", "ask": "ask-b", "yes": True,
            "inbox": "m1", "text": "sure, go ahead", "source": "terminal-1",
        }}), app.generation)
        await pilot.pause(0.1)
        assert "sure, go ahead" not in said(app)
        assert len(zero.sent) == 1
        await pilot.press("alt+up")
        await until(pilot, lambda: app.client.session == "a")
        await pilot.press("ctrl+d")

    drive(app, steps)
    assert all(stream.closed.is_set() for stream in zero.streams)


def test_narrow_session_list_scrolls_to_the_selected_row():
    from rich.cells import cell_len
    from textual.containers import VerticalScroll

    from apps.tui.app import ZeroApp
    from apps.tui.session_list_view import SessionListView

    rows = [row(str(i), f"Review {i} in a workspace with a long name", created_at=i, updated_at=50-i) for i in range(40)]
    app = ZeroApp(FakeZeroServer(rows, {"0": []}), "/w", session="0")

    async def steps(pilot):
        await until(pilot, lambda: app.lists.sessions)
        await pilot.press("ctrl+o")
        await until(pilot, lambda: isinstance(app.screen, SessionListView))
        view = app.screen
        scroll = view.query_one(VerticalScroll)
        await until(pilot, lambda: scroll.max_scroll_y > 0)
        view.action_move(40)
        await until(pilot, lambda: scroll.scroll_y == scroll.max_scroll_y)
        assert view.chosen()[1]["id"] == "0"
        assert "Review 0" in shown(view.query_one("#preview"))
        rows = view.query_one("#rows")
        for width in (92, 124, 52):
            await pilot.resize_terminal(width, 18)
            await until(pilot, lambda: rows.fitted_width == rows.size.width)
            assert max(map(cell_len, shown(rows).splitlines())) == rows.size.width
            assert scroll.scroll_y == scroll.max_scroll_y and view.chosen()[1]["id"] == "0"
        view.action_move(-40)
        await until(pilot, lambda: scroll.scroll_y == 0)
        await pilot.press("escape", "ctrl+d")

    drive(app, steps, size=(52, 18))


def test_ctrl_o_opens_the_sessions_view_and_its_first_line_makes_a_new_one():
    from apps.tui.app import ZeroApp
    from apps.tui.session_list_view import SessionListView

    zero = FakeZeroServer(
        [row("a", "here", created_at=3, updated_at=15), row("b", "other", created_at=7, updated_at=9)],
        {"a": []},
    )
    app = ZeroApp(zero, "/w", session="a")

    async def steps(pilot):
        await until(pilot, lambda: app.lists.sessions)
        await pilot.press("ctrl+o")
        await until(pilot, lambda: isinstance(app.screen, SessionListView))
        view = app.screen
        rows = shown(view.query_one("#rows"))
        assert "+ New session in /w" in rows
        assert rows.index("other") < rows.index("here")
        # The session view is gone from the window: this view is all of it
        assert not app.screen.query("#message")
        await pilot.press(*"oth")
        assert [kind for kind, _, _ in view.entries()] == ["new", "row"]
        assert shown(view.query_one("#preview")) == ""
        await pilot.press("down")
        assert "other" in shown(view.query_one("#preview"))
        await pilot.press("up", "enter")
        await until(pilot, lambda: app.screen is app.view)
        assert app.client.session is None and app.client.workspace == "/w"
        assert shown(app.view.query_one("#title")) == "new session · /w"
        assert not app.view.query(".note")
        await pilot.press("ctrl+d")

    drive(app, steps)


def test_entering_a_session_puts_the_cursor_in_the_input():
    # No click on the input after each switch
    from apps.tui.app import ZeroApp
    from apps.tui.session_list_view import SessionListView

    zero = FakeZeroServer(
        [row("a", "here", created_at=3, updated_at=15), row("b", "other", created_at=7, updated_at=9)],
        {"a": [], "b": []},
    )
    app = ZeroApp(zero, "/w", session="a")

    async def steps(pilot):
        await until(pilot, lambda: app.lists.sessions)
        # Focus elsewhere, as a click in the transcript leaves it
        app.set_focus(None)
        await pilot.press("ctrl+o")
        await until(pilot, lambda: isinstance(app.screen, SessionListView))
        await pilot.press(*"oth", "down", "enter")
        await until(pilot, lambda: app.client.session == "b")
        await pilot.pause(0.2)
        assert app.focused is not None and app.focused.id == "message"
        # Back from a view with Esc, too
        app.set_focus(None)
        await pilot.press("ctrl+o")
        await until(pilot, lambda: isinstance(app.screen, SessionListView))
        await pilot.press("escape")
        await until(pilot, lambda: app.screen is app.view)
        await pilot.pause(0.2)
        assert app.focused is not None and app.focused.id == "message"
        await pilot.press("ctrl+d")

    drive(app, steps)


def test_find_searches_this_whole_session_and_keeps_the_draft():
    from apps.tui.app import ZeroApp
    from apps.tui.find_view import FindView

    log = [{"seq": n, "type": "user", "text": f"message {n}", "inbox": n} for n in range(1, 65)]
    log[0]["text"] = "A [Trail] map"
    log[-1]["text"] = "Check [trail] markers and routes"
    other = [{"seq": 1, "type": "user", "text": "[trail] elsewhere", "inbox": 1}]
    zero = FakeZeroServer([row("a", "Long"), row("b", "Other")], {"a": log, "b": other})
    app = ZeroApp(zero, "/w", session="a")

    async def steps(pilot):
        await until(pilot, lambda: said(app))
        assert "A [Trail] map" not in said(app)
        await pilot.press(*"Draft", "ctrl+f")
        await until(pilot, lambda: isinstance(app.screen, FindView))
        view = app.screen
        await pilot.resize_terminal(46, 18)
        await until(pilot, lambda: view.size.width == 46 and view.query_one(".view-keys").size.height == 1)
        view.query_one("#find-text").value = "[trail]"
        await until(pilot, lambda: len(view.hits) == 2)
        assert "A [Trail] map" in shown(view.query_one("#match"))
        await pilot.press("enter")
        assert "2 of 2" in shown(view.query_one("#matches"))
        assert "markers" in shown(view.query_one("#match"))
        await pilot.press("shift+enter")
        assert "1 of 2" in shown(view.query_one("#matches"))
        view.query_one("#find-text").value = "r"
        await until(pilot, lambda: len(view.hits) == 5)
        await pilot.press("shift+enter")
        assert "5 of 5" in shown(view.query_one("#matches"))
        assert "routes" in shown(view.query_one("#match"))
        await pilot.press("escape")
        await until(pilot, lambda: app.screen is app.view)
        assert app.view.query_one("#message").value == "Draft"
        assert not zero.sent
        await pilot.press("ctrl+d")

    drive(app, steps)


def test_a_session_opens_with_its_last_50_records_and_more_come_at_the_top():
    # Load on scroll, 50 records on entry
    from apps.tui.app import ZeroApp
    from apps.tui.widgets import Transcript

    log = [{"seq": n, "type": "user", "text": f"message {n}", "inbox": n}
           for n in range(1, 121)]
    zero = FakeZeroServer([row("a", "long")], {"a": log})
    app = ZeroApp(zero, "/w", session="a")

    def first_shown():
        return int(said(app)[0].split()[-1])

    async def to_top(pilot, transcript):
        # As the wheel does: the user's scroll noted, then made
        transcript.user_scrolls()
        transcript.scroll_to(y=0, animate=False, immediate=True)
        await pilot.pause(0.3)

    async def steps(pilot):
        await until(pilot, lambda: said(app))
        # The opening settles (its blocks keep the view at the end) before
        # anyone scrolls
        await pilot.pause(0.3)
        transcript = app.view.query_one(Transcript)
        assert first_shown() == 71 and said(app)[-1] == "message 120"
        head = shown(transcript.children[0])
        assert "70 earlier records" in head
        await to_top(pilot, transcript)
        await until(pilot, lambda: first_shown() == 21)
        assert "20 earlier records" in shown(transcript.children[0])
        # The line before it went
        assert not any("70 earlier" in shown(widget)
                       for widget in transcript.children)
        # The view stays on what it showed: the new records are above it (a
        # scroll after the next refresh, late under load)
        await until(pilot, lambda: transcript.scroll_y > 0)
        assert not transcript.following
        # At the top already, the wheel up loads the rest
        await to_top(pilot, transcript)
        transcript.on_mouse_scroll_up(None)
        await until(pilot, lambda: first_shown() == 1)
        assert len(said(app)) == 120
        assert "the start" in shown(transcript.children[0])
        await to_top(pilot, transcript)
        assert len(said(app)) == 120
        await pilot.press("ctrl+d")

    drive(app, steps)


def test_queue_default_controls_enter_and_leaves_explicit_follow_ups_alone():
    from apps.tui.app import ZeroApp

    zero = FakeZeroServer([row("a", "here")], {"a": []})
    app = ZeroApp(zero, "/w", session="a", defaults={"queue_messages": True})

    async def steps(pilot):
        await pilot.press("q", "enter")
        await until(pilot, lambda: len(zero.sent) == 1)
        assert zero.sent[0][1]["when_busy"] == "queue"
        app.set_setting("queue_messages", False)
        await until(pilot, lambda: not app.defaults["queue_messages"])
        await pilot.press("s", "enter", "f", "ctrl+j")
        await until(pilot, lambda: len(zero.sent) == 3)
        assert zero.sent[1][1].get("when_busy", "steer") == "steer"
        assert zero.sent[2][1]["when_busy"] == "queue"
        await pilot.press("ctrl+d")

    drive(app, steps)


def test_a_stop_puts_what_the_turn_hadnt_taken_back_in_the_input():
    from apps.tui.app import ZeroApp

    zero = FakeZeroServer([row("a", "here")], {"a": []})
    app = ZeroApp(zero, "/w", session="a")

    async def steps(pilot):
        await pilot.press(*"look at /var too", "enter")
        await until(pilot, lambda: said(app) == ["look at /var too"])
        event = {"withdrawn": [
            {"id": "m1", "text": "look at /var too", "source": "terminal-1"},
        ]}
        app.client.event(wire_event(event))
        app.followed(wire_event(event), app.generation)
        await pilot.pause(0.1)
        # It never reached ZERO: it leaves the transcript for the input
        assert said(app) == []
        field = app.view.query_one("#message")
        assert field.value == "look at /var too"
        # Ctrl+J sends it again, as a follow-up for after the answer
        await pilot.press("ctrl+j")
        await until(pilot, lambda: zero.sent)
        assert zero.sent[1][0] == "look at /var too"
        assert zero.sent[1][1]["when_busy"] == "queue"
        await pilot.press("ctrl+d")

    drive(app, steps)


@pytest.mark.parametrize("order", ["receipt-first", "watch-first", "send-ack-last"])
def test_ctrl_c_restores_withdrawals_once_even_across_a_watch_gap(order, monkeypatch):
    from apps.tui.app import ZeroApp

    watch_first = order == "watch-first"
    late_ack = order == "send-ack-last"
    send_started, release_send = threading.Event(), threading.Event()
    stop_started, release_stop, receipt_handled = (threading.Event() for _ in range(3))
    withdrawn = [
        {"id": "m1", "text": "queued text", "source": "terminal-1",
         "attachments": ["file-1"]},
        {"id": "someone-else", "text": "foreign", "source": "terminal-2",
         "attachments": ["file-2"]},
    ]

    class StopReceipt(FakeZeroServer):
        def send(self, text, **options):
            if late_ack:
                send_started.set()
                assert release_send.wait(5)
            return super().send(text, **options)

        def stop(self, sid):
            assert sid == "a"
            stop_started.set()
            assert release_stop.wait(5)
            return {"stopped": True, "withdrawn": withdrawn}

        def get_attachment(self, attachment_id, session=None):
            assert session == "a" and attachment_id == "file-1"
            return {"attachment_id": attachment_id, "name": "notes.txt", "size_bytes": 20}

    zero = StopReceipt([row("a", "here")], {"a": []})
    app = ZeroApp(zero, "/w", session="a")
    stopped = app.stopped

    def got_receipt(client, receipt):
        stopped(client, receipt)
        receipt_handled.set()

    monkeypatch.setattr(app, "stopped", got_receipt)

    async def steps(pilot):
        field = app.view.query_one("#message")
        field.value = "queued text"
        if late_ack:
            app.client.running = True
        await pilot.press("ctrl+j")
        if late_ack:
            await until(pilot, send_started.is_set)
        else:
            await until(pilot, lambda: said(app) == ["queued text"])
        unsend = app.transcript.unsend
        removed = []

        def record_unsend(identifier):
            removed.append(identifier)
            unsend(identifier)

        monkeypatch.setattr(app.transcript, "unsend", record_unsend)
        field.value = "next draft"
        if not watch_first:
            app.stop_following()
        await pilot.press("ctrl+c")
        await until(pilot, stop_started.is_set)

        def watch_withdrawal():
            event = {"withdrawn": withdrawn}
            app.client.event(event)
            app.followed(event, app.generation)

        if watch_first:
            watch_withdrawal()
            assert field.value == "queued text\n\nnext draft"
        release_stop.set()
        await until(pilot, receipt_handled.is_set)
        assert field.value == "queued text\n\nnext draft"
        assert [item["attachment_id"] for item in app.staged_attachments] == ["file-1"]
        if not watch_first:
            app.follow(0)
            watch_withdrawal()
        assert field.value == "queued text\n\nnext draft"
        assert [item["attachment_id"] for item in app.staged_attachments] == ["file-1"]
        assert removed == ["m1"]
        if late_ack:
            release_send.set()
            await until(pilot, lambda: app.client.composer_sends is None)
        await pilot.pause()
        assert not said(app)

    try:
        drive(app, steps)
    finally:
        release_stop.set()
        release_send.set()


TWO_TURNS = [
    {"seq": 1, "type": "session", "time": "2026-11-09T09:00:00+00:00"},
    {"seq": 2, "type": "user", "text": "first ask", "time":
     "2026-11-09T09:00:00+00:00"},
    {"seq": 3, "type": "assistant", "message": {"content": "one"},
     "time": "2026-11-09T09:00:01+00:00"},
    {"seq": 4, "type": "user", "text": "second ask", "time":
     "2026-11-09T09:01:00+00:00"},
    {"seq": 5, "type": "assistant", "message": {"content": "two"},
     "time": "2026-11-09T09:01:01+00:00"},
]


def test_rewind_picks_a_message_and_puts_it_back_in_the_input():
    from apps.tui.app import ZeroApp

    zero = FakeZeroServer([row("a", "here")], {"a": list(TWO_TURNS)})
    app = ZeroApp(zero, "/w", session="a")

    async def steps(pilot):
        await until(pilot, lambda: said(app) == ["first ask", "second ask"])
        app.command("/rewind", "")
        await pilot.pause(0.1)
        # The newest first: Enter takes "second ask"
        await pilot.press("enter")
        await until(pilot, lambda: getattr(zero, "rewound", None) == ("a", 4))
        await until(pilot, lambda: said(app) == ["first ask"])
        assert app.view.query_one("#message").value == "second ask"
        assert any("rewound here" in shown(w) for w in app.view.query(".note"))
        await pilot.press("ctrl+d")

    drive(app, steps)


def test_fork_opens_the_new_session_from_all_of_the_conversation():
    from apps.tui.app import ZeroApp

    zero = FakeZeroServer([row("a", "here")], {"a": list(TWO_TURNS)})
    app = ZeroApp(zero, "/w", session="a")

    async def steps(pilot):
        await until(pilot, lambda: said(app) == ["first ask", "second ask"])
        app.command("/fork", "")
        await pilot.pause(0.1)
        await pilot.press("enter")
        await until(pilot, lambda: app.client.session == "b")
        assert zero.forked == ("a", None)
        assert said(app) == ["first ask", "second ask"]
        assert app.view.query_one("#message").value == ""
        await pilot.press("ctrl+d")

    drive(app, steps)


def test_one_retry_history_per_request_only_reports_confirmed_recovery():
    from apps.tui.app import ZeroApp
    from apps.tui.widgets import ModelRetry

    app = ZeroApp(FakeZeroServer([row("a")], {"a": []}), "/w", session="a")

    def record(seq, kind, **fields):
        app.followed(wire_event({"record": {"seq": seq, "type": kind, **fields}}))

    async def steps(pilot):
        record(2, "user", text="Check", source="terminal-1")
        for attempt in (1, 2):
            record(2 + attempt, "retry", step=1, retry=attempt, delay=1, model_failure={
                "server": "google", "server_title": "Google Gemini", "operation": "generate_reply",
                "observation": f"Connection error {attempt}.", "next_action": "retry",
            })
        await pilot.pause()
        view = app.view.query_one(ModelRetry)
        assert view.display and view.title == "Retrying Google Gemini… · 2"
        record(5, "assistant", step=1, retries=2, message={"content": "Received."})
        await pilot.pause()
        assert not view.display
        await pilot.press("ctrl+t")
        assert view.display and view.title == "Recovered · Google Gemini · 2 retries"
        assert "Connection error 1." in str(view.details.content)
        assert "Connection error 2." in str(view.details.content)

    drive(app, steps)


def test_a_reply_streams_in_and_its_record_takes_its_place():
    # The server's drafts show as ZERO's message growing, with a mark at
    # its end; the reply's record replaces it, and a retry drops it
    from apps.tui.app import ZeroApp

    zero = FakeZeroServer([row("a", "here")], {"a": []})
    app = ZeroApp(zero, "/w", session="a")

    def drafted():
        return [w for w in app.view.query(".zero.draft Markdown")]

    async def steps(pilot):
        app.followed(wire_event({"record": {"seq": 2, "type": "user", "text": "q",
                                 "source": "terminal-1"}}))
        # Opening activity exposes provider summaries without making them replies.
        app.followed(wire_event({"draft": {"step": 1, "text": "", "reasoning": 11,
                                "reasoning_text": "**Check 📎**", "calls": []}}))
        await pilot.pause(0.05)
        assert drafted() == [] and not list(app.view.query(".reasoning"))
        await pilot.press("ctrl+t")
        part = {"step": 1, "offset": 0, "delta": "", "reasoning_delta": " `now`", "reasoning": 17}
        app.followed({"draft_delta": part})
        app.followed({"draft_delta": part})
        await pilot.pause(0.1)
        [summary] = app.view.query(".reasoning")
        assert summary.display and str(summary.query_one("MarkdownParagraph").content) == "Check 📎 now"
        app.followed(wire_event({"record": {"seq": 3, "type": "assistant", "message": {
            "reasoning_content": "**Check 📎** `now`"}}}))
        await pilot.pause(0.1)
        [settled] = app.view.query(".reasoning")
        assert settled is not summary and settled.display
        assert str(settled.query_one("MarkdownParagraph").content) == "Check 📎 now"
        await pilot.press("ctrl+t")
        assert not settled.display
        # A length alone adds no message.
        app.followed(wire_event({"draft": {"step": 1, "text": "", "reasoning": 40,
                                "calls": []}}))
        await pilot.pause(0.1)
        assert drafted() == []
        app.followed(wire_event({"draft": {"step": 1, "text": "Free: ", "reasoning": 40,
                                "calls": []}}))
        delta = {"step": 1, "offset": 6, "delta": "12 GB", "reasoning": 40, "calls": []}
        app.followed({"draft_delta": {**delta, "step": 2}})
        app.followed({"draft_delta": {**delta, "offset": 5}})
        app.followed({"draft_delta": delta})
        app.followed({"draft_delta": delta})
        await pilot.pause(0.2)
        [body] = drafted()
        assert body.source == "Free: 12 GB ▍"
        app.followed(wire_event({"record": {"seq": 4, "type": "retry", "retry": 1,
                                 "error": "the model went silent for 45 s"}}))
        app.followed({"draft_delta": delta})
        await pilot.pause(0.1)
        assert drafted() == []
        app.followed({"draft_delta": {**delta, "offset": 0, "delta": "Free"}})
        await pilot.pause(0.1)
        assert len(drafted()) == 1
        app.followed(wire_event({"record": {"seq": 5, "type": "assistant", "message": {
            "content": "Free: 12 GB"}}}))
        await pilot.pause(0.2)
        assert drafted() == []
        [answer] = app.view.query(".zero Markdown")
        assert answer.source == "Free: 12 GB"
        await pilot.press("ctrl+d")

    drive(app, steps)


def test_the_progress_line_says_writing_while_a_reply_streams_in():
    client = SessionInput(None, "s")
    client.event(wire_event({"record": {"type": "user", "text": "q"}}))
    client.event(wire_event(
        {"draft": {"step": 1, "text": "", "reasoning": 9, "calls": []}}))
    assert controller.progress(client, row("s"))[0].startswith("thinking")
    delta = {"step": 1, "offset": 0, "delta": "Fr", "reasoning": 10, "calls": []}
    client.event({"draft_delta": delta})
    client.since -= 2
    assert controller.progress(client, row("s")) == ["writing 2 s"]
    assert client.draft == {"step": 1, "text": "Fr", "reasoning": 10, "calls": []}
    client.event({"draft_delta": {**delta, "step": 2, "offset": 2}})
    client.event({"draft_delta": delta})
    assert client.draft["text"] == "Fr"
    # A command streaming in is writing too
    client.event(wire_event({"record": {"type": "retry", "retry": 1, "error": "x"}}))
    assert client.draft is None
    assert controller.progress(client, row("s"))[0].startswith("thinking")
    client.event({"draft_delta": {**delta, "offset": 2}})
    assert client.draft is None
    client.event({"draft_delta": {**delta, "delta": "", "calls": ["run_command"]}})
    assert client.running and client.draft["calls"] == ["run_command"]
    assert controller.progress(client, row("s"))[0].startswith("writing")
    client.event(wire_event({"settled": {}}))
    assert client.draft is None and controller.progress(client, row("s")) == []


def test_each_speaker_has_a_mark_and_a_command_folds_to_one_line():
    from apps.tui.app import ZeroApp
    from apps.tui.widgets import Fold

    zero = FakeZeroServer([row("a", "here")], {"a": []})
    app = ZeroApp(zero, "/w", session="a")
    call = {"id": "c1", "function": {
        "name": "run_command", "arguments": json.dumps({"command": "du -sh *"}),
    }}
    output = "\n".join(f"{n} folder{n}" for n in range(12))
    records = [
        {"seq": 2, "type": "user", "text": "how big?", "source": "terminal-1",
         "time": "2026-10-29T10:00:00+00:00"},
        {"seq": 3, "type": "assistant", "message": {
            "content": "I'll **measure** them.", "tool_calls": [call],
        }},
        bash_record(4, "c1", output, 0.4),
        {"seq": 5, "type": "turn_end", "outcome": "answered", "seconds": 6,
         "time": "2026-10-29T10:00:06+00:00"},
    ]

    async def steps(pilot):
        for record in records:
            app.followed(wire_event({"record": record}))
        await pilot.pause(0.2)
        view = app.view
        assert said(app) == ["how big?"]
        assert shown(view.query_one(".you .mark")) == "❯"
        assert shown(view.query_one(".zero .mark")) == "●"
        assert view.query(".zero Markdown")
        block = view.query_one(Fold)
        assert shown(block) == "+ $ du -sh *  ✓ 0.4 s  12 lines"
        await pilot.click(Fold)
        text = shown(block)
        assert text.startswith("− $ du -sh *  ✓ 0.4 s\n0 folder0")
        assert "11 folder11" in text
        await pilot.click(Fold)
        assert "folder" not in shown(block)
        # An answered turn ends with no line of its own
        assert not view.query(".note")
        await pilot.press("ctrl+d")

    drive(app, steps)


@pytest.mark.parametrize("closed, label", [("unknown", "Outcome unknown"), ("not_started", "Not run")])
def test_terminal_entry_finishes_the_parked_call_fold(closed, label):
    from apps.tui.app import ZeroApp
    from apps.tui.widgets import Fold, Transcript

    app = ZeroApp(FakeZeroServer([row("a", "here")], {"a": []}), "/w", session="a")
    call = {"id": "c1", "function": {"name": "run_command", "arguments": '{"command":"du -sh"}'}}
    assistant = {"seq": 2, "type": "assistant", "message": {"tool_calls": [call]}}
    parked = {"seq": 3, "type": "ask", "ask": "ask-1", "call": "c1", "tool": "run_command"}
    result = entries.make("tool_result", id="result", origin="tool",
                          links=(entries.Link("answers", "c1"),),
                          fields={"ran": False, "closed": closed, "result": "The call was closed."})
    terminal = {"seq": 4, "type": "turn_end", "outcome": "failed", "entries": (result,)}

    async def steps(pilot):
        for record in (assistant, parked):
            app.followed(wire_event({"record": record}))
        await pilot.pause()
        fold = app.view.query_one(Fold)
        assert "waits for you" in shown(fold)
        app.followed(wire_event({"record": terminal}))
        await pilot.pause()
        assert app.view.query_one(Fold) is fold and f"✗ {label}" in shown(fold)
        assert fold.lines == ["The call was closed."]
        assert app.view.query_one(Transcript).calls == {}
        await pilot.press("ctrl+d")

    drive(app, steps)


def bash_record(seq, call, output, seconds, code=0):
    """A bash call's tool record as the harness writes it: its text, and
    beside it bash's fields, where the output starts and whether it failed."""
    head = f"Exit code: {code}\nWall time: {seconds} s\nOutput:\n"
    if not output:
        head += "(no output)"
    record = {"seq": seq, "type": "tool", "call": call, "ran": True,
              "result": head + output, "output_at": len(head),
              "fields": {"exit_code": code, "wall_seconds": seconds}}
    if code:
        record["failed"] = True
    return record


def test_a_tool_result_reads_as_its_outcome():
    # From the data beside the text (design rule 4): what bash's words say
    # counts for nothing
    from client.render import outcome_of

    def ran(result, fields=None, failed=False, head=""):
        data = {"ran": True, "result": head + result}
        if fields:
            data["fields"] = fields
        if failed:
            data["failed"] = True
        if head:
            data["output_at"] = len(head)
        return {"entry": {"type": "tools/result", "fields": data}}

    head = "Exit code: 2\nWall time: 0.7 s\nOutput:\n"
    assert outcome_of(ran("oops", {"exit_code": 2, "wall_seconds": 0.7},
                          failed=True, head=head)) == (False, 2, "0.7 s", ["oops"])
    head = "Exit code: 0\nWall time: 0.0 s\nOutput:\n(no output)"
    assert outcome_of(ran("", {"exit_code": 0, "wall_seconds": 0.0},
                          head=head)) == (True, 0, "0.0 s", [])
    refused = {"entry": {
        "type": "tools/result",
        "fields": {"ran": False, "result": "Not run: a rule."},
    }}
    assert outcome_of(refused)[0] is False
    assert outcome_of(ran("job-1 running for 3 s"))[:2] == (True, None)
    # Words that look like an exit code are only words
    assert outcome_of(ran("Exit code: 7\nOutput:\nx"))[:2] == (True, None)


def test_a_refusal_shows_the_steer_once_and_keeps_the_receipt_in_the_tool():
    from apps.tui.app import ZeroApp

    zero = FakeZeroServer([row("a", "here")], {"a": ASK_LOG})
    app = ZeroApp(zero, "/w", session="a")
    records = [
        # A refusal: its answer, the call closed unrun, then the same words
        # join the turn as a steer with the same inbox
        {"seq": 5, "type": "answer", "ask": "ask-b", "yes": False, "inbox": "i1",
         "text": "no, not now", "source": "terminal-7"},
        {"seq": 6, "type": "tool", "call": "c9", "closed": "not_started", "result": "Not run: cancelled"},
        {"seq": 7, "type": "user", "text": "no, not now", "steer": True,
         "inbox": "i1", "source": "terminal-7"},
        {"seq": 8, "type": "user", "text": "[go on]", "continue": True,
         "inbox": "i2", "source": "terminal-1"},
    ]

    async def steps(pilot):
        await until(pilot, lambda: app.view.query(".tool.waiting"))
        for record in records:
            app.followed(wire_event({"record": record}), app.generation)
        await pilot.pause(0.2)
        assert said(app) == ["download it", "no, not now", "/continue"]
        labels = [w.label for w in app.view.query(".you .words")]
        assert labels == ["Unknown sender", "You steer", None]
        assert "no, not now" in shown(app.view.query(".you .words")[1])
        assert "✗ Not run" in shown(app.view.query_one(".tool"))
        assert not app.view.query(".note")
        await pilot.press("ctrl+d")

    drive(app, steps)


def test_a_slash_lists_the_commands_and_enter_runs_the_chosen_one():
    from apps.tui.app import ZeroApp
    from apps.tui.dialogs import HelpView
    from apps.tui.session_list_view import SessionListView

    zero = FakeZeroServer([row("a", "here")], {"a": []})
    app = ZeroApp(zero, "/w", session="a")

    async def steps(pilot):
        await until(pilot, lambda: app.lists.sessions)
        # Tab with no list: the sessions; Tab there: back
        await pilot.press("tab")
        await until(pilot, lambda: isinstance(app.screen, SessionListView))
        await pilot.press("tab")
        await until(pilot, lambda: app.screen is app.view)
        await pilot.press("/")
        listing = app.view.query_one("#commands")
        assert listing.display
        assert shown(listing).splitlines()[0].startswith("/new")
        offered = [line.split()[0] for line in shown(listing).splitlines()]
        assert offered == [name for name in COMMANDS if name != "/skill"]
        assert offered[-6:] == ["/agents", "/boards", "/accounts", "/update", "/project", "/orchestration"]
        menu = app.view.query_one("#command-menu")
        assert menu.scroll_y == 0 and menu.max_scroll_y > 0
        assert menu.region.bottom < app.view.query_one("#status").region.y
        await pilot.press("up")
        assert app.view.chosen() == "/orchestration"
        assert menu.scroll_y == menu.max_scroll_y
        await pilot.press("down")
        assert app.view.chosen() == "/new"
        assert menu.scroll_y == 0
        await pilot.press("h")
        assert [line.split()[0] for line in shown(listing).splitlines()] == [
            "/help",
        ]
        await pilot.press("enter")
        await until(pilot, lambda: isinstance(app.screen, HelpView))
        assert "Send or steer" in shown(app.screen.query_one("#help"))
        await pilot.press("right")
        assert "Ctrl+B" in shown(app.screen.query_one("#help"))
        await pilot.press("right")
        commands = shown(app.screen.query_one("#help"))
        assert all(command in commands for command in COMMANDS)
        await pilot.press("escape")
        await until(pilot, lambda: app.screen is app.view)
        assert not listing.display
        # Tab completes the chosen one; a path is a message, not a command
        await pilot.press(*"/ren", "tab")
        assert app.view.query_one("#message").value == "/rename "
        assert not listing.display
        await pilot.press("ctrl+c")
        await pilot.press(*"/usr is big?")
        assert not listing.display
        await pilot.press("ctrl+d")

    drive(app, steps)


def test_tui_skill_completions_fetch_off_screen_and_submit_with_attachments():
    from apps.tui.app import ZeroApp

    calls = []

    class SkillCatalog(FakeZeroServer):
        def call(self, request):
            assert request["message"] == "skills/list"
            calls.append(request)
            skills = (
                [("manual", "Manual deployment.", False), ("help", "Project help.", True)]
                if request.get("workspace") == "/draft" else
                [("verify", "Verify the release.", False)]
            )
            return {"ok": True, "skills": [
                {"name": name, "description": about, "collides_with_command": collides}
                for name, about, collides in skills
            ]}

    zero = SkillCatalog([row("a", "here")], {"a": []})
    app = ZeroApp(zero, "/draft", session="a")

    async def steps(pilot):
        field = app.view.query_one("#message")
        listing = app.view.query_one("#commands")
        await until(pilot, lambda: app.client.session == "a" and ("a", "/w") in app.skill_catalogs)
        field.value = "/ver"
        await until(pilot, lambda: app.view.chosen() == "/verify")
        assert "Verify the release." in shown(listing)
        app.new_session("/draft")
        await until(pilot, lambda: (None, "/draft") in app.skill_catalogs)
        field.value = "/skill h"
        await until(pilot, lambda: app.view.chosen() == "/skill help")
        assert "Project help." in shown(listing)
        await pilot.press("tab")
        assert field.value == "/skill help "
        app.staged_attachments = [{"attachment_id": "staged", "name": "plan.txt"}]
        field.value += "with the plan"
        await pilot.press("enter")
        await until(pilot, lambda: len(zero.sent) == 1 and app.client.session == "made")
        first, options = zero.sent[0]
        assert first == "/skill help with the plan" and options["attachments"] == ["staged"]
        assert options["session"] is None and options["workspace"] == "/draft"
        field.value = "/manual now"
        await pilot.press("enter")
        await until(pilot, lambda: len(zero.sent) == 2)
        assert zero.sent[1][0] == "/manual now" and zero.sent[1][1]["session"] == "made"
        await pilot.press("ctrl+d")

    drive(app, steps)
    assert {"message": "skills/list", "session": "a"} in calls
    assert {"message": "skills/list", "workspace": "/draft"} in calls


def test_tui_cd_refreshes_skills_and_drops_the_previous_workspaces_reply():
    from apps.tui.app import ZeroApp

    skills = {
        "/workspace-a": [{"name": "work-alpha", "description": "Workspace A skill.", "collides_with_command": False}],
        "/workspace-b": [{"name": "work-beta", "description": "Workspace B skill.", "collides_with_command": False}],
    }
    calls = []

    class SkillCatalog(FakeZeroServer):
        def call(self, request):
            assert request == {"message": "skills/list", "session": "a"}
            workspace = self.now.get("a", {}).get("workspace", "/workspace-a")
            calls.append(workspace)
            return {"ok": True, "skills": skills[workspace]}

    zero = SkillCatalog([row("a", workspace="/workspace-a")], {"a": []})
    app = ZeroApp(zero, "/workspace-a", session="a", model="deepseek/swift")
    withheld = []

    def deliver(callback, result):
        if result is skills["/workspace-a"]:
            withheld.append((callback, result))
        else:
            app.run_on_screen(callback, result)

    app.requests.deliver = deliver

    async def steps(pilot):
        await until(pilot, lambda: bool(withheld))
        assert ("a", "/workspace-a") not in app.skill_catalogs
        field = app.view.query_one("#message")
        field.value = "/cd /workspace-b"
        await pilot.press("enter")
        await until(pilot, lambda: ("a", "/workspace-b") in app.skill_catalogs)
        field.value = "/work-"
        await until(pilot, lambda: app.view.chosen() == "/work-beta")

        app.run_on_screen(*withheld.pop())
        await pilot.pause()
        assert calls == ["/workspace-a", "/workspace-b"]
        assert app.client.workspace == "/workspace-b"
        assert ("a", "/workspace-a") not in app.skill_catalogs
        assert app.view.offered == [("/work-beta", "Workspace B skill.")]
        await pilot.press("ctrl+d")

    drive(app, steps)


def test_tui_external_workspace_switch_refreshes_open_skill_menu_and_drops_stale_reply():
    from apps.tui.app import ZeroApp

    skills = {
        "/workspace-a": [{"name": "work-alpha", "description": "Workspace A skill.", "collides_with_command": False}],
        "/workspace-b": [{"name": "work-beta", "description": "Workspace B skill.", "collides_with_command": False}],
    }
    calls = []
    current_workspace = ["/workspace-a"]

    class SkillCatalog(FakeZeroServer):
        def call(self, request):
            assert request == {"message": "skills/list", "session": "a"}
            workspace = current_workspace[0]
            calls.append(workspace)
            return {"ok": True, "skills": skills[workspace]}

    zero = SkillCatalog([row("a", workspace="/workspace-a")], {"a": []})
    app = ZeroApp(zero, "/workspace-a", session="a", model="deepseek/swift")
    withheld = []

    def deliver(callback, result):
        if result is skills["/workspace-a"]:
            withheld.append((callback, result))
        else:
            app.run_on_screen(callback, result)

    app.requests.deliver = deliver

    async def steps(pilot):
        await until(pilot, lambda: bool(withheld))
        field = app.view.query_one("#message")
        # Open the slash completion menu before the external switch arrives.
        field.value = "/work-"
        await pilot.pause()

        # Simulate another client switching the watched session's workspace to B.
        current_workspace[0] = "/workspace-b"
        app.lists.sessions = [row("a", workspace="/workspace-b")]
        app.listed()
        await until(pilot, lambda: ("a", "/workspace-b") in app.skill_catalogs)
        await until(pilot, lambda: app.view.chosen() == "/work-beta")

        # Deliver the earlier Workspace A response last; it must be discarded.
        app.run_on_screen(*withheld.pop())
        await pilot.pause()
        assert calls == ["/workspace-a", "/workspace-b"]
        assert app.client.workspace == "/workspace-b"
        assert ("a", "/workspace-a") not in app.skill_catalogs
        assert app.view.offered == [("/work-beta", "Workspace B skill.")]
        await pilot.press("ctrl+d")

    drive(app, steps)


def test_tui_local_cd_then_external_revert_without_intermediate_list_finishes_on_workspace_a():
    from apps.tui.app import ZeroApp

    skills = {
        "/workspace-a": [{"name": "work-alpha", "description": "Workspace A skill.", "collides_with_command": False}],
        "/workspace-b": [{"name": "work-beta", "description": "Workspace B skill.", "collides_with_command": False}],
    }
    calls = []
    current_workspace = ["/workspace-a"]

    class SkillCatalog(FakeZeroServer):
        def set(self, sid, **values):
            reply = super().set(sid, **values)
            if "workspace" in values:
                current_workspace[0] = values["workspace"]
            return reply

        def call(self, request):
            assert request == {"message": "skills/list", "session": "a"}
            workspace = current_workspace[0]
            calls.append(workspace)
            return {"ok": True, "skills": skills[workspace]}

    zero = SkillCatalog([row("a", workspace="/workspace-a")], {"a": []})
    app = ZeroApp(zero, "/workspace-a", session="a", model="deepseek/swift")
    withheld_b = []

    def deliver(callback, result):
        if result is skills["/workspace-b"]:
            withheld_b.append((callback, result))
        else:
            app.run_on_screen(callback, result)

    app.requests.deliver = deliver

    async def steps(pilot):
        await until(pilot, lambda: ("a", "/workspace-a") in app.skill_catalogs)
        field = app.view.query_one("#message")
        # Local /cd switches the TUI to Workspace B while B's skill response is delayed.
        field.value = "/cd /workspace-b"
        await pilot.press("enter")
        await until(pilot, lambda: bool(withheld_b))
        assert app.client.workspace == "/workspace-b"
        # Open the slash completion menu while waiting on B's delayed reply.
        field.value = "/work-"
        await pilot.pause()

        # Another client switches back to Workspace A before any B session-list event arrives.
        current_workspace[0] = "/workspace-a"
        zero.now["a"]["workspace"] = "/workspace-a"
        app.lists.sessions = [row("a", workspace="/workspace-a")]
        app.listed()
        await until(pilot, lambda: app.client.workspace == "/workspace-a")
        await until(pilot, lambda: len(calls) == 3)
        await until(pilot, lambda: app.view.chosen() == "/work-alpha")

        # Deliver Workspace B's delayed skill response last; it must be discarded and menu stays on A.
        app.run_on_screen(*withheld_b.pop())
        await pilot.pause()
        assert calls == ["/workspace-a", "/workspace-b", "/workspace-a"]
        assert app.client.workspace == "/workspace-a"
        assert ("a", "/workspace-b") not in app.skill_catalogs
        assert app.view.offered == [("/work-alpha", "Workspace A skill.")]
        await pilot.press("ctrl+d")

    drive(app, steps)


def test_the_theme_follows_the_desktop_and_is_dark_otherwise(monkeypatch):
    import subprocess

    from apps.tui import app
    from apps.tui.app import desktop_theme

    monkeypatch.setattr(app.terminal, "GDBUS", "gdbus")

    def answering(out, code=0):
        return lambda argv, **kw: subprocess.CompletedProcess(argv, code, out, "")

    def missing(argv, **kw):
        raise FileNotFoundError(argv[0])

    assert desktop_theme(answering("(<<uint32 2>>,)\n")) == "zero-light"
    assert desktop_theme(answering("(<<uint32 1>>,)\n")) == "zero-dark"
    assert desktop_theme(answering("(<<uint32 0>>,)\n")) == "zero-dark"
    assert desktop_theme(answering("", code=1)) == "zero-dark"
    assert desktop_theme(missing) == "zero-dark"
    monkeypatch.setattr(app.terminal, "GDBUS", None)
    assert desktop_theme(answering("(<<uint32 2>>,)\n")) == "zero-dark"


def test_dark_and_light_are_zeros_themes_and_any_other_is_textuals():
    from apps.tui import app
    from apps.tui.app import theme_for

    app.desktop_theme, before = (lambda: "zero-light"), app.desktop_theme
    try:
        assert theme_for("auto") == "zero-light"
    finally:
        app.desktop_theme = before
    assert theme_for("dark") == "zero-dark"
    assert theme_for("light") == "zero-light"
    assert theme_for("nord") == "nord"
    assert theme_for("textual-dark") == "textual-dark"


def test_an_ask_on_one_line_reads_its_reason_not_its_why():
    ask = {"tool": "run_command", "command": "curl x",
           "why": "rule: it asks to run outside the sandbox: Retrying",
           "reason": "Retrying the download"}
    assert render.ask_line(ask) == "? run_command: curl x (Retrying the download)"
    assert render.ask_line({**ask, "reason": ""}) == "? run_command: curl x"


def test_the_transcript_starts_at_the_top_and_follows_the_end_once_long():
    from apps.tui.app import ZeroApp

    zero = FakeZeroServer([row("a", "here")], {"a": []})
    app = ZeroApp(zero, "/w", session="a")

    def said_by_zero(seq):
        return {"record": {"seq": seq, "type": "assistant", "message": {
            "content": f"**line** {seq}\n\nand a second paragraph"}}}

    async def steps(pilot):
        transcript = app.transcript
        app.followed(wire_event(said_by_zero(1)), app.generation)
        await pilot.pause(0.2)
        assert transcript.scroll_y == 0 and transcript.max_scroll_y == 0
        for seq in range(2, 30):
            app.followed(wire_event(said_by_zero(seq)), app.generation)
        await pilot.pause(0.3)
        assert transcript.max_scroll_y > 0
        assert transcript.scroll_y == transcript.max_scroll_y
        # Scrolled up, it stays put and counts what comes below
        transcript.scroll_home(animate=False)
        await pilot.pause(0.1)
        app.followed(wire_event(said_by_zero(30)), app.generation)
        await pilot.pause(0.2)
        assert transcript.scroll_y == 0 and transcript.unread == 1
        await pilot.press("ctrl+d")

    drive(app, steps)


def test_a_long_command_is_one_line_until_clicked():
    from apps.tui.app import ZeroApp
    from apps.tui.widgets import Fold

    zero = FakeZeroServer([row("a", "here")], {"a": []})
    app = ZeroApp(zero, "/w", session="a")
    command = ("for f in *.log; do\n  gzip -9 \"$f\" && echo \"$f\" "
               + "x" * 120 + "\ndone")
    call = {"id": "c1", "function": {
        "name": "run_command", "arguments": json.dumps({"command": command}),
    }}

    async def steps(pilot):
        app.followed(wire_event({"record": {"seq": 2, "type": "assistant", "message": {
            "content": "", "tool_calls": [call]}}}), app.generation)
        app.followed(wire_event({"record": bash_record(3, "c1", "", 1.0)}),
                     app.generation)
        await pilot.pause(0.2)
        block = app.view.query_one(Fold)
        text = shown(block)
        assert "\n" not in text and len(text) <= block.content_size.width
        assert text.startswith("+ $ for f in *.log; do …  ✓ 1.0 s")
        await pilot.click(Fold)
        assert shown(block).splitlines()[1:] == command.replace(
            "for", "$ for", 1).splitlines()
        await pilot.press("ctrl+d")

    drive(app, steps)


def test_the_input_wraps_and_takes_new_lines_without_sending():
    from apps.tui.app import ZeroApp
    from apps.tui.widgets import MessageBox

    zero = FakeZeroServer([row("a", "here")], {"a": []})
    app = ZeroApp(zero, "/w", session="a")

    async def steps(pilot):
        await until(pilot, lambda: app.lists.sessions)
        field = app.view.query_one("#message", MessageBox)
        await pilot.press(*"first", "shift+enter", *"second\\", "enter")
        await pilot.press(*"third")
        assert field.value == "first\nsecond\nthird" and not zero.sent
        field.insert(" word" * 40)
        await pilot.pause(0.1)
        # It wraps rather than scrolling sideways, and grows to fit
        assert field.size.height > 3
        await pilot.press("enter")
        await until(pilot, lambda: zero.sent)
        assert zero.sent[0][0].startswith("first\nsecond\nthird word")
        assert field.value == ""
        await pilot.press("ctrl+d")

    drive(app, steps)


def test_the_input_is_a_round_box_focused_or_not():
    # Textual's own "tall" edge is a reversed block: a terminal that draws the
    # block short shows a second, faint line beside it
    from apps.tui.app import ZeroApp
    from apps.tui.widgets import MessageBox

    zero = FakeZeroServer([row("a", "here")], {"a": []})
    app = ZeroApp(zero, "/w", session="a")

    def edges(widget):
        styles = widget.styles
        return {edge[0] for edge in (styles.border_top, styles.border_right,
                                     styles.border_bottom, styles.border_left)}

    async def steps(pilot):
        await until(pilot, lambda: app.lists.sessions)
        field = app.view.query_one("#message", MessageBox)
        assert field.has_focus and edges(field) == {"round"}
        app.set_focus(None)
        await pilot.pause(0.1)
        assert not field.has_focus and edges(field) == {"round"}
        await pilot.press("ctrl+d")

    drive(app, steps)


def test_no_command_brings_the_client_down():
    from apps.tui.app import ZeroApp

    zero = FakeZeroServer([row("a", "here")], {"a": []})
    app = ZeroApp(zero, "/w", session="a")

    async def steps(pilot):
        await until(pilot, lambda: app.lists.sessions)
        for typed in ("/continue", "/jobs"):
            await pilot.press(*typed, "enter")
            await pilot.pause(0.1)
        notes = [shown(w) for w in app.view.query(".note")]
        assert notes == [
            "ZERO: its last turn was answered; send a message instead",
            "ZERO: ValueError: a bug in the server's reply",
        ]
        assert app.is_running
        await pilot.press("ctrl+d")

    drive(app, steps)


@pytest.mark.parametrize("closing", ["connect", "reading"])
def test_closing_the_session_list_drops_a_late_stream_or_event(closing):
    from apps.tui.app import ListWatch

    closed = []

    class StreamInFlight:
        def watch_list(self, *, archived):
            if closing == "connect":
                watch.stop()
            return self

        def __iter__(self):
            assert closing == "reading"
            watch.stop()
            yield {"sessions": [row("late")]}

        def close(self):
            closed.append(True)

    watch = ListWatch(StreamInFlight(), lambda rows: pytest.fail("list delivered after stop"))
    watch.run()
    assert closed and not watch.sessions and watch.stream is None


def test_the_archived_list_offers_to_unarchive():
    from apps.tui.app import ZeroApp
    from apps.tui.session_list_view import SessionListView

    zero = FakeZeroServer([row("a", "here"), row("b", "old case", archived=True)],
                          {"a": []})
    app = ZeroApp(zero, "/w", session="a")

    async def steps(pilot):
        await until(pilot, lambda: app.lists.sessions)
        await pilot.press("ctrl+o")
        await until(pilot, lambda: isinstance(app.screen, SessionListView))
        keys = app.screen.query_one("#sessions-keys")
        assert "Ctrl+A archive ·" in shown(keys)
        assert "old case" not in shown(app.screen.query_one("#rows"))
        await pilot.press("ctrl+o")
        assert "Ctrl+A unarchive" in shown(keys)
        assert "here" not in shown(app.screen.query_one("#rows"))
        assert "old case" in shown(app.screen.query_one("#rows"))
        await pilot.press("ctrl+d")

    drive(app, steps)


def test_shift_tab_mode_and_cd_change_the_session_from_the_screen(tmp_path):
    from apps.tui.app import ZeroApp
    from apps.tui.dialogs import ChoiceView

    zero = FakeZeroServer([row("a", "here")], {"a": [
        {"seq": 1, "type": "session", "time": "2026-10-30T10:00:00+00:00"},
        {"seq": 2, "type": "note", "kind": "switch", "text": "[for the model]",
         "from": {"mode": "workspace"}, "to": {"mode": "readOnly"}},
    ]})
    app = ZeroApp(zero, str(tmp_path), session="a",
                  defaults={"modes": MODES, "mode": "workspace", "network": "on",
                            "model": "deepseek/swift"})

    async def steps(pilot):
        await until(pilot, lambda: app.lists.sessions)
        # Model-facing switch notes do not become conversation messages.
        assert list(app.view.query(".note")) == []
        await pilot.press("shift+tab")
        assert zero.sets == [("a", {"mode": "readOnly"})]
        await pilot.press(*"/mode", "enter")
        await until(pilot, lambda: isinstance(app.screen, ChoiceView))
        await pilot.press("up", "enter")
        await until(pilot, lambda: app.screen is app.view)
        assert zero.sets[-1] == ("a", {"mode": "readOnly"})
        await pilot.press(*"/cd sub", "enter")
        await pilot.pause(0.1)
        assert zero.sets[-1] == ("a", {"workspace": "/w/sub"})
        # A session not made yet takes them for its making
        app.new_session(str(tmp_path))
        await pilot.press("shift+tab")
        assert app.client.mode == "readOnly" and app.client.session is None
        await pilot.press(*"/model orchid:9b", "enter")
        await pilot.pause(0.1)
        assert app.client.model == "orchid:9b"
        status = shown(app.view.query_one("#status"))
        assert status.startswith("readOnly · orchid:9b")
        assert " · on · " not in status
        await pilot.press("ctrl+d")

    drive(app, steps)


def test_model_opens_the_sessions_model_and_its_thinking(tmp_path):
    """/model holds the effort too (/effort is gone); /model NAME stays the
    quick switch of the model alone."""
    from apps.tui.app import ZeroApp
    from apps.tui.dialogs import ChoiceView
    from apps.tui.settings_view import SettingsView

    zero = FakeZeroServer([row("a", "here")], {"a": [
        {"seq": 1, "type": "session", "time": "2026-10-30T10:00:00+00:00"},
    ]})
    app = ZeroApp(zero, str(tmp_path), session="a")

    async def steps(pilot):
        await until(pilot, lambda: app.lists.sessions)
        await pilot.press(*"/model", "enter")
        await until(pilot, lambda: isinstance(app.screen, SettingsView))
        view = app.screen
        rows = shown(view.query_one("#rows"))
        labels = [line.split("  ")[0] for line in rows.splitlines() if line]
        assert labels == [
            "Current session", "Model", "Thinking effort", "Context window",
        ]
        assert "high" in rows
        await pilot.press("down", "enter")
        await until(pilot, lambda: isinstance(app.screen, ChoiceView))
        # The list starts on the session's own (high); one up is low
        await pilot.press("up", "enter")
        await until(pilot, lambda: app.screen is view)
        assert zero.sets[-1] == ("a", {"thinking_effort": "low"})
        assert "low" in shown(view.query_one("#rows"))
        await pilot.press("escape")
        await until(pilot, lambda: app.screen is app.view)
        await pilot.press(*"/model orchid:9b", "enter")
        await pilot.pause(0.1)
        assert zero.sets[-1] == ("a", {"model": "orchid:9b"})
        await pilot.press("ctrl+d")

    drive(app, steps)


def test_a_new_sessions_thinking_goes_with_its_first_message(tmp_path):
    """Set before the session is made, the effort is sent with the message
    that makes it, as the mode and the model are."""
    from apps.tui.app import ZeroApp
    from apps.tui.dialogs import ChoiceView
    from apps.tui.settings_view import SettingsView

    zero = FakeZeroServer([], {})
    app = ZeroApp(zero, str(tmp_path), defaults={"modes": MODES, "mode": "workspace",
                                                 "model": "deepseek/swift"})

    async def steps(pilot):
        await pilot.press(*"/model", "enter")
        await until(pilot, lambda: isinstance(app.screen, SettingsView))
        await pilot.press("down", "enter")
        await until(pilot, lambda: isinstance(app.screen, ChoiceView))
        # A new session starts on Default. Choose its first native level.
        await pilot.press("down", "enter")
        await until(pilot, lambda: not isinstance(app.screen, ChoiceView))
        assert app.client.thinking_effort == "low" and not zero.sets
        await pilot.press("escape")
        await until(pilot, lambda: app.screen is app.view)
        await pilot.press(*"hi", "enter")
        await until(pilot, lambda: zero.sent)
        assert zero.sent[0][1]["thinking_effort"] == "low"
        await pilot.press("ctrl+d")

    drive(app, steps)


@pytest.mark.parametrize("explicit", [False, True], ids=["inherited", "explicit"])
def test_tui_model_override_checks_the_first_messages_effort(tmp_path, explicit):
    from apps.tui.app import ZeroApp
    from apps.tui.dialogs import ChoiceView
    from apps.tui.main import parser
    from apps.tui.settings_view import SettingsView

    class Models(FakeZeroServer):
        def settings(self):
            listed, error = super().settings()
            return ([{**row, "value": "high"} if row["name"] == "thinking_effort"
                     else row for row in listed], error)

    model = "fixture/plain"
    args = parser().parse_args(["new", "--model", model])
    zero = Models([], {})
    zero.effort_support = {(model, True): {"high": explicit, "low": True}}
    app = ZeroApp(zero, str(tmp_path), model=args.model,
                  defaults={"modes": MODES, "model": "fixture/thinking"})
    notes = []
    note = app.note

    def collect(text):
        notes.append(text)
        note(text)

    app.note = collect

    async def steps(pilot):
        if explicit:
            await pilot.press(*"/model", "enter")
            await until(pilot, lambda: isinstance(app.screen, SettingsView))
            await pilot.press("down", "enter")
            await until(pilot, lambda: isinstance(app.screen, ChoiceView))
            await pilot.press("enter")
            await until(pilot, lambda: app.client.thinking_effort == "high")
            await pilot.press("escape")
            zero.effort_support = {(model, True): {"high": False, "low": True}}
        await pilot.press(*"hello", "enter")
        if explicit:
            await until(pilot, lambda: any("high is unavailable" in text for text in notes))
            assert zero.sent == []
            assert app.view.query_one("#message").value == "hello"
        else:
            await until(pilot, lambda: bool(zero.sent))
            assert zero.sent[0][1]["model"] == model
            assert zero.sent[0][1]["thinking_effort"] == "default"
            await until(pilot, lambda: any("reset from high to Default" in text for text in notes))

    drive(app, steps)


@pytest.mark.parametrize("toggle, effort", [(False, "default"), (True, "default"), (False, "high")])
def test_tui_effort_control_visibility_and_recovery(tmp_path, toggle, effort):
    from apps.tui.app import ZeroApp
    from apps.tui.dialogs import ChoiceView
    from apps.tui.settings_view import SettingsView
    from textual.widgets import OptionList

    class Models(FakeZeroServer):
        def features(self, model, **request):
            return {"thinking_effort": {"status": "verified_none", "values": [],
                                        "thinking_toggle": toggle, "exhaustive": True}}

    model = "fixture/plain"
    zero = Models([row("s", model=model)], {"s": []})
    zero.now["s"] = {"thinking_effort": effort}
    app = ZeroApp(zero, str(tmp_path), session="s")

    async def steps(pilot):
        await until(pilot, lambda: app.client.session == "s")
        await pilot.press(*"/model", "enter")
        await until(pilot, lambda: isinstance(app.screen, SettingsView)
                    and app.screen.features.get(model))
        view = app.screen
        await pilot.pause()
        displayed = str(view.query_one("#rows").render())
        if not toggle and effort == "default":
            assert "Thinking effort" not in displayed
            assert all(setting.name != "thinking_effort" for setting in view.rows)
        else:
            assert "Thinking effort" in displayed
            await pilot.press("down", "enter")
            await until(pilot, lambda: isinstance(app.screen, ChoiceView))
            assert app.screen.values == ["default", "off" if toggle else "high"]
            choices = app.screen.query_one(OptionList)
            assert str(choices.get_option_at_index(0).prompt).endswith("Default")
            assert not choices.get_option_at_index(0).disabled
            if toggle:
                assert str(choices.get_option_at_index(1).prompt).endswith("Off")
            else:
                assert choices.get_option_at_index(1).disabled

    drive(app, steps)


def test_views_redraw_when_what_they_show_changes(tmp_path):
    """A setting or a state changed, and the view showed it only
    after going to another view and back. The session list redraws on each
    new list from the server; a saved setting redraws the status line."""
    from apps.tui.app import ZeroApp
    from apps.tui.session_list_view import SessionListView

    zero = FakeZeroServer([row("a", "here")], {"a": []})
    app = ZeroApp(zero, str(tmp_path), defaults={"modes": MODES, "mode": "workspace"})

    async def steps(pilot):
        await until(pilot, lambda: app.lists.sessions)
        app.set_setting("mode", "readOnly")
        await until(
            pilot, lambda: shown(app.view.query_one("#status")).startswith("readOnly"),
        )
        await pilot.press("tab")
        await until(pilot, lambda: isinstance(app.screen, SessionListView))
        assert "here" in shown(app.screen.query_one("#rows"))
        app.lists.sessions = [row("a", "renamed elsewhere")]
        app.listed()
        await until(
            pilot, lambda: "renamed elsewhere" in shown(app.screen.query_one("#rows")),
        )
        await pilot.press("escape")
        await pilot.press("ctrl+d")

    drive(app, steps)


def test_a_draw_while_the_app_closes_draws_nothing(tmp_path):
    """Textual's shutdown stops the app running, then takes the views' parts
    down; the draw timer firing between the two found no title and raised
    (a settings test, under load and alone)."""
    from apps.tui.app import ZeroApp

    zero = FakeZeroServer([row("a", "here")], {"a": []})
    app = ZeroApp(zero, str(tmp_path), session="a")

    async def steps(pilot):
        await until(pilot, lambda: app.lists.sessions)
        # As App._shutdown begins: not running, its parts going
        app._running = False
        await app.view.query_one("#title").remove()
        app.draw()

    drive(app, steps)


def test_brackets_in_the_log_are_shown_as_text_not_read_as_markup():
    # A job notice quoting curl's -w '%{...}' once crashed the CLI
    from apps.tui.app import ZeroApp

    command = "curl -w 'size=%{size_download} [b]x[/i]' https://e.org/f"
    call = {"id": "c1", "function": {"name": "run_command",
                                     "arguments": json.dumps({"command": command})}}
    notice = f"[Background job job-1 ended: exit code 0. Command: `{command}`.]"
    zero = FakeZeroServer([row("a", "[red]title")], {"a": [
        {"seq": 1, "type": "session", "time": "2026-10-30T10:00:00+00:00"},
        {"seq": 2, "type": "user", "text": "[bold]go", "source": "terminal-1",
         "time": "2026-10-30T10:00:00+00:00"},
        {"seq": 3, "type": "assistant", "message": {"content": "",
                                                    "tool_calls": [call]}},
        bash_record(4, "c1", "[/]%{x}", 0.1),
        {"seq": 5, "type": "user", "source": "job", "text": notice,
         "time": "2026-10-30T10:00:01+00:00"},
    ]})
    app = ZeroApp(zero, "/w", session="a")

    async def steps(pilot):
        await until(pilot, lambda: app.lists.sessions)
        await pilot.pause(0.2)
        notes = " ".join(shown(w) for w in app.view.query(".note"))
        assert "%{size_download} [b]x[/i]" in notes
        assert "[red]title" in shown(app.view.query_one("#title"))
        app.notify("[/oops]")
        await pilot.pause(0.1)
        assert app.is_running
        await pilot.press("ctrl+d")

    drive(app, steps)


def test_a_click_on_a_paragraph_an_update_just_detached_is_dropped():
    """Textual #6643 (open): while a Markdown widget updates, as a reply
    streams in, the compositor can still hand a click a paragraph the update
    has detached, and Textual's text selection crashes on its missing parent.
    The issue's reproduction, through App.on_event as a real click goes."""
    from textual import events
    from textual.app import App
    from textual.widgets import Markdown

    from apps.tui.app import SafeClicks

    class Repro(SafeClicks, App):
        def compose(self):
            yield Markdown("# Before\n\nClick target paragraph.", id="document")

    async def run():
        app = Repro()
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause(0.1)
            document = app.query_one("#document", Markdown)
            old = document.query("MarkdownParagraph").first()
            x, y = old.region.x + 1, old.region.y
            text = "\n\n".join(f"replacement paragraph {i}" for i in range(201))
            update = document.update(text)
            try:
                for _ in range(3000):
                    await asyncio.sleep(0)
                    hit, _offset = app.screen.get_widget_and_offset_at(x, y)
                    if old.parent is None and hit is old:
                        click = events.MouseDown(
                            None, x, y, 0, 0, 1, False, False, False
                        )
                        await app.on_event(click)
                        return True
                return False
            finally:
                await update

    # The race shows within some thousand loop turns, not every time: a few
    # tries, and one that met it without a crash passes
    assert any(asyncio.run(run()) for _ in range(5))


def transcript_app():
    from textual.app import App

    from apps.tui.widgets import Plain, Transcript

    class Holder(App):
        def compose(self):
            yield Transcript(id="transcript")

        def fill(self, lines=120):
            transcript = self.query_one(Transcript)
            transcript.mount(*[Plain(f"line {n}") for n in range(lines)])
            return transcript

    return Holder


def test_a_reply_streaming_in_keeps_the_place_the_user_scrolled_to():
    """The output dragged the view to the bottom. A Markdown
    update re-mounts its paragraphs, so the reply shrank for a moment, the
    view was clamped to the end, and Textual's anchor took hold again."""

    async def run():
        app = transcript_app()()
        async with app.run_test(size=(80, 20)) as pilot:
            transcript = app.fill()
            await pilot.pause(0.1)
            transcript.stick()
            await pilot.pause(0.1)
            transcript.scroll_page_up(animate=False)
            await pilot.pause(0.1)
            place = transcript.scroll_y
            assert place < transcript.max_scroll_y
            text = ""
            for n in range(40):
                text += f"Paragraph {n} of the reply.\n\n"
                transcript.draft({"text": text})
                await pilot.pause(0.02)
            transcript.undraft()
            transcript.line("a note")
            await pilot.pause(0.2)
            return place, transcript.scroll_y, transcript.unread

    place, after, unread = asyncio.run(run())
    assert after == place
    assert unread == 1


def test_at_the_end_the_view_follows_the_reply():
    async def run():
        app = transcript_app()()
        async with app.run_test(size=(80, 20)) as pilot:
            transcript = app.fill()
            await pilot.pause(0.1)
            transcript.stick()
            transcript.draft({"step": 1, "text": ""})
            offset = 0
            for n in range(20):
                delta = f"Paragraph {n}.\n\n"
                transcript.draft_delta({"step": 1, "offset": offset, "delta": delta})
                offset += len(delta)
                await pilot.pause(0.02)
            await pilot.pause(0.2)
            return transcript.max_scroll_y - transcript.scroll_y

    assert asyncio.run(run()) <= 1


def test_scrolling_back_down_to_the_end_follows_again():
    async def run():
        app = transcript_app()()
        async with app.run_test(size=(80, 20)) as pilot:
            transcript = app.fill()
            await pilot.pause(0.1)
            transcript.stick()
            await pilot.pause(0.1)
            transcript.scroll_page_up(animate=False)
            await pilot.pause(0.1)
            transcript.scroll_page_down(animate=False)
            await pilot.pause(0.1)
            transcript.draft({"text": "more\n\n" * 30})
            await pilot.pause(0.2)
            return transcript.max_scroll_y - transcript.scroll_y

    assert asyncio.run(run()) <= 1


def wheel(widget, down=True):
    """A turn of the mouse wheel over `widget`, as the terminal sends it."""
    from textual import events

    kind = events.MouseScrollDown if down else events.MouseScrollUp
    widget.post_message(kind(widget, 1, 1, 0, 1 if down else -1, 0,
                             False, False, False))


def test_the_wheel_scrolls_down_to_the_end_while_output_keeps_coming():
    """Scrolled up while commands
    ran, the wheel wouldn't take the view back down. Textual's wheel scroll
    doesn't count as the user's (release_anchor=False), so the held place
    stayed and each block snapped the view back to it."""

    async def run():
        app = transcript_app()()
        async with app.run_test(size=(80, 20)) as pilot:
            transcript = app.fill()
            await pilot.pause(0.1)
            transcript.stick()
            await pilot.pause(0.1)
            for _ in range(8):
                wheel(transcript, down=False)
                await pilot.pause(0.01)
            await pilot.pause(0.1)
            assert not transcript.following
            for n in range(20):
                wheel(transcript)
                # A command's block before the next frame
                transcript.line(f"$ step {n}", classes="tool")
                await pilot.pause(0.02)
            following = transcript.following
            for n in range(5):
                transcript.line(f"$ after {n}", classes="tool")
                await pilot.pause(0.02)
            await pilot.pause(0.2)
            return following, transcript.max_scroll_y - transcript.scroll_y

    following, left = asyncio.run(run())
    assert following and left <= 1


def test_ctrl_end_goes_to_the_end_and_follows_it():
    from textual.app import App
    from textual.binding import Binding

    from apps.tui.widgets import Plain, Transcript

    class Holder(App):
        BINDINGS = [Binding("ctrl+end", "to_end")]

        def compose(self):
            yield Transcript(id="transcript")

        def action_to_end(self):
            self.query_one(Transcript).to_end()

    async def run():
        app = Holder()
        async with app.run_test(size=(80, 20)) as pilot:
            transcript = app.query_one(Transcript)
            transcript.mount(*[Plain(f"line {n}") for n in range(120)])
            await pilot.pause(0.1)
            transcript.scroll_home(animate=False)
            await pilot.pause(0.1)
            assert not transcript.following
            await pilot.press("ctrl+end")
            transcript.line("one more")
            await pilot.pause(0.2)
            return transcript.following, transcript.max_scroll_y - transcript.scroll_y

    following, left = asyncio.run(run())
    assert following and left <= 1


class FakeView:
    """A view that ends as told: with an exception, or with a message."""

    def __init__(self, sid, notice, ending, mouse="off"):
        self.logged_settings = (sid, notice)
        self.config = {"mouse": mouse}
        self.client = type("C", (), {"session": "s-1"})()
        self._exception = ending if isinstance(ending, Exception) else None
        self.message = None if isinstance(ending, Exception) else ending
        self.ran = None

    def run(self, mouse=True):
        self.ran = mouse
        return self.message


def test_a_crashed_view_opens_the_same_session_again_and_says_why(tmp_path):
    from apps.tui.app import reopening

    endings = [AttributeError("'NoneType' object has no attribute 'region'"), "bye"]
    views = []

    def make(sid, notice):
        views.append(FakeView(sid, notice, endings.pop(0)))
        return views[-1]

    log = tmp_path / "zero" / "crashes.log"
    assert reopening(make, log) == 0
    assert views[0].logged_settings == (None, None)
    sid, notice = views[1].logged_settings
    assert sid == "s-1"
    assert notice.startswith("ZERO: the view crashed (AttributeError: 'NoneType'")
    assert "the session went on in the server" in notice and str(log) in notice
    assert "AttributeError" in log.read_text()
    # Off in config.toml: the mouse stays off
    assert views[0].ran is False


def test_crashes_in_a_row_stop_it(tmp_path, capsys):
    from apps.tui.app import reopening

    clock = iter(range(0, 100, 5))

    def make(sid, notice):
        return FakeView(sid, notice, RuntimeError("boom"))

    assert reopening(make, tmp_path / "crashes.log", now=lambda: next(clock)) == 1
    assert "crashed 3 times within a minute" in capsys.readouterr().out


def test_the_mouse_setting_turns_it_on(tmp_path):
    from apps.tui.app import reopening

    views = []

    def make(sid, notice):
        views.append(FakeView(sid, notice, None, mouse="on"))
        return views[-1]

    reopening(make, tmp_path / "crashes.log")
    assert views[0].ran is True


def test_ctrl_t_opens_and_closes_every_commands_output():
    from apps.tui.widgets import Fold

    async def run():
        app = transcript_app()()
        async with app.run_test(size=(80, 20)) as pilot:
            transcript = app.query_one("#transcript")
            folds = [Fold(f"echo {n}") for n in range(3)]
            transcript.mount(*folds)
            for fold in folds:
                fold.finish(bash_record(0, "c", "one\ntwo", 0.1))
            await pilot.pause(0.05)
            transcript.toggle_folds()
            opened = [f.open for f in folds]
            transcript.toggle_folds()
            return opened, [f.open for f in folds]

    opened, closed = asyncio.run(run())
    assert opened == [True] * 3 and closed == [False] * 3


# ------------------------------------------- copying, as the CLIs do


def test_a_copy_goes_to_the_desktops_own_clipboard_tool():
    from operating_system import clipboard

    ran = []

    def run(argv, **options):
        ran.append((argv, options["input"]))
        return subprocess.CompletedProcess(argv, 0)

    def which(*found):
        return lambda name: f"/usr/bin/{name}" if name in found else None

    wayland = {"WAYLAND_DISPLAY": "wayland-0", "DISPLAY": ":0"}
    said = clipboard.copy("hi", osc52=None, env=wayland,
                          which=which("wl-copy", "xclip"), run=run)
    assert said == "wl-copy" and ran == [(["wl-copy"], b"hi")]
    ran.clear()
    said = clipboard.copy("hi", osc52=None, env={"DISPLAY": ":0"},
                          which=which("wl-copy", "xclip"), run=run)
    assert said == "xclip" and ran[0][0] == ["xclip", "-selection", "clipboard"]


def test_with_no_clipboard_tool_the_terminal_is_asked_osc_52():
    from operating_system import clipboard

    asked = []

    def failing(argv, **options):
        return subprocess.CompletedProcess(argv, 1)

    said = clipboard.copy("hi", osc52=asked.append, env={},
                          which=lambda name: None, run=failing)
    assert said == clipboard.TERMINAL and asked == ["hi"]
    # A tool that fails hands over to the terminal too
    asked.clear()
    said = clipboard.copy("hi", osc52=asked.append,
                          env={"WAYLAND_DISPLAY": "wayland-0"},
                          which=lambda name: f"/usr/bin/{name}", run=failing)
    assert said == clipboard.TERMINAL and asked == ["hi"]


def test_the_last_reply_is_the_latest_turns_answer():
    client = SessionInput(None, "s")
    assert client.last_reply is None
    client.event(wire_event({"record": {"type": "turn_end", "answer": "First."}}))
    client.event(wire_event({"record": {"type": "turn_end", "answer": ""}}))
    assert client.last_reply == "First."
    client.event(wire_event({"record": {"type": "turn_end", "answer": "**Second.**"}}))
    assert client.last_reply == "**Second.**"


def copying(monkeypatch):
    """What the view copies, in place of the desktop's clipboard."""
    from operating_system import clipboard

    copied = []

    def copy(text, osc52, **_):
        copied.append(text)
        return "wl-copy"

    monkeypatch.setattr(clipboard, "copy", copy)
    return copied


def test_slash_copy_copies_zeros_last_reply(monkeypatch):
    from apps.tui.app import ZeroApp

    copied = copying(monkeypatch)
    records = {"a": [{"seq": 1, "type": "user", "text": "hi"},
                     {"seq": 2, "type": "turn_end", "outcome": "answered",
                      "answer": "Hello, **Alice**."}]}
    app = ZeroApp(FakeZeroServer([row("a", "here")], records), "/w", session="a")

    async def steps(pilot):
        await until(pilot, lambda: app.client.last_reply)
        await pilot.press(*"/copy", "enter")
        await until(pilot, lambda: copied)
        assert copied == ["Hello, **Alice**."]
        await pilot.press("ctrl+d")

    drive(app, steps)


def test_slash_compact_sends_the_words_after_it():
    from apps.tui.app import ZeroApp

    server = FakeZeroServer([row("a", "here")], {"a": []})
    app = ZeroApp(server, "/w", session="a")

    async def steps(pilot):
        await until(pilot, lambda: app.lists.sessions)
        await pilot.press(*"/compact keep the ports", "enter")
        await until(pilot, lambda: getattr(server, "compacted", None))
        assert server.compacted == ("a", "keep the ports")
        server.compacted = None
        await pilot.press(*"/compact", "enter")
        await until(pilot, lambda: getattr(server, "compacted", None))
        assert server.compacted == ("a", None)
        await pilot.press("ctrl+d")

    drive(app, steps)


def test_ctrl_c_copies_what_is_selected_in_the_input_and_keeps_it(monkeypatch):
    from apps.tui.app import ZeroApp

    copied = copying(monkeypatch)
    app = ZeroApp(FakeZeroServer([row("a", "here")], {"a": []}), "/w", session="a")

    async def steps(pilot):
        await until(pilot, lambda: app.lists.sessions)
        field = app.view.query_one("#message")
        await pilot.press(*"keep this")
        field.select_all()
        await pilot.press("ctrl+c")
        assert copied == ["keep this"]
        assert field.value == "keep this"
        # Nothing selected: Ctrl+C clears the input, as before
        field.move_cursor(field.document.end)
        await pilot.press("ctrl+c")
        assert field.value == ""
        await pilot.press("ctrl+d")

    drive(app, steps)


def test_a_selection_made_with_the_mouse_waits_for_ctrl_c(monkeypatch):
    # No copy on release; Ctrl+C copies (Claude Code's "Copy on
    # select" off)
    from textual import events

    from apps.tui.app import ZeroApp

    copied = copying(monkeypatch)
    app = ZeroApp(FakeZeroServer([row("a", "here")], {"a": []}), "/w", session="a")

    async def steps(pilot):
        await until(pilot, lambda: app.lists.sessions)
        monkeypatch.setattr(app.screen, "get_selected_text", lambda: "a reply")
        monkeypatch.setattr(app.screen, "clear_selection", lambda: None)
        app.screen.post_message(events.TextSelected())
        await pilot.pause(0.1)
        assert copied == []
        await pilot.press("ctrl+c")
        assert copied == ["a reply"]
        await pilot.press("ctrl+d")

    drive(app, steps)


def test_the_mouse_is_on_by_default():
    # As Claude Code's and Codex's full screens, the mouse selects in
    # ZERO and Ctrl+C copies; Shift+drag is the terminal's own selection
    assert config.DEFAULTS["mouse"] == "on"


def test_a_paste_comes_from_the_desktops_clipboard_tool():
    from operating_system import clipboard

    def run(argv, **options):
        return subprocess.CompletedProcess(argv, 0, stdout="from elsewhere".encode())

    wayland = {"WAYLAND_DISPLAY": "wayland-0"}
    def found(name):
        return f"/usr/bin/{name}"

    assert clipboard.paste(env=wayland, which=found, run=run) == "from elsewhere"

    def empty(argv, **options):
        # wl-paste with nothing copied: "Nothing is copied", exit code 1
        return subprocess.CompletedProcess(argv, 1, stdout=b"")

    assert clipboard.paste(env=wayland, which=found, run=empty) is None
    assert clipboard.paste(env={}, which=found, run=run) is None


def test_ctrl_v_pastes_the_clipboard_and_ctrl_a_selects_the_input(monkeypatch):
    from operating_system import clipboard
    from apps.tui.app import ZeroApp

    copying(monkeypatch)
    monkeypatch.setattr(clipboard, "paste", lambda **_: "pasted text")
    app = ZeroApp(FakeZeroServer([row("a", "here")], {"a": []}), "/w", session="a")

    async def steps(pilot):
        await until(pilot, lambda: app.lists.sessions)
        field = app.view.query_one("#message")
        await pilot.press(*"say ")
        await pilot.press("ctrl+v")
        assert field.value == "say pasted text"
        # Ctrl+A selects all in the input, as in the desktop app
        await pilot.press("ctrl+a")
        assert field.selected_text == "say pasted text"
        # Home still goes to the line's start
        await pilot.press("home")
        assert field.cursor_location == (0, 0)
        await pilot.press("ctrl+d")

    drive(app, steps)


def test_with_no_clipboard_tool_ctrl_v_pastes_what_zero_copied(monkeypatch):
    from operating_system import clipboard
    from apps.tui.app import ZeroApp

    monkeypatch.setattr(clipboard, "paste", lambda **_: None)
    app = ZeroApp(FakeZeroServer([row("a", "here")], {"a": []}), "/w", session="a")

    async def steps(pilot):
        await until(pilot, lambda: app.lists.sessions)
        app.copy_to_clipboard("copied in zero")
        await pilot.press("ctrl+v")
        assert app.view.query_one("#message").value == "copied in zero"
        await pilot.press("ctrl+d")

    drive(app, steps)


def test_the_ask_box_shows_the_command_why_and_one_question():
    # The reasons, then one question for every ask (Claude
    # Code's "Do you want to proceed?")
    from apps.tui.app import ZeroApp

    log = [dict(r) for r in ASK_LOG]
    log[3] = {**log[3], "why": "rule: it asks to run outside the sandbox: "
              "the sandbox has no network",
              "about": "It runs outside the sandbox, with your permissions "
                       "and the network.", "reason": "the sandbox has no network"}
    zero = FakeZeroServer([row("b", "push", state="waiting", ask=ask(1))], {"b": log})
    app = ZeroApp(zero, "/w", session="b")

    async def steps(pilot):
        app.last_key = 0
        await until(pilot, app.box_showing)
        await pilot.pause(0.2)
        assert shown(app.view.query_one("#askbox .head")) == (
            "$ curl -o /tmp/x URL\nthe sandbox has no network\nIt runs outside "
            "the sandbox, with your permissions and the network.\n"
            "? Do you want to proceed?\n› 1. Yes\n  2. No\n"
            "  ↑/↓ and Enter, a number, or type an answer"
        )
        await pilot.press("ctrl+d")

    drive(app, steps)


def test_a_rules_ask_shows_no_reason_line_of_the_rules_own():
    # The dim line shows why the agent needs the permission. A rule's
    # reason is already in what the ask is about
    from apps.tui.app import ZeroApp

    log = [dict(r) for r in ASK_LOG]
    log[3] = {**log[3], "command": "rm -rf build", "why": "rule: a forced delete",
              "about": "A rule asks first: a forced delete.", "reason": ""}
    zero = FakeZeroServer([row("b", "rm", state="waiting", ask=ask(1))], {"b": log})
    app = ZeroApp(zero, "/w", session="b")

    async def steps(pilot):
        app.last_key = 0
        await until(pilot, app.box_showing)
        await pilot.pause(0.2)
        assert shown(app.view.query_one("#askbox .head")) == (
            "$ rm -rf build\nA rule asks first: a forced delete.\n"
            "? Do you want to proceed?\n› 1. Yes\n  2. No\n"
            "  ↑/↓ and Enter, a number, or type an answer"
        )
        await pilot.press("ctrl+d")

    drive(app, steps)


def test_a_refused_command_pops_up_as_well_as_its_note(monkeypatch):
    """A command typed while a turn ran showed nothing: the server refused it, and the
    refusal was one dim line among the output."""
    from apps.tui.app import ZeroApp

    class Busy(FakeZeroServer):
        def set(self, sid, **values):
            raise ProtocolError("a turn is running or waiting for an answer in "
                                "this session; switch once it has ended")

    app = ZeroApp(Busy([row("a", "here")], {"a": []}), "/w", session="a")
    toasts = []
    monkeypatch.setattr(app, "notify", lambda message, **kw: toasts.append(
        (message, kw.get("severity"))))

    async def steps(pilot):
        await until(pilot, lambda: app.lists.sessions)
        await pilot.press(*"/mode readOnly", "enter")
        await until(pilot, lambda: toasts)
        message, severity = toasts[0]
        assert "switch once it has ended" in message and severity == "warning"
        await pilot.press("ctrl+d")

    drive(app, steps)


def test_the_box_picks_a_choice_by_arrow_or_number(tmp_path):
    # The choices sit under the question; with nothing typed, ↑/↓ and
    # Enter or a number send one, marked so no consent check reads it
    from apps.tui.app import ZeroApp

    log = [dict(r) for r in ASK_LOG]
    log[3] = {**log[3], "choices": ["yes", "session", "saved", "no"],
              "notes": {**log[3]["notes"], "offer_text": "`curl` commands"}}
    zero = FakeZeroServer([row("b", "dl", state="waiting", ask=ask(1))], {"b": log})
    app = ZeroApp(zero, "/w", session="b")

    async def steps(pilot):
        app.last_key = 0
        await until(pilot, app.box_showing)
        await pilot.pause(0.2)
        head = shown(app.view.query_one("#askbox .head"))
        assert ("› 1. Yes\n  2. Yes, and don't ask again this session for "
                "`curl` commands\n") in head
        await pilot.press("down", "down")
        assert "› 3. Yes, and don't ask again for `curl` commands" in shown(
            app.view.query_one("#askbox .head"))
        await pilot.press("enter")
        await until(pilot, lambda: zero.sent)
        text, options = zero.sent[0]
        assert options["choice"] == "saved" and options["reply_to"] == "ask-b"
        assert text.startswith("Yes, and don't ask again for")
        await pilot.press("ctrl+d")

    drive(app, steps)


def test_a_number_picks_no(tmp_path):
    from apps.tui.app import ZeroApp

    log = [dict(r) for r in ASK_LOG]
    zero = FakeZeroServer([row("b", "dl", state="waiting", ask=ask(1))], {"b": log})
    app = ZeroApp(zero, "/w", session="b")

    async def steps(pilot):
        app.last_key = 0
        await until(pilot, app.box_showing)
        await pilot.pause(0.2)
        await pilot.press("2")
        await until(pilot, lambda: zero.sent)
        assert zero.sent[0] == ("No", {**zero.sent[0][1], "choice": "no"})
        await pilot.press("ctrl+d")

    drive(app, steps)


def test_historical_unknown_tools_show_their_name_and_arguments():
    from apps.tui.widgets import header_of
    from client.render import Renderer

    arguments = json.dumps({"plan": "Delete one ISO.", "calls": ["archived detail"]})
    call_entry = entries.make("tool_call", id="p1",
                              fields={"name": "propose_plan", "arguments": arguments})
    reply_entry = entries.make("assistant_reply", origin="model", entries=(call_entry,))
    summaries = wire.call_summaries(reply_entry)
    text = header_of(call_entry.to_dict(), summaries)
    assert "propose_plan" in text and "Delete one ISO." in text and "archived detail" in text
    call = {"id": "p1", "function": {"name": "propose_plan", "arguments": arguments}}
    lines = Renderer().event(wire_event({"record": {"type": "assistant", "message": {
        "tool_calls": [call]}}}))
    assert lines == [f"> {text}"]


def test_a_server_that_hangs_leaves_the_screen_drawing_and_taking_keys():
    from apps.tui.app import ZeroApp
    from apps.tui.session_list_view import SessionListView

    gate = threading.Event()

    class Hanging(FakeZeroServer):
        def send(self, text, **options):
            gate.wait(10)
            return super().send(text, **options)

    zero = Hanging([row("a", "here")], {"a": []})
    app = ZeroApp(zero, "/w", session="a")

    async def steps(pilot):
        await pilot.press(*"first", "enter")
        # The send hangs on the server: typing, views and keys go on
        await until(pilot, lambda: app.view.query_one("#message").value == "")
        await pilot.press(*"second")
        assert app.view.query_one("#message").value == "second"
        await pilot.press("ctrl+o")
        await until(pilot, lambda: isinstance(app.screen, SessionListView))
        await pilot.press("escape")
        assert not zero.sent
        gate.set()
        await until(pilot, lambda: [t for t, _ in zero.sent] == ["first"])
        await until(pilot, lambda: said(app) == ["first"])
        await pilot.press("ctrl+d")

    try:
        drive(app, steps)
    finally:
        gate.set()


@pytest.mark.parametrize("session", ["a", None], ids=["existing", "new"])
def test_rapid_composer_sends_are_fifo(session):
    from apps.tui.app import ZeroApp

    first_started = threading.Event()
    release = threading.Event()

    class Blocked(FakeZeroServer):
        def send(self, text, **options):
            if text == "A":
                first_started.set()
                assert release.wait(5)
            return super().send(text, **options)

    zero = Blocked([row("a", "here")] if session else [], {})
    app = ZeroApp(zero, "/w", session=session)

    async def steps(pilot):
        field = app.view.query_one("#message")
        field.value = "A"
        await pilot.press("enter")
        assert field.value == ""
        await until(pilot, first_started.is_set)
        field.value = "B"
        await pilot.press("ctrl+j")
        assert field.value == ""
        field.value = "C"
        assert not zero.sent
        release.set()
        await until(pilot, lambda: said(app) == ["A", "B"])
        destination = session or "made"
        assert [(text, options["session"]) for text, options in zero.sent] == [
            ("A", session), ("B", destination),
        ]
        assert zero.sent[1][1]["when_busy"] == "queue"
        assert field.value == "C"
        assert app.client.session == destination

    try:
        drive(app, steps)
    finally:
        release.set()


@pytest.mark.parametrize("watch_open_fails", [False, True], ids=["stopped", "open-failed"])
def test_continue_reconnects_an_ended_watch_and_applies_draft_deltas(watch_open_fails):
    from apps.tui.app import ZeroApp

    watched = []

    class Resumable(FakeZeroServer):
        def watch(self, sid, after=0):
            watched.append((sid, after))
            if len(watched) == 1:
                if watch_open_fails:
                    raise NotRunning("watch could not open")
                stream = Stream([])
                stream.bye = "stopped"
                stream.close()
                return stream
            return Stream([
                {"draft": {"step": 1, "text": "Continu", "reasoning": 0, "calls": []}},
                {"draft_delta": {"step": 1, "offset": 7, "delta": "ed",
                                 "reasoning": 0, "calls": []}},
            ])

        def continue_session(self, sid):
            assert sid == "a"
            return {"id": "continue-1"}

    zero = Resumable([row("a", "here")], {"a": TWO_TURNS[:3]})
    app = ZeroApp(zero, "/w", session="a")

    async def steps(pilot):
        await until(pilot, lambda: app.thread is not None and not app.thread.is_alive())
        await pilot.press(*"/continue", "enter")
        await until(pilot, lambda: app.transcript.draft_text == "Continued")
        assert watched == [("a", 3), ("a", 3)]
        assert app.client.draft["text"] == "Continued"
        assert said(app)[-1] == "/continue"

    drive(app, steps)


def test_question_choices_use_keys_without_permission_words(tmp_path):
    from apps.tui.app import ZeroApp

    log = [dict(record) for record in ASK_LOG]
    log[3] = {**log[3], "kind": "question", "command": "Which colour?",
              "reason": "", "about": None,
              "choices": ["1", "2"],
              "choice_labels": {"1": "Blue", "2": "Green"}}
    zero = FakeZeroServer([row("b", "q", state="waiting", ask=ask(1))],
                         {"b": log})
    app = ZeroApp(zero, "/w", session="b")

    async def steps(pilot):
        app.last_key = 0
        await until(pilot, app.box_showing)
        await pilot.pause(0.2)
        head = shown(app.view.query_one("#askbox .head"))
        assert "Question: Which colour?" in head
        assert "Do you want to proceed" not in head
        await pilot.press("2")
        await until(pilot, lambda: zero.sent)
        text, options = zero.sent[0]
        assert text == "Green"
        assert options["choice"] == "2"
        await pilot.press("ctrl+d")

    drive(app, steps)


def test_credential_input_uses_password_field_and_private_protocol():
    from apps.tui.app import ZeroApp
    from textual.widgets import Input

    log = [dict(record) for record in ASK_LOG]
    log[3] = {**log[3], "kind": "secret", "command": "Enter credential values.",
              "reason": "", "about": "Access your account",
              "why": "This request needs your sign-in information.",
              "storage_notice": "Saved in a machine-local 0600 file until you delete it.",
              "choices": ["password"], "choice_labels": {
                  "password": "Session cookie value\nCopy only the cookie value."}}
    zero = FakeZeroServer([row("b", state="waiting", ask=ask(1))], {"b": log})
    private = []
    catalogs = []

    def call(payload):
        if payload["message"] == "skills/list":
            catalogs.append(payload)
            return {"ok": True, "skills": []}
        private.append(json.loads(json.dumps(payload)))
        return {"ok": True, "saved": True}

    zero.call = call
    zero.credentials_answer = lambda session, ask, **fields: call({
        "message": "credentials/answer", "session": session, "ask": ask, **fields,
    })
    app = ZeroApp(zero, "/w", session="b")

    async def steps(pilot):
        app.last_key = 0
        await until(pilot, lambda: bool(app.screen.query("#answer")))
        field = app.screen.query_one("#answer", Input)
        assert field.password
        instructions = app.screen.query_one("#prompt-instructions")
        assert "Copy only the cookie value" in shown(instructions.children[0])
        assert "Access your account" in shown(instructions.children[0])
        assert "machine-local 0600 file" in shown(instructions.children[0])
        assert "credentials" not in shown(instructions.children[0]).lower()
        field.value = "synthetic-tui-secret-4178"
        await pilot.press("enter")
        await until(pilot, lambda: private)
        assert private[0]["message"] == "credentials/answer"
        assert private[0]["values"] == {
            "password": "synthetic-tui-secret-4178"}
        assert catalogs == [{"message": "skills/list", "session": "b"}]
        assert not zero.sent
        await pilot.press("ctrl+d")

    drive(app, steps)


def test_nested_sessions_keep_saved_order_across_deep_wait_without_recursion():
    chain = [row(str(i), f"Agent {i}", parent=str(i - 1) if i else None, started_by="zero")
             for i in range(1501)]
    chain[-1]["state"] = "waiting"
    newer = row("other", "Recent", created_at=100, updated_at=10**9)
    ordered = session_list.nested_rows([newer, *reversed(chain)])
    assert ordered == [(newer, 0), *((item, i) for i, item in enumerate(chain))]
    chain[0]["pinned"] = True
    chain[-1]["pinned"] = True
    chain[-1]["pin_order"] = "V"
    assert session_list.nested_rows([newer, *chain]) == ordered
    assert session_list.pinned_sessions([newer, *chain]) == [chain[-1], chain[0]]
    chain[0]["sort_order"] = "V"
    assert session_list.nested_rows([newer, *chain]) == [*ordered[1:], (newer, 0)]
    chain[0]["parent"] = "1500"
    assert len({item["id"] for item, _ in session_list.nested_rows(chain)}) == len(chain)


def test_empty_workspace_and_recent_sessions_follow_the_volume_root():
    for path, root in [(r"D:\scratch\demo", "D:\\"), (r"\\host\share\dir", "\\\\host\\share\\")]:
        assert controller.resolve_workspace("", path) == root
        assert session_list.session_to_open(root, "x", [row("x")]) == ("x", False)
    assert session_list.tilde_path(r"C:\Home\Release", r"c:\home") == r"~\Release"
    assert session_list.tilde_path(r"C:\Homes\Release", r"C:\Home") == r"C:\Homes\Release"
