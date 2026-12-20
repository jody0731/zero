"""Terminal decisions and plain rendering, with no terminal attached."""

import os
import signal
import subprocess
import sys

import pytest

from apps.cli import main as zero
from apps.tui.controller import SessionInput
from client import connection, launcher, session_list, transport
from client.connection import Connection, NotRunning
from client.render import Renderer
from protocol import entries as wire_entries, version


def test_watch_shutdown_interrupts_a_read_and_closes_the_stream_once(monkeypatch, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    import threading

    reading = threading.Event()
    interrupted = threading.Event()
    calls = []

    class Stream:
        def __iter__(self):
            return self

        def __next__(self):
            reading.set()
            assert interrupted.wait(3)
            calls.append("eof")
            raise StopIteration

        def close(self):
            calls.append("stream")

    class Transport:
        def sendall(self, data):
            pass

        def settimeout(self, seconds):
            pass

        def makefile(self, *, encoding):
            return Stream()

        def shutdown(self, how):
            calls.append("shutdown")
            interrupted.set()

        def close(self):
            calls.append("transport")

    monkeypatch.setattr(transport, "connect", lambda path: Transport())
    watch = connection.Watch(tmp_path / "door", payload={"message": "session/list", "watch": True})

    def receive():
        with watch:
            return list(watch)

    with ThreadPoolExecutor(max_workers=1) as worker:
        result = worker.submit(receive)
        assert reading.wait(3)
        watch.close()
        assert result.result(timeout=3) == []
    assert calls == ["shutdown", "eof", "stream", "transport"]
    assert list(watch) == []


def wire_record(kind, fields=None, *, origin=None, children=None, links=None,
                identifier=None, recorded_at="", **hints):
    entry = {"type": kind, "fields": dict(fields or {})}
    if origin is not None:
        entry["origin"] = origin
    elif kind == "chat/assistant_reply":
        entry["origin"] = "model"
    elif kind == "chat/user_message":
        entry["origin"] = "user"
    elif kind == "tools/result":
        entry["origin"] = "tool"
    if identifier is not None:
        entry["id"] = identifier
    if children is not None:
        entry["entries"] = children
    if links is not None:
        entry["links"] = links
    return {"seq": 1, "time": recorded_at, "entry": entry, **hints}


class FakeConnection:
    def __init__(self):
        self.calls = []

    def send(self, text, **options):
        self.calls.append(("send", text, options))
        return {"ok": True, "session": options["session"] or "new", "id": "m"}

    def stop(self, session):
        self.calls.append(("stop", session))
        return {"ok": True, "stopped": True}


def test_a_line_starts_a_session_and_a_mid_turn_line_sends_to_it():
    connection = FakeConnection()
    state = SessionInput(connection, mode="readOnly", model="scripted")
    state.line("q")
    assert state.session == "new" and state.running
    state.line("steer")
    options = {"mode": "readOnly", "model": "scripted", "reply_to": None,
               "workspace": None}
    assert connection.calls == [
        ("send", "q", {"session": None, **options}),
        ("send", "steer", {"session": "new", **options}),
    ]
    state.event({"record": wire_record("sessions/turn_end")})
    state.line("next turn")
    assert connection.calls[-1][0:2] == ("send", "next turn")
    assert connection.calls[-1][2]["session"] == "new"


def asked(name="ask-1"):
    return {"record": wire_record(
        "sessions/ask", {"ask": name, "tool": "run_command", "command": "x"},
        identifier=name,
    )}


@pytest.mark.parametrize("text", ["y", "sure, go ahead", "no", "why?"])
def test_a_line_typed_while_an_ask_waits_is_sent_marked_for_it(text):
    # Any words: the consent check, not the client, decides what they mean
    connection = FakeConnection()
    state = SessionInput(connection, "s", mode="workspace", model="scripted", workspace="/repo")
    state.event(asked())
    state.line(text, reply_to="ask-1")
    assert connection.calls == [("send", text, {
        "session": "s", "mode": None, "model": None, "reply_to": "ask-1",
        "workspace": None,
    })]


def test_a_blank_line_at_an_ask_sends_nothing():
    connection = FakeConnection()
    state = SessionInput(connection, "s")
    state.event(asked())
    state.line("  ")
    assert connection.calls == [] and state.ask is not None


def test_the_answer_record_clears_its_ask_only():
    state = SessionInput(FakeConnection(), "s")
    state.event(asked())
    assert not state.running
    state.event({"record": wire_record("sessions/answer", {"ask": "ask-other"})})
    assert state.ask is not None
    state.event({"record": wire_record("sessions/answer", {"ask": "ask-1"})})
    assert state.ask is None and state.running
    state.line("next")
    assert state.connection.calls[-1][2]["reply_to"] is None


def test_ctrl_c_at_a_parked_turn_stops_nothing_and_says_why():
    connection = FakeConnection()
    state = SessionInput(connection, "s")
    state.event({"record": wire_record("chat/user_message")})
    state.event(asked())
    assert not state.ctrl_c(empty=True)
    assert not state.ctrl_c(empty=True)
    assert connection.calls == [] and not state.leaving
    assert state.notice == (
        "Nothing is running: a question is waiting. Answer it, or type a message."
    )


@pytest.mark.parametrize("text", ["quit", "exit", " /bye ", "QUIT"])
def test_quit_exit_and_bye_leave_instead_of_reaching_the_model(text):
    state = SessionInput(FakeConnection(), "s")
    assert state.leaves(text)
    assert not state.leaves("quit the app")


def test_ctrl_d_at_a_parked_turn_says_how_to_answer_later():
    state = SessionInput(FakeConnection(), "s")
    state.event(asked())
    assert state.eof() == (
        "The question waits in ZERO; `zero` brings you back to it."
    )


def test_ctrl_c_stops_a_running_turn_and_idle_ctrl_c_clears_then_leaves():
    connection = FakeConnection()
    state = SessionInput(connection, "s")
    state.event({"record": wire_record("chat/user_message")})
    assert not state.ctrl_c(empty=False)
    assert connection.calls == [("stop", "s")]
    state.event({"record": wire_record("sessions/turn_end")})
    assert not state.ctrl_c(empty=False)
    assert state.ctrl_c(empty=True)
    assert state.leaving
    assert len(connection.calls) == 1


def test_a_line_resets_the_double_interrupt_and_blank_lines_do_not_send():
    connection = FakeConnection()
    state = SessionInput(connection, "s")
    assert not state.ctrl_c()
    state.line(" ")
    assert not connection.calls
    assert not state.ctrl_c()
    assert state.ctrl_c()


def test_ctrl_d_leaves_a_running_turn_with_a_return_command():
    connection = FakeConnection()
    state = SessionInput(connection, "s")
    state.running = True
    assert state.eof() == (
        "The turn goes on in ZERO; `zero` brings you back to it."
    )
    assert state.leaving and not connection.calls


@pytest.mark.parametrize("record, expected", [
    (wire_record("sessions/header"), []),
    (wire_record("sessions/step"), []),
    (wire_record("chat/user_message", {"text": "q", "source": "this"}), ["you> q"]),
    (wire_record("chat/user_message",
                 {"text": "q", "source": "this", "steer": True}), []),
    (wire_record("chat/user_message",
                 {"text": "q", "source": "terminal-12"}), ["you> q"]),
    (wire_record("sessions/notice", {"text": "[go on]", "continue": True}),
     ["(you asked ZERO to go on)"]),
    (wire_record("chat/user_message",
                 {"text": "q", "source": "phone", "steer": True}),
     ["phone (steer)> q"]),
    (wire_record("chat/assistant_reply",
                 children=[{"type": "chat/text", "fields": {"text": "hello"}}]),
     ["hello"]),
    (wire_record("tools/result", {"result": "one\ntwo"}), ["one", "two"]),
    (wire_record("sessions/harness_note", {"text": "notice"}), ["notice"]),
    (wire_record("sessions/turn_end", {"outcome": "answered", "seconds": 2}),
     ["(2 s)"]),
    (wire_record("sessions/turn_end",
                 {"outcome": "interrupted", "detail": "stop", "seconds": 2}),
     ["(interrupted: stop, 2 s)"]),
    (wire_record("sessions/turn_end",
                 {"outcome": "crashed", "error": "trace\nValueError: bad"}),
     ["(crashed: ValueError: bad, 0 s)"]),
])
def test_renderer_handles_each_record_type(record, expected):
    assert Renderer("this").event({"record": record}) == expected


def test_renderer_shows_calls_and_clips_each_result_to_head_and_tail():
    renderer = Renderer()
    # A call's line is the server's summary of it (the record as the server
    # sends it); without one, its raw arguments
    call = {"type": "tools/call", "id": "c1",
            "fields": {"name": "run_command", "arguments": '{"command": "date"}'}}
    assert renderer.event({"record": wire_record(
        "chat/assistant_reply",
        children=[{"type": "chat/text", "fields": {"text": "looking"}}, call],
        call_summaries={"c1": "date"},
    )}) == ["looking", "> $ date"]
    assert renderer.event({"record": wire_record(
        "chat/assistant_reply", children=[call],
    )}) == ['> $ {"command": "date"}']
    lines = [f"line {n}" for n in range(15)]
    assert renderer.event({"record": wire_record(
        "tools/result", {"result": "\n".join(lines)},
    )}) == lines[:5] + ["[... 5 lines cut ...]"] + lines[-5:]


def test_renderer_shows_ask_and_answer_records_and_resumed_time():
    renderer = Renderer("desk")
    assert renderer.event({"record": wire_record(
        "sessions/ask",
        {"ask": "a", "tool": "run_command", "command": "date",
         "why": "rule: the call asks first: unclear", "reason": "unclear"},
    )}) == ["? run_command: date (unclear)"]
    assert renderer.event({"record": wire_record(
        "sessions/answer", {"yes": True, "source": "phone"},
    )}) == ["(phone: approved)"]
    assert renderer.event({"record": wire_record(
        "sessions/answer", {"yes": False, "source": "desk"},
    )}) == ["(you replied; not run)"]
    renderer.event({"record": wire_record(
        "chat/user_message", {"text": "q"}, recorded_at="2026-10-27T12:00:00+00:00",
    )})
    renderer.event({"record": wire_record(
        "sessions/harness_note", {"kind": "restarted", "text": "back"},
    )})
    assert renderer.event({"record": wire_record(
        "sessions/turn_end", {"outcome": "answered", "seconds": 2},
        recorded_at="2026-10-27T12:00:24+00:00",
    )}) == ["(24 s in all, resumed once)"]


def test_protocol_entries_handles_notice_continue_compaction_and_links():
    # Trap A: continue notice vs background notice
    cont = wire_record("sessions/notice", {"text": "[continue]", "continue": True})
    assert wire_entries.is_continue(cont)
    assert not wire_entries.is_notice(cont)
    assert wire_entries.is_turn_input(cont)

    # Trap B: background notice full text from tool-origin chat/text child
    bg = wire_record(
        "sessions/notice", {"text": "short", "source": "job"},
        children=[{"type": "chat/text", "origin": "tool",
                   "fields": {"text": "full output"}}],
        notice_source="a background job",
    )
    assert wire_entries.is_notice(bg) and not wire_entries.is_continue(bg)
    assert wire_entries.message_text(bg) == "full output"

    # Trap C: compaction summary from model-origin chat/text child or fields.summary
    handoff = wire_record(
        "context/compaction_handoff", {"reason": "automatic"},
        children=[{"type": "chat/text", "origin": "model",
                   "fields": {"text": "Model summary"}}],
    )
    assert wire_entries.compaction_summary(handoff) == "Model summary"
    fallback = wire_record("context/compaction_handoff", {"summary": "Field summary"})
    assert wire_entries.compaction_summary(fallback) == "Field summary"

    # Link fallbacks for ask_id and tool_call_id
    ask_link = wire_record(
        "sessions/ask", {}, identifier="ask-7",
        links=[{"relation": "asks_about", "target_id": "call-7"}],
    )
    ans_link = wire_record(
        "sessions/answer", {},
        links=[{"relation": "answers", "target_id": "ask-7"}],
    )
    res_link = wire_record(
        "tools/result", {},
        links=[{"relation": "answers", "target_id": "call-7"}],
    )
    assert wire_entries.ask_id(ask_link) == wire_entries.ask_id(ans_link) == "ask-7"
    assert (
        wire_entries.tool_call_id(ask_link)
        == wire_entries.tool_call_id(res_link)
        == "call-7"
    )


def test_apply_list_event_applies_snapshots_upserts_removes_and_sort_order():
    by_id = {}
    rows = session_list.apply_list_event(by_id, {"sessions": [
        {"id": "a", "state": "idle", "updated_at": 10, "created_at": 1},
        {"id": "b", "state": "waiting", "updated_at": 5, "created_at": 2},
    ]})
    assert [r["id"] for r in rows] == ["b", "a"]
    rows = session_list.apply_list_event(by_id, {
        "upsert": [{"id": "c", "state": "idle", "updated_at": 20, "created_at": 3}],
        "remove": ["a"],
    })
    assert [r["id"] for r in rows] == ["c", "b"]
    rows = session_list.apply_list_event(by_id, {"upsert": [{**by_id["b"], "pinned": True}]})
    assert [r["id"] for r in rows] == ["c", "b"]
    assert session_list.pinned_sessions(rows) == [by_id["b"]]
    rows = session_list.apply_list_event(by_id, {"upsert": [{**by_id["b"], "state": "idle"}]})
    assert [r["id"] for r in rows] == ["c", "b"]
    assert session_list.pinned_sessions(rows) == [by_id["b"]]
    rows = session_list.apply_list_event(by_id, {"upsert": [{**by_id["b"], "sort_order": "V"}]})
    assert [r["id"] for r in rows] == ["b", "c"]


def test_a_retry_after_a_dropped_server_reuses_the_message_id(paths, monkeypatch):
    payloads, starts = [], []

    def request(path, payload, timeout=30):
        payloads.append(payload)
        if len(payloads) == 1:
            raise NotRunning("down")
        return {"ok": True, "session": "s", "admitted": True}

    monkeypatch.setattr(connection, "request", request)
    reply = Connection(paths, ensure=lambda: starts.append(True)).send("q")
    # Once before the first request (find the server, check its versions), once
    # when the request found none
    assert starts == [True, True]
    assert payloads[0] == payloads[1]
    assert reply["id"] == payloads[0]["id"]


def hello_reply(pid=42, build=None, busy=None):
    return {"ok": True, "protocol": version.PROTOCOL,
            "build": build or version.build_hash(),
            "pid": pid, "started_at": 0, "busy_with": busy or {}}


def test_start_runs_the_server_as_a_detached_process(paths, monkeypatch):
    calls, reports = [], []
    command = ["scripted-server", "--fixture", "sample turns.json"]

    def hello(path, payload, timeout):
        assert payload == {"message": "server/hello", "protocol": version.PROTOCOL}
        # Before the start lock, under it, then the started server
        if not calls:
            raise NotRunning("down")
        return hello_reply()

    monkeypatch.setattr(launcher, "request", hello)
    launcher.ensure_server(
        paths, command=command, systemd=False,
        popen=lambda argv, **kw: calls.append((argv, kw)), report=reports.append,
    )
    [(argv, options)] = calls
    expected = command
    if sys.platform == "linux":
        expected = [*launcher.SERVER_PYTHON, str(launcher.SERVER_SCRIPT),
                    "--subreaper", "--log-file", str(paths.server_log), *command]
    assert argv == expected
    assert options["stdin"] == subprocess.DEVNULL
    assert options["start_new_session"]
    assert options["stdout"] == options["stderr"] == subprocess.DEVNULL
    assert options["cwd"] == "/"
    assert not paths.run.exists() and not paths.server_log.exists()
    assert "pid 42" in reports[0]


def test_launchers_resolve_relative_custody_and_forward_identity_overrides(
    paths, tmp_path, monkeypatch
):
    from paths import Paths

    real_custody = tmp_path / "real-custody"
    real_custody.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    link = work / "rel-custody"
    link.symlink_to(real_custody, target_is_directory=True)

    monkeypatch.chdir(work)
    monkeypatch.setenv("ZERO_CUSTODY_DIR", "rel-custody")
    monkeypatch.setenv("ZERO_APP_NAME", "ZERO Shared")
    monkeypatch.setenv("ZERO_DEVICE_NAME", "Dev Box")

    # Systemd transient unit command forwards all resolved overrides before --working-directory=/.
    unit_argv = launcher.unit_command(paths, "zero-test-unit", ["server-bin"])
    assert f"--setenv=ZERO_HOME={paths.home}" in unit_argv
    assert f"--setenv=ZERO_CUSTODY_DIR={link}" in unit_argv
    assert "--setenv=ZERO_APP_NAME=ZERO Shared" in unit_argv
    assert "--setenv=ZERO_DEVICE_NAME=Dev Box" in unit_argv
    assert "UnsetEnvironment=ZERO_CUSTODY_DIR" not in unit_argv

    # Detached fallback resolves relative ZERO_CUSTODY_DIR before cwd="/" without following symlink.
    calls = []

    def hello(_path, _payload, _timeout):
        if not calls:
            raise NotRunning("down")
        return hello_reply()

    monkeypatch.setattr(launcher, "request", hello)
    launcher.ensure_server(
        paths, command=["scripted-server"], systemd=False,
        popen=lambda argv, **kw: calls.append((argv, kw)), report=lambda _msg: None,
    )
    [(_, options)] = calls
    assert options["cwd"] == "/"
    assert options["env"]["ZERO_HOME"] == str(paths.home)
    assert options["env"]["ZERO_CUSTODY_DIR"] == str(link)
    assert options["env"]["ZERO_APP_NAME"] == "ZERO Shared"
    assert options["env"]["ZERO_DEVICE_NAME"] == "Dev Box"

    # A detached server or transient unit for another explicit home does not inherit ZERO_CUSTODY_DIR.
    other = Paths(tmp_path / "other-home")
    other_unit_argv = launcher.unit_command(other, "zero-test-other", ["server-bin"])
    assert f"--setenv=ZERO_HOME={other.home}" in other_unit_argv
    assert not any(arg.startswith("--setenv=ZERO_CUSTODY_DIR=") for arg in other_unit_argv)
    unset_index = other_unit_argv.index("UnsetEnvironment=ZERO_CUSTODY_DIR")
    assert other_unit_argv[unset_index - 1] == "-p"

    calls.clear()
    launcher.ensure_server(
        other, command=["scripted-server"], systemd=False,
        popen=lambda argv, **kw: calls.append((argv, kw)), report=lambda _msg: None,
    )
    [(_, other_options)] = calls
    assert other_options["env"]["ZERO_HOME"] == str(other.home)
    assert "ZERO_CUSTODY_DIR" not in other_options["env"]


def test_subreaper_resolves_relative_custody_before_chdir(paths, tmp_path, monkeypatch):
    from contextlib import nullcontext

    from operating_system import process_identity
    from server import main as server_main

    work = tmp_path / "caller-cwd"
    work.mkdir()
    custody = work / "rel-custody"
    custody.mkdir()

    monkeypatch.chdir(work)
    monkeypatch.setenv("ZERO_CUSTODY_DIR", "rel-custody")
    monkeypatch.setattr(process_identity, "enable_subreaper", lambda: None)
    monkeypatch.setattr(process_identity, "bind_role", lambda _home, _role: nullcontext())
    monkeypatch.setattr(process_identity, "terminate_adopted_children", lambda _pid: None)

    spawned = []

    def fake_spawnp(file, argv, env, **_kw):
        spawned.append((file, argv, dict(env), os.getcwd()))
        return 4242

    monkeypatch.setattr(os, "posix_spawnp", fake_spawnp)
    monkeypatch.setattr(os, "waitpid", lambda _pid, _opts: (4242, 0))
    monkeypatch.setattr(os, "waitstatus_to_exitcode", lambda _status: 0)
    monkeypatch.setattr(signal, "signal", lambda _sig, _handler: None)

    rc = server_main.run_with_subreaper(["dummy-server"])
    assert rc == 0
    [(_, _, child_env, spawn_cwd)] = spawned
    assert spawn_cwd == str(paths.state)
    assert child_env["ZERO_HOME"] == str(paths.home)
    assert child_env["ZERO_CUSTODY_DIR"] == str(custody)


def test_failed_start_reports_the_reason(paths, monkeypatch):
    def down(*args, **kwargs):
        raise NotRunning("down")

    def broken(*args, **kwargs):
        raise OSError("could not execute")

    monkeypatch.setattr(launcher, "request", down)
    with pytest.raises(NotRunning, match="could not execute"):
        launcher.ensure_server(paths, popen=broken, systemd=False)
    with pytest.raises(NotRunning, match="did not answer"):
        launcher.ensure_server(paths, popen=lambda *a, **k: None, seconds=0,
                          systemd=False)


def test_install_writes_a_relocatable_quoted_command_under_temp_home(
    paths, tmp_path, monkeypatch, capsys
):
    from dev.engine_fixture import runnable
    from installation import install_folder

    monkeypatch.setenv("HOME", str(tmp_path / "Project O'Neil [β]"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "Data [β]"))
    monkeypatch.setenv("PATH", "/usr/bin")
    source = runnable(tmp_path / "unpacked")
    assert zero.install_release(source) == 0
    command = install_folder.default_bin() / "zero"
    assert command.stat().st_mode & 0o777 == 0o755
    assert command.read_bytes() == (source / "bin/zero").read_bytes()
    assert str(source) not in command.read_text()
    assert "new terminal" in capsys.readouterr().out
    assert subprocess.check_output([command, "--version"], text=True).strip() == "zero " + version.release()
    subprocess.run(["sh", "-ec", '. "$HOME/.profile" && zero --version'], check=True)
    installed = install_folder.InstallFolder().release(version.release())
    monkeypatch.setattr(zero, "ROOT", installed / "zero")
    assert zero.uninstall() == 0
    assert not command.exists()
    assert (command.parents[2] / ".profile").read_bytes() == b""


def test_installed_clients_attach_across_builds_and_check_features_before_use(monkeypatch, paths):
    monkeypatch.setattr(launcher.install_folder, "release_folder", lambda: paths.home)
    monkeypatch.setattr(version, "build_hash", lambda: pytest.fail("computed a development hash"))
    monkeypatch.setattr(launcher, "shutdown", lambda *a, **kw: pytest.fail("sent a restart"))
    reply = dict(protocol=version.PROTOCOL, version="0.7.99", build="another",
                 features=list(version.REQUIRED_FEATURES), busy_with={})
    assert launcher.server_is_current(paths, reply, print, 1)
    with pytest.raises(connection.ProtocolError, match="interactive_terminal"):
        launcher.server_is_current(paths, dict(reply, features=[]), print, 1)


def test_status_does_not_start_a_missing_server(paths, capsys):
    def forbidden(*args, **kwargs):
        raise AssertionError("status should only observe")

    assert zero.main(["server", "status"], start_popen=forbidden) == 1
    assert "isn't running" in capsys.readouterr().out
    assert not paths.server_log.exists()


def test_a_nonanswering_socket_is_reported_as_not_running(paths, monkeypatch):
    class Silent:
        closed = False

        def close(self):
            self.closed = True

        def settimeout(self, seconds):
            assert seconds > 0

        def send(self, data):
            return min(len(data), 3)

        def recv(self, size):
            raise TimeoutError

    silent = Silent()
    monkeypatch.setattr(transport, "connect", lambda *a, **kw: silent)
    with pytest.raises(NotRunning, match="did not answer"):
        connection.request(paths.socket, {"message": "ping"}, timeout=0.05)
    assert silent.closed


def test_a_request_a_server_took_but_didnt_answer_isnt_sent_again(tmp_path):
    # It may be running there: a fork or a delete sent twice runs twice
    import socket as sockets
    import threading
    from types import SimpleNamespace

    from client.connection import Connection, NoAnswer

    path = tmp_path / "zero.sock"
    listener = sockets.socket(sockets.AF_UNIX)
    listener.bind(str(path))
    listener.listen()
    got, held = [], []

    def serve():
        while True:
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            got.append(conn.recv(4096))
            held.append(conn)

    threading.Thread(target=serve, daemon=True).start()
    started = []
    connection = Connection(SimpleNamespace(socket=path),
                            ensure=lambda: started.append(1))
    connection.checked = True
    try:
        connection.call({"type": "session/fork", "session": "a"}, timeout=0.3)
    except NoAnswer:
        pass
    else:
        raise AssertionError("an unanswered request raised nothing")
    listener.close()
    assert len(got) == 1 and started == []
