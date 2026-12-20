"""Exercise the command through the OS entrypoint, including the stdio transport."""

import json
import os
from pathlib import Path
import subprocess
import sys

import operating_system


def command():
    if operating_system.SYSTEM == "linux":
        root = Path(operating_system.__file__).parents[1]
        return [sys.executable, "-I", str(root / "apps/cli/main.py")]
    path = Path(os.environ["ZERO_NATIVE_DIR"]) / (
        "zero.exe" if operating_system.SYSTEM == "windows" else "zero"
    )
    assert path.is_file()
    if operating_system.SYSTEM == "windows":
        assert path.read_bytes()[:2] == b"MZ"
    return [str(path)]


def invoke(*args, cwd, data=None):
    result = subprocess.run([*command(), *args], capture_output=True, text=True, cwd=cwd,
                            input=data, encoding="utf-8", timeout=30)
    assert result.returncode == 0, result.stderr + result.stdout
    return result.stdout


def test_native_version(tmp_path):
    version = invoke("--version", cwd=tmp_path)
    from paths import changelog_version
    assert version.strip() == "zero " + changelog_version()


def stdio(tmp_path, *requests):
    messages = [
        {"method": "initialize", "id": 1, "params": {"protocolVersion": "2025-11-25",
         "clientInfo": {"name": "Native CI", "version": "1"}, "capabilities": {}}},
        {"method": "notifications/initialized"},
        *requests,
    ]
    wire = "".join(json.dumps({"jsonrpc": "2.0", **event}) + "\n" for event in messages)
    data = invoke("mcp", "serve", cwd=tmp_path, data=wire)
    replies = [json.loads(line) for line in data.splitlines()]
    assert [reply["id"] for reply in replies] == [1, *(call["id"] for call in requests)]
    assert replies[0]["result"]["protocolVersion"] == "2025-11-25"
    assert replies[0]["result"]["serverInfo"]["name"] == "zero"
    return replies[1:]


def test_native_stdio(tmp_path):
    assert stdio(tmp_path, {"id": 2, "method": "ping"})[0]["result"] == {}


def test_first_turn_sync_and_tool_result(tmp_path):
    from client.connection import Connection
    from dev.installed.survivors import Work, first_turn
    from dev.tests.model.fake_server import FakeServer
    from operating_system import process_identity
    from paths import Paths

    paths = Paths()
    with FakeServer(answer_model=Work().answer, windows={"small": 131072}) as fake:
        (paths.home / "models.toml").write_text(
            f'[trial]\nurl = "{fake.url}"\ncontext_window = 131072\napi = "chat_completions"\n',
            encoding="utf-8")
        (paths.home / "config.toml").write_text(
            'model = "trial/small"\nmode = "full"\nnetwork = "on"\nauto_check_updates = false\n',
            encoding="utf-8")
        started = json.loads(invoke("server", "start", "--json", cwd=tmp_path))
        process = process_identity.pin(started["pid"])
        try:
            try:
                first_turn(Connection(paths), tmp_path)
            finally:
                invoke("server", "stop", "--json", cwd=tmp_path)
                assert process.wait_exited(15)
        finally:
            process.close()


def test_real_daemon_and_offline_verification(tmp_path, monkeypatch):
    from unittest.mock import Mock, patch
    from apps.http_door.door import Door
    from client import transport
    from operating_system import door, process_identity
    from paths import Paths
    from protocol.version import PROTOCOL

    directory = tmp_path / "zero Ω"
    monkeypatch.setenv("ZERO_HOME", str(directory))
    started = json.loads(invoke("server", "start", "--json", cwd=tmp_path))
    assert started["ok"] and started["protocol"] == PROTOCOL
    process = process_identity.pin(started["pid"])
    try:
        try:
            # The user closes a tab before its request finishes. The server
            # must survive sending the reply, even with the embedded launcher.
            for _ in range(3):
                with door.connect(Paths(directory).socket, 5) as leaving:
                    leaving.sendall(b'{"message":"server/hello"')
            running = json.loads(invoke("server", "status", "--json", cwd=tmp_path))
            assert running["pid"] == process.pid
            report = json.loads(invoke("status", "--json", cwd=tmp_path))
            assert [row["id"] for row in report["core"]] == ["reasoning", "shell"]
            assert report["core"][1]["state"] == "live", report
            assert operating_system.InteractiveTerminal.available(verify=True)
            text = invoke("status", cwd=tmp_path)
            assert "CORE" in text and "EXTENSIONS" in text and "→ System Health [shell]" in text
            ensure = Mock(side_effect=AssertionError("a live relay relaunched the server"))
            with Door(Paths(directory), 0, ensure=ensure) as relay:
                with patch.object(transport, "connect", wraps=transport.connect) as opened:
                    for _ in range(6):
                        relay.authorize()
                        result = relay.connection().call({"message": "server/hello"})
                        assert result["pid"] == process.pid and "keep_alive" not in result
                    assert opened.call_count == 1
                    idle, = relay.pool.sockets
            assert idle.fileno() == -1
            assert json.loads(invoke("session", "list", "--json", cwd=tmp_path))["sessions"] == []
        finally:
            stopped = json.loads(invoke("server", "stop", "--json", cwd=tmp_path))
            assert stopped["stopping"] and process.wait_exited(15)
    finally:
        process.close()
    assert (directory / "format.json").is_file()
    output = invoke("doctor", "--verify", "--home", str(directory), cwd=tmp_path)
    assert output.strip()


def test_portable_home_snapshot_with_live_wal(tmp_path, monkeypatch):
    import sqlite3
    from contextlib import closing
    import paths

    monkeypatch.delattr(os, "pread", raising=False)
    path = tmp_path / "state.sqlite"
    with closing(sqlite3.connect(path)) as live:
        assert live.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        live.execute("CREATE TABLE edits(note TEXT)")
        live.execute("INSERT INTO edits VALUES ('æ東京')")
        live.commit()
        wal = path.with_name("state.sqlite-wal")
        before = wal.read_bytes()
        with paths.readonly_database(path) as snapshot:
            assert snapshot.execute("SELECT * FROM edits").fetchall() == [("æ東京",)]
        assert before and wal.read_bytes() == before


def test_native_root_works_as_default_but_never_as_a_project_or_write_pin(tmp_path):
    import pytest
    import paths
    from components.projects.store import canonical_project_root
    from components.subagents.confinement import _clip_to_workspace
    from components.sandbox.manifest import _intersect_with_workspace
    from server.services import Refused
    from server.session_actions import confined_settings

    root = Path(paths.default_workspace())
    assert root.is_absolute() and root.is_dir() and root == root.parent
    with pytest.raises(ValueError, match="filesystem root"):
        canonical_project_root(str(root))
    with pytest.raises(Refused, match="filesystem root"):
        confined_settings("scripted", "default", "workspace", str(root), "workspace-only")
    assert not _clip_to_workspace([tmp_path], root)
    assert not _intersect_with_workspace([root], tmp_path)


def test_stdio_environment_preserves_arguments_bytes_and_exit(tmp_path):
    from components.mcp_servers.connections import _INNER_ENV_LOADER
    from paths import own_python

    args = ["a b", "Δ", "an 'apostrophe'", "trailing \\", "inside \"quotes\""]
    program = ("import json, os, sys; "
               "print(json.dumps([*sys.argv[1:], os.environ['LABEL'], input()])); "
               "sys.exit(19)")
    data = json.dumps({"params": {"env": {"LABEL": "X Ω"}}}) + "\nhello\n"
    child = subprocess.run([*own_python(), "-c", _INNER_ENV_LOADER, *own_python(),
                            "-c", program, *args], input=data.encode(),
                           cwd=tmp_path, capture_output=True, timeout=8)
    assert child.returncode == 19, child.stderr
    assert json.loads(child.stdout) == [*args, "X Ω", "hello"]
