"""The app layer (7.6.1): every message whole and safe to send twice, the
user proven by the socket or a token, replies built from the store in one
place, and an app in any language let in with only the socket and the
schema."""

import json
import os
import stat
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

from core import attribution

from apps.cli import main as zero
from client import launcher
from client.connection import Connection, request
from dev.evalkit.scripted import ScriptedModel
from paths import readonly_database
from protocol import messages, schema, version
from server import peers, replies
from server.idempotency import MessageReplies, request_hash
from server.server import INBOX_KEPT
from server.store import Store
from test_peers import client_in_a_child
from test_server import HERE, server as server

# A value of each kind a changing message requires, to send it whole but
# for its id
SAMPLE = {"agent_id": "no-such-agent", "action": "read", "prompt": "prompt.identity",
          "ask": "no-such-ask", "session": "no-such-session", "source": "cli",
          "text": "hi", "anchor": "other", "position": "before", "pinned": True,
          "seq": 1, "title": "a title", "for_session": "no-such-session",
          "scope": "user", "description": "A description", "instructions": "A test.",
          "job": "no-such-job", "grant": "g",
          "model": "m", "mode": "readOnly", "workspace": "/",
          "server": "openai", "previous": None, "models": ["openai/prism"],
          "thinking_effort": "xhigh", "confinement": "read-only",
          "name": "n", "var": "TOKEN", "value": 1, "key": None, "login_id": "no-such-login",
          "callback_url": "http://127.0.0.1:1457/auth/callback?code=fixture&state=fixture",
          "registration_id": "0" * 64,
          "url": "http://fixture.invalid/v1", "context_window": 32768,
          "path": "/tmp/no-such-file", "attachments": ["att_nosuch"],
          "directory": "/tmp", "revision": "0" * 64, "hunk": 0, "view": "unstaged",
          "document": "document-test", "terminal": "terminal-test",
          "cols": 80, "rows": 24, "epoch": "epoch-test", "offset": 3,
          "dictation_id": "dict-nosuch", "data": "AAAA", "reply_entry_id": "record-3",
          "root": "/tmp", "project_id": "proj_00000000"}


def call(paths, message, **fields):
    """A request in this protocol, as an app writes it."""
    return request(paths.socket, {"message": message,
                                  "protocol": version.PROTOCOL, **fields})


def started(server, paths, title="Hi", answers=("hello", "again")):
    server.models[title] = ScriptedModel([{"content": a} for a in answers])
    sid = call(paths, "session/send", id=f"m-{title}", text=title,
               source="cli")["session"]
    assert server.runtime.wait(timeout=10)
    return sid


# Safe to send twice

@pytest.mark.parametrize("name", messages.CHANGING)
def test_every_changing_message_carries_an_id(server, paths, name):
    spec = messages.MESSAGES[name]
    fields = {f: SAMPLE[f] for f in spec["required"] if f != "id"}
    reply = call(paths, name, **fields)
    assert reply["ok"] is False and "id" in reply["error"]


def test_model_picker_retry_returns_the_old_receipt_without_undoing_a_newer_edit(server, paths):
    change = "model/picker/set"
    selected = ["openai/prism"]
    first = dict(id="pick-1", server="openai", previous=None, models=selected)
    reply = call(paths, change, **first)
    assert reply["ok"] and "replayed" not in reply
    assert call(paths, change, id="pick-2", server="openai", previous=selected, models=[])["ok"]
    assert call(paths, change, **first) == {**reply, "replayed": True}
    rows = call(paths, "model/server/list")["servers"]
    assert next(row for row in rows if row["name"] == "openai")["picker"]["saved"] == []


def test_an_unversioned_request_is_refused(server, paths):
    sid = started(server, paths)
    reply = request(paths.socket, {"message": "session/rename",
                                   "session": sid, "title": "Old"})
    assert reply["ok"] is False
    assert f"protocols {version.OLDEST} to {version.PROTOCOL}" in reply["error"]
    assert server.runtime.store.session(sid)["title"] == "Hi"


def test_a_fork_sent_twice_makes_one_session(server, paths):
    sid = started(server, paths)
    first = call(paths, "session/fork", id="fork-1", session=sid)
    again = call(paths, "session/fork", id="fork-1", session=sid)
    assert first["ok"] is True and "replayed" not in first
    assert again == {**first, "replayed": True}
    assert len(server.runtime.sessions()) == 2


def test_a_send_sent_twice_starts_one_session_and_one_turn(server, paths):
    server.models["Once"] = ScriptedModel([{"content": "one"}])
    fields = {"id": "send-1", "text": "Once", "source": "cli"}
    first = call(paths, "session/send", **fields)
    again = call(paths, "session/send", **fields)
    assert server.runtime.wait(timeout=10)
    assert again["session"] == first["session"]
    assert again["handled_as"] == first["handled_as"]
    assert len(server.runtime.sessions()) == 1
    records, _ = server.runtime.history(first["session"])
    assert sum(attribution.is_turn_input(r.entry) for r in records) == 1


def test_a_reply_sent_twice_is_one_message_in_the_session(server, paths):
    sid = started(server, paths)
    fields = {"id": "follow-1", "text": "More", "session": sid,
              "source": "cli"}
    call(paths, "session/send", **fields)
    call(paths, "session/send", **fields)
    assert server.runtime.wait(timeout=10)
    records, _ = server.runtime.history(sid)
    assert [r.entry.get("text") for r in records
            if attribution.is_turn_input(r.entry)] == ["Hi", "More"]


def test_an_id_used_for_another_request_is_refused(server, paths):
    sid = started(server, paths)
    assert call(paths, "session/rename", id="r-1", session=sid,
                title="A")["ok"] is True
    other = call(paths, "session/rename", id="r-1", session=sid, title="B")
    assert other["ok"] is False and "another request" in other["error"]
    assert server.runtime.store.session(sid)["title"] == "A"


def test_an_inbox_id_used_for_another_text_is_refused(server, paths):
    sid = started(server, paths)
    call(paths, "session/send", id="t-1", text="One", session=sid,
         source="cli")
    other = call(paths, "session/send", id="t-1", text="Two", session=sid,
                 source="cli")
    assert server.runtime.wait(timeout=10)
    assert other["ok"] is False and "t-1" in other["error"]


def test_the_inbox_messages_are_the_ones_the_runtime_keeps():
    assert set(INBOX_KEPT) <= set(messages.CHANGING)


@pytest.fixture
def store(tmp_path):
    kept = Store(tmp_path / "zero.db")
    yield kept
    kept.close()


def test_a_copy_sent_while_the_first_runs_waits_for_its_reply(store):
    kept = MessageReplies(store)
    kept.start()
    entered, release, ran = threading.Event(), threading.Event(), []

    def slow(request):
        ran.append(request)
        entered.set()
        release.wait(10)
        return {"ok": True, "done": len(ran)}

    request_ = {"message": "job/stop", "id": "slow-1", "job": "j"}
    got = {}
    first = threading.Thread(
        target=lambda: got.update(first=kept.run("job/stop", request_, slow)))
    first.start()
    assert entered.wait(10)
    copy = threading.Thread(
        target=lambda: got.update(copy=kept.run("job/stop", request_, slow)))
    copy.start()
    time.sleep(0.2)
    release.set()
    first.join(10)
    copy.join(10)
    assert len(ran) == 1
    assert got["first"] == {"ok": True, "done": 1}
    assert got["copy"] == {"ok": True, "done": 1, "replayed": True}


def test_a_run_a_stop_cut_off_is_said_so_not_run_again(store):
    asked = {"id": "cut-1", "job": "j"}
    store.claim_reply("cut-1", "job/stop",
                      request_hash({**asked, "message": "job/stop"}))
    kept = MessageReplies(store)
    kept.start()
    ran = []
    reply = kept.run("job/stop", asked,
                     lambda r: ran.append(r) or {"ok": True})
    assert not ran
    assert reply["ok"] is False and "cut off" in reply["error"]


def test_replies_are_kept_a_day(store):
    kept = MessageReplies(store)
    kept.start()
    kept.run("job/stop", {"id": "old-1", "job": "j"}, lambda r: {"ok": True})
    kept.sweep(now=time.time() + 23 * 3600)
    assert store.message_reply("old-1") is not None
    kept.sweep(now=time.time() + 25 * 3600)
    assert store.message_reply("old-1") is None


# Whole, and read tolerantly

def test_fields_a_message_lacks_are_reported_not_refused(server, paths):
    reply = call(paths, "server/hello", colour="blue")
    assert reply["ok"] is True and reply["unknown_fields"] == ["colour"]


def test_hello_sends_what_apps_used_to_hard_code(server, paths):
    hello = call(paths, "server/hello")
    names = [row["name"] for row in hello["modes"]]
    assert hello["mode"] in names
    assert all(row["about"] for row in hello["modes"])
    # The mode where nothing asks is picked by name, not stepped into
    assert [row["in_cycle"] for row in hello["modes"]].count(False) == 1
    servers = call(paths, "model/server/list")
    assert "default_server" in servers


def test_the_apps_name_no_mode_or_choice():
    """No app hard-codes a mode or an ask's choices: they come from the
    server (a mode's name compared, or a choice's own word)."""
    import re

    import assembly
    names = [row["name"] for row in assembly.mode_rows()]
    # A choice's words, as the ask's box shows them
    choices = ["Yes, and don't ask again"]
    plain = "|".join(re.escape(n) for n in names)
    # A mode's name where code compares or sets a mode, any distinctive
    # name or choice anywhere
    as_mode = re.compile(rf"\bmode\b\W{{1,6}}[\"']({plain})[\"']")
    words = [n for n in names if n not in ("workspace", "full")]
    anywhere = re.compile(
        "[\"'](" + "|".join(re.escape(w) for w in words) + ")[\"']|"
        + "|".join(re.escape(c) for c in choices))
    found = []
    for path in [*(HERE / "apps").rglob("*.py"),
                 *(HERE / "client").rglob("*.py")]:
        for number, line in enumerate(path.read_text().splitlines(), 1):
            if as_mode.search(line) or anywhere.search(line):
                found.append(f"{path.relative_to(HERE)}:{number}: {line}")
    assert not found


# Who sends

def test_a_wrong_token_is_refused_even_where_the_socket_proves(server, paths):
    reply = call(paths, "server/hello", token="not-the-token")
    assert reply["ok"] is False and "token" in reply["error"]


def test_where_the_socket_cant_tell_the_token_proves(server, paths,
                                                     monkeypatch):
    monkeypatch.setattr(peers, "peer_of", lambda conn: (None, None))
    unproven = call(paths, "server/hello")
    assert unproven["ok"] is False and "token" in unproven["error"]
    token = paths.app_token.read_text().strip()
    assert call(paths, "server/hello", token=token)["ok"] is True


def test_the_token_file_is_the_users_alone_and_kept(server, paths):
    mode = stat.S_IMODE(paths.app_token.stat().st_mode)
    assert mode == 0o600
    before = paths.app_token.read_text()
    assert peers.AppToken(paths.app_token).make() == paths.app_token
    assert paths.app_token.read_text() == before


def test_a_token_lifts_no_limit_of_zeros_own_commands(server, paths):
    sid = started(server, paths)
    token = paths.app_token.read_text().strip()
    reply = client_in_a_child(paths.socket, {
        "message": "session/rename", "id": "r-2", "session": sid,
        "title": "Taken", "token": token,
    })
    assert reply == {"ok": False, "code": messages.AUTHORIZATION_REFUSED,
                     "error": peers.COMMAND_REFUSED}
    assert server.runtime.store.session(sid)["title"] != "Taken"


# Release order

def test_a_restart_from_an_older_client_is_not_done(server, paths):
    older = request(paths.socket, {"message": "server/stop",
                                   "reason": "restart"})
    assert older["ok"] is False
    assert f"protocols {version.OLDEST} to {version.PROTOCOL}" in older["error"]
    named = call(paths, "server/stop", id="stop-1", reason="restart",
                 version="0.0.1")
    assert named["stopping"] is False
    assert call(paths, "server/hello")["ok"] is True


def test_a_client_stays_with_a_newer_server():
    ours = version.release()
    assert launcher.newer({"protocol": version.PROTOCOL,
                           "server_protocol": version.PROTOCOL + 1})
    assert launcher.newer({"protocol": version.PROTOCOL,
                           "version": "999.0.0"})
    assert not launcher.newer({"protocol": version.PROTOCOL,
                               "version": ours})
    assert not launcher.newer({"protocol": version.PROTOCOL})


# The way in

def test_server_start_names_the_way_in(server, paths, capsys):
    assert zero.main(["server", "start", "--json"]) == 0
    way_in = json.loads(capsys.readouterr().out)
    assert way_in["socket"] == str(paths.socket)
    assert Path(way_in["token_file"]).is_file()
    assert way_in["protocol"] == version.PROTOCOL
    assert way_in["pid"] == os.getpid()


# Replies from the store, in one place

def test_a_column_renamed_changes_no_reply_and_no_protocol(server, paths,
                                                           monkeypatch):
    sid = started(server, paths)
    row = dict(server.runtime.store.session(sid))
    before = replies.session_row(row)
    schema_before = schema.text()
    renamed = {("turn_end_seq" if k == "end_seq" else k): v
               for k, v in row.items()}
    monkeypatch.setattr(replies, "TURN_END_COLUMN", "turn_end_seq")
    assert replies.session_row(renamed) == before
    assert schema.text() == schema_before
    assert version.PROTOCOL == json.loads(
        schema.PATH.read_text())["x-protocol"]


def test_every_reply_is_built_from_declared_columns():
    """The rows a reply carries are the schema's, field for field."""
    rows = schema.build()["$defs"]
    session_fields = set(rows["row.session"]["properties"])
    built = {*replies.SESSION_COLUMNS, "archived", "unseen", "pending",
             "ask"}
    # The services add theirs after (jobs, subagents)
    assert built <= session_fields


# An app in any language

CLIENT = textwrap.dedent('''
    import json, socket, sys

    def ask(path, message):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.connect(path)
            s.sendall((json.dumps(message) + "\\n").encode())
            return json.loads(s.makefile().readline())

    path = sys.argv[1]
    hello = ask(path, {"message": "server/hello", "protocol": 15})
    sent = {"message": "setting/set", "protocol": 15, "id": "raw-1",
            "name": "server_idle_minutes", "value": 7}
    first, again = ask(path, sent), ask(path, sent)
    print(json.dumps({"modes": [m["name"] for m in hello["modes"]],
                      "first": first, "again": again}))
''')


def test_an_app_with_no_zero_code_gets_in(paths, tmp_path):
    """The real server as a process, and a client that knows only the
    socket and the protocol: a sibling, as any app is."""
    script = tmp_path / "client.py"
    script.write_text(CLIENT)
    env = {**os.environ, "PYTHONUNBUFFERED": "1"}
    command = [sys.executable, str(HERE / "apps" / "cli" / "main.py"), "server"]
    proc = subprocess.Popen(command, env=env, cwd=tmp_path,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True)
    try:
        deadline = time.monotonic() + 15
        while not paths.socket.exists():
            assert proc.poll() is None, proc.stdout.read()
            assert time.monotonic() < deadline, "no socket after 15 s"
            time.sleep(0.1)
        done = subprocess.run([sys.executable, "-I", str(script),
                               str(paths.socket)], cwd=tmp_path,
                              capture_output=True, text=True, timeout=30)
        assert done.returncode == 0, done.stderr
        out = json.loads(done.stdout)
        assert "workspace" in out["modes"]
        assert out["first"]["ok"] is True
        assert out["again"] == {**out["first"], "replayed": True}
    finally:
        proc.terminate()
        proc.wait(15)


def test_unversioned_store_with_missing_ask_labels_is_refused_before_writes(tmp_path):
    import re
    import sqlite3

    from server import store as kernel_store

    # The kernel's tables as they were, the asks without their labels
    before = re.sub(r",\n(\s*--[^\n]*\n)*\s*choice_labels TEXT", "",
                    kernel_store.SCHEMA)
    assert before != kernel_store.SCHEMA
    path = tmp_path / "zero.db"
    db = sqlite3.connect(path)
    db.executescript(before)
    for sid, seq in (("with-ask", 9), ("without", 7)):
        db.execute("INSERT INTO sessions (id, title, source, model, mode, "
                   "workspace, state, created_at, updated_at, log_seq) "
                   "VALUES (?, 't', 'cli', 'm', 'default', '/', 'idle', 0, 0, "
                   "?)", (sid, seq))
    db.execute("INSERT INTO asks (id, session, call, turn, tool, command, "
               "why, status, created_at) VALUES ('a1', 'with-ask', 'c', 't', "
               "'run_command', 'ls', 'why', 'approved', 0)")
    db.commit()
    db.close()
    original = path.read_bytes()
    with pytest.raises(ValueError, match="database format 0"):
        Store(path)
    assert path.read_bytes() == original
    assert list(tmp_path.iterdir()) == [path]
    with readonly_database(path) as saved:
        assert dict(saved.execute("SELECT id, log_seq FROM sessions")) == {"with-ask": 9, "without": 7}
        assert saved.execute("SELECT id, status FROM asks").fetchall() == [("a1", "approved")]


# A watch that doesn't keep the server up (7.6.2: a web page left open)


def idle_server(paths, minutes):
    import assembly
    from server.main import build_runtime
    from server.server import Server

    def session(sid, info, log=None, ask=None):
        return assembly.server_session(paths, sid, info, log=log, ask=ask,
                                       client=None, instructions=None)

    found = Server(build_runtime(paths, session, model="scripted"), paths,
                   server_idle_minutes=minutes)
    ready = threading.Event()
    thread = threading.Thread(target=found.serve, kwargs={"ready": ready})
    thread.start()
    assert ready.wait(10)
    return found, thread


@pytest.mark.parametrize("message", ["session/list", "session/watch"])
def test_a_light_watch_lets_the_server_leave_idle_and_says_so(paths, message):
    found, thread = idle_server(paths, 0.02)
    try:
        fields = ({"watch": True} if message == "session/list"
                  else {"session": "none-such"})
        connection = Connection(paths)
        if message == "session/watch":
            # A session to watch
            sid = connection.send("hi", workspace=str(paths.home))["session"]
            found.runtime.wait(timeout=10)
            fields = {"session": sid}
        stream = connection.stream(messages.request(
            message, keeps_server_up=False, **fields))
        events = list(stream)
        thread.join(15)
        assert not thread.is_alive()
        assert stream.bye == "idle" and events
    finally:
        found.stop()
        thread.join(15)


def test_a_watch_still_keeps_the_server_up(paths):
    found, thread = idle_server(paths, 0.02)
    try:
        stream = Connection(paths).watch_list()
        thread.join(3)
        assert thread.is_alive()
        stream.close()
        thread.join(15)
        assert not thread.is_alive()
    finally:
        found.stop()
        thread.join(15)


def test_keeps_server_up_is_a_yes_or_no(server, paths):
    reply = request(paths.socket, {
        "message": "session/list", "protocol": version.PROTOCOL, "watch": True,
        "keeps_server_up": "no"})
    assert not reply["ok"] and "true or false" in reply["error"]


def test_session_list_watch_emits_incremental_diffs_and_resyncs(server, paths):
    from client import session_list

    stream = Connection(paths).watch_list(archived=False)
    events = []
    ready = threading.Event()

    def collect():
        for ev in stream:
            events.append(ev)
            ready.set()

    reader = threading.Thread(target=collect, daemon=True)
    reader.start()
    try:
        assert ready.wait(10)
        assert events[0] == {"sessions": []}
        by_id = {}
        session_list.apply_list_event(by_id, events[0])

        # Creating a session sends an incremental upsert, never a full snapshot
        sid = started(server, paths, title="First")
        deadline = time.monotonic() + 10
        while not any(
            sid in [r["id"] for r in ev.get("upsert", ())]
            for ev in events[1:]
        ):
            assert time.monotonic() < deadline, events
            time.sleep(0.02)
        assert all("sessions" not in ev for ev in events[1:])

        # Renaming sends only the renamed session in upsert
        before = len(events)
        assert call(paths, "session/rename", id="ren-1", session=sid,
                    title="Renamed")["ok"]
        deadline = time.monotonic() + 10
        while not any(
            any(r["id"] == sid and r["title"] == "Renamed"
                for r in ev.get("upsert", ()))
            for ev in events[before:]
        ):
            assert time.monotonic() < deadline, events[before:]
            time.sleep(0.02)

        # Touching a session bumps summary_revision and emits an incremental upsert
        before_bump = len(events)
        prev_rev = next(
            r["summary_revision"]
            for ev in reversed(events)
            for r in ev.get("upsert", ())
            if r["id"] == sid
        )
        server.runtime.store.write(lambda db: db.execute(
            "UPDATE sessions SET log_seq = log_seq + 1 WHERE id = ?", (sid,)
        ))
        deadline = time.monotonic() + 10
        while not any(
            any(
                r["id"] == sid and r["summary_revision"] > prev_rev
                for r in ev.get("upsert", ())
            )
            for ev in events[before_bump:]
        ):
            assert time.monotonic() < deadline, events[before_bump:]
            time.sleep(0.02)

        # An unrelated write that touches no session produces no diff
        before_noop = len(events)
        server.runtime.store.write(lambda db: db.execute("SELECT 1"))
        time.sleep(0.2)
        assert len(events) == before_noop

        # Archiving removes the session from an archived=False watch
        before_arch = len(events)
        assert call(paths, "session/archive", id="arc-1", session=sid)["ok"]
        deadline = time.monotonic() + 10
        while not any(sid in ev.get("remove", ()) for ev in events[before_arch:]):
            assert time.monotonic() < deadline, events[before_arch:]
            time.sleep(0.02)

        # Unarchiving brings it back as an upsert
        before_unarch = len(events)
        assert call(paths, "session/unarchive", id="unarc-1", session=sid)["ok"]
        deadline = time.monotonic() + 10
        while not any(
            any(r["id"] == sid for r in ev.get("upsert", ()))
            for ev in events[before_unarch:]
        ):
            assert time.monotonic() < deadline, events[before_unarch:]
            time.sleep(0.02)

        # Deleting emits remove
        before_del = len(events)
        assert call(paths, "session/delete", id="del-1", session=sid)["ok"]
        deadline = time.monotonic() + 10
        while not any(sid in ev.get("remove", ()) for ev in events[before_del:]):
            assert time.monotonic() < deadline, events[before_del:]
            time.sleep(0.02)

        # Applying every event in order ends with the same empty list
        for ev in events[1:]:
            session_list.apply_list_event(by_id, ev)
        assert by_id == {}
    finally:
        stream.close()
        reader.join(5)


def test_session_list_watch_resyncs_after_ring_buffer_overflow():
    from server.watchers import WatcherHub

    hub = WatcherHub(list_diff_max=3)
    v0 = hub.list_version
    for i in range(5):
        hub.notify_list_changed({f"s{i}"})
    # Too far behind -> None signals full resync
    ver, touched = hub.list_changes_since(v0)
    assert ver == hub.list_version and touched is None
    # Recent version returns exact touched set
    ver, recent = hub.list_changes_since(hub.list_version - 2)
    assert ver == hub.list_version and recent == frozenset({"s3", "s4"})
    # Empty change set does not advance list_version
    v_before = hub.list_version
    hub.notify_list_changed(frozenset())
    assert hub.list_version == v_before
