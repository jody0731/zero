"""Verify control socket admission for user processes and ZERO's commands."""

import json
import os
import struct
import subprocess
import sys
import textwrap
from types import SimpleNamespace

import pytest

from operating_system import home_lock
from operating_system import process_identity
from client.connection import request
from server import peers
from server.server import Server
from protocol import messages, version
import test_server
from test_server import send

# ZERO's running server, as test_server.py's tests have it
server = test_server.server


def client_in_a_child(path, request):
    """Send `request` from a child process of this one (as a command ZERO
    runs would be); its reply."""
    payload = {"protocol": version.PROTOCOL, **request}
    code = textwrap.dedent("""
        import json, socket, sys
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(10)
            s.connect(sys.argv[1])
            s.sendall((sys.argv[2] + "\\n").encode())
            print(s.makefile().readline())
    """)
    done = subprocess.run(
        [sys.executable, "-I", "-c", code, str(path), json.dumps(payload)],
        capture_output=True, text=True, timeout=30,
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


# Telling them apart


def test_a_child_and_a_grandchild_are_own_and_the_server_itself_is_not():
    mine = peers.Peers(pid=os.getpid(), unit=None)
    child = subprocess.Popen(["sleep", "5"])
    shell = subprocess.Popen(["bash", "-c", "sleep 5 & wait"])
    try:
        grandchild = None
        for _ in range(100):
            found = subprocess.run(["pgrep", "-P", str(shell.pid)],
                                   capture_output=True, text=True).stdout.split()
            if found:
                grandchild = int(found[0])
                break
            subprocess.run(["sleep", "0.02"])
        assert mine.is_zero_command(child.pid)
        assert grandchild is not None and mine.is_zero_command(grandchild)
        assert not mine.is_zero_command(os.getpid())
        assert not mine.is_zero_command(os.getppid())
        assert not mine.is_zero_command(1)
        assert not mine.is_zero_command(None)
    finally:
        child.kill()
        shell.kill()
        child.wait()
        shell.wait()


def test_in_a_unit_of_its_own_the_servers_cgroup_counts_too(monkeypatch):
    """A command that left the server's process tree (its parent gone, taken
    in by systemd) still lives in the server's unit."""
    client_pid = os.getpid()
    server_pid, terminal_pid = client_pid + 1, client_pid + 2
    unit = "0::/user.slice/app.slice/zero-server.service\n"
    terminal = "0::/user.slice/app.slice/terminal.scope\n"
    groups = {server_pid: unit, terminal_pid: terminal, client_pid: unit}
    monkeypatch.setattr(process_identity, "process_cgroup", lambda pid, proc=None: groups.get(pid))
    monkeypatch.setattr(process_identity, "process_parent", lambda pid, proc=None: 1)
    assert peers.Peers(pid=server_pid, unit="zero-server").is_zero_command(client_pid)
    assert not peers.Peers(pid=server_pid, unit=None).is_zero_command(client_pid)
    groups[client_pid] = terminal
    assert not peers.Peers(pid=server_pid, unit="zero-server").is_zero_command(client_pid)
    assert not peers.Peers(pid=terminal_pid, unit="zero-server").is_zero_command(client_pid)


def test_the_unit_names_itself_to_the_server():
    from client import launcher
    from paths import Paths

    argv = launcher.unit_command(Paths(), "zero-test-x", ["zero-server"])
    assert "--setenv=ZERO_SERVER_UNIT=zero-test-x" in argv
    assert argv.index("--setenv=ZERO_SERVER_UNIT=zero-test-x") < argv.index("--")


def test_live_peers_skip_asleep_role_and_legacy_probes(paths, monkeypatch):
    def unexpected_probe(*args, **kwargs):
        pytest.fail("a live server used an asleep identity probe")

    monkeypatch.setattr(process_identity, "discover_role_holders", unexpected_probe)
    monkeypatch.setattr(home_lock, "legacy_lock_is_exclusive", unexpected_probe)
    peers.Peers(pid=2**31 - 1, unit=None, paths=paths).require_user(os.getpid())
    with subprocess.Popen(["sleep", "5"]) as child:
        try:
            with pytest.raises(process_identity.CommandRefused):
                peers.Peers(unit=None, paths=paths).require_user(child.pid)
        finally:
            child.terminate()


@pytest.mark.parametrize("request_fields", [
    {"message": "server/authorize"},
    {"message": "session/list"},
    {"message": "session/list", "watch": True},
    {"message": "session/read"},
    {"message": "session/watch"},
    {"message": "session/start"},
    {"message": "session/send"},
    {"message": "session/rename"},
    {"message": "attachment/get"},
    {"message": "job/list"},
])
def test_own_command_is_refused_before_dispatch(paths, monkeypatch, request_fields):
    server = Server(SimpleNamespace(store=None, streaming_messages={}), paths)
    pid = os.getppid()
    monkeypatch.setattr(process_identity, "process_owner", lambda pid, proc=None: os.getuid())
    parents = {pid: os.getpid(), os.getpid(): 1}
    monkeypatch.setattr(process_identity, "process_parent", lambda pid, proc=None: parents.get(pid))
    monkeypatch.setattr(server, "reply_to", lambda *a, **k: pytest.fail("dispatch"))
    monkeypatch.setattr(server, "watch", lambda *a, **k: pytest.fail("watch"))
    monkeypatch.setattr(server, "watch_list", lambda *a, **k: pytest.fail("list watch"))
    reply = in_process_request(server, request_fields, pid=pid)
    assert reply == {"ok": False, "error": peers.COMMAND_REFUSED,
                     "code": messages.AUTHORIZATION_REFUSED}


def in_process_request(server, fields, *, pid=None):
    payload = json.dumps({"protocol": version.PROTOCOL, **fields}).encode() + b"\n"
    credentials = struct.pack("3i", os.getpid() if pid is None else pid,
                              os.getuid(), os.getgid())
    sent = []
    conn = SimpleNamespace(recv=lambda size: payload, settimeout=lambda timeout: None,
                           sendall=sent.append, getsockopt=lambda *args: credentials)
    server.serve_connection(conn)
    return json.loads(b"".join(sent))


@pytest.mark.parametrize("relayed", [False, True])
@pytest.mark.parametrize("process_state", ["unknown_owner", "other_owner", "no_parent", "broken_chain"])
def test_unverified_processes_are_refused(paths, monkeypatch, relayed, process_state):
    server = Server(SimpleNamespace(store=None, streaming_messages={}), paths)
    pid = os.getppid()
    uid = os.getuid()
    owner = {"unknown_owner": None, "other_owner": uid + 1}.get(process_state, uid)
    parents = {pid: pid + 1} if process_state == "broken_chain" else {}
    monkeypatch.setattr(process_identity, "process_owner", lambda pid, proc=None: owner)
    monkeypatch.setattr(process_identity, "process_parent", lambda pid, proc=None: parents.get(pid))
    fields = {"message": "server/authorize"}
    if relayed:
        fields["relayed_for_pid"] = pid
    assert in_process_request(server, fields, pid=None if relayed else pid) == {
        "ok": False, "error": peers.UNVERIFIED_PROCESS, "code": messages.AUTHORIZATION_REFUSED,
    }


def test_server_pid_has_no_relay_authority(paths):
    server = Server(SimpleNamespace(store=None, streaming_messages={}), paths)
    assert in_process_request(server, {"message": "server/authorize"}) == {"ok": True}
    assert in_process_request(server, {
        "message": "server/authorize", "relayed_for_pid": os.getpid(),
    })["code"] == messages.AUTHORIZATION_REFUSED


@pytest.fixture
def exited_process_pid():
    with subprocess.Popen(["true"]) as process:
        assert process.wait(timeout=2) == 0
    return process.pid


def test_exited_direct_peer_is_refused(paths, exited_process_pid):
    server = Server(SimpleNamespace(store=None, streaming_messages={}), paths)
    reply = in_process_request(server, {"message": "server/authorize"},
                               pid=exited_process_pid)
    assert reply == {"ok": False, "error": peers.UNVERIFIED_PROCESS,
                     "code": messages.AUTHORIZATION_REFUSED}


def test_the_control_socket_refuses_an_exited_process_named_by_a_relay(
        server, paths, exited_process_pid):
    reply = request(paths.socket, {
        "protocol": version.PROTOCOL, "message": "server/authorize",
        "relayed_for_pid": exited_process_pid,
    }, timeout=2)
    assert reply == {"ok": False, "error": peers.UNVERIFIED_PROCESS,
                     "code": messages.AUTHORIZATION_REFUSED}


def test_the_control_socket_refuses_a_live_command_before_dispatch(server, paths):
    for fields in (
        {"message": "session/list"},
        {"message": "session/read", "session": "sample"},
        {"message": "session/list", "watch": True},
        {"message": "session/watch", "session": "sample"},
        {"message": "session/start", "title": "sample"},
        {"message": "session/send", "session": "sample", "id": "sample",
         "text": "sample", "source": "cli"},
        {"message": "job/list", "session": "sample"},
    ):
        reply = client_in_a_child(paths.socket, fields)
        assert reply == {"ok": False, "error": peers.COMMAND_REFUSED,
                         "code": messages.AUTHORIZATION_REFUSED}, fields
    assert server.runtime.sessions(None, None) == []


def test_startup_removes_the_retired_socket(paths):
    import socket
    import threading
    from server.main import build_runtime

    paths.make()
    socket_path = paths.socket.with_name("workflow.sock")
    with socket.socket(socket.AF_UNIX) as stale:
        stale.bind(str(socket_path))
    runtime = build_runtime(paths, model="scripted")
    server = Server(runtime, paths)
    ready = threading.Event()
    thread = threading.Thread(target=server.serve, args=(ready,), daemon=True)
    thread.start()
    try:
        assert ready.wait(3)
        assert paths.socket.is_socket()
        assert not socket_path.exists()
    finally:
        server.stop()
        thread.join(3)


def test_the_users_client_still_sends(server, paths):
    from dev.evalkit.scripted import ScriptedModel

    server.models["hi"] = ScriptedModel([{"content": "hello"}])
    reply = send("hi")
    assert reply["ok"] and reply["admitted"]
    assert server.runtime.wait(timeout=10)


def test_workspace_picker_is_only_for_the_users_client(server, paths, tmp_path):
    from client.connection import Connection

    listed = Connection(paths).call({"message": "workspace/list",
                                     "path": str(tmp_path)})
    assert listed["path"] == str(tmp_path)
    assert listed["drives"] == (os.listdrives() if sys.platform == "win32" else [])
    denied = client_in_a_child(paths.socket, {
        "message": "workspace/list", "path": str(tmp_path),
    })
    assert not denied["ok"]
    assert denied["code"] == messages.AUTHORIZATION_REFUSED


def test_first_token_is_shared_by_concurrent_readers(tmp_path):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    path = tmp_path / "app-token"
    start = threading.Barrier(50)
    shared = peers.AppToken(path)

    def read(index):
        token = peers.AppToken(path) if index % 2 else shared
        start.wait(timeout=10)
        if index % 3 == 0:
            assert token.make() == path
        value = token.current()
        assert token.matches(value)
        return value

    with ThreadPoolExecutor(max_workers=50) as workers:
        assert len(set(workers.map(read, range(50)))) == 1
    assert path.read_text().strip() == shared.current()
    assert path.stat().st_mode & 0o777 == 0o600


def test_unverified_peer_is_not_a_verified_command(monkeypatch):
    mine = peers.Peers()

    def refuse(pid):
        raise process_identity.PeerRefused("exited")

    monkeypatch.setattr(mine, "require_user", refuse)
    assert mine.is_zero_command(os.getpid() + 1) is False
