"""Real client and server processes, with all state under a temporary ZERO
home and HOME."""

import json
import os
import queue
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from apps.cli import commands, main as zero
from client.connection import Connection, request
from helpers import in_process_server
from protocol import version
from server.store import Store
from sessions.log import Log
from test_control import wait_for

ROOT = Path(__file__).resolve().parents[3]
SERVE_SCRIPTED = Path(__file__).parents[1] / "serve_scripted.py"


def test_cli_watch_reconnects_mid_draft_then_stops_continues_and_answers(
    paths, tmp_path, capsys, monkeypatch,
):
    first, tail = "🐈 First", " second"
    script = [
        {"raw_content": [first, tail], "stall_after": 2},
        {"tools": [("ask", {"question": "Which colour?"})]},
        {"content": "Blue confirmed."},
    ]
    (paths.home / "models.toml").write_text(
        '[ollama]\napi = "chat_completions"\ncontext_window = 131072\n'
    )
    release = threading.Event()
    events = queue.SimpleQueue()

    def cli(*args, status=0):
        found = zero.main(["session", *args, "--json"], systemd=False)
        captured = capsys.readouterr()
        assert found == status, captured
        return json.loads(captured.out)

    with in_process_server(paths, script, monkeypatch) as server:
        runtime = server.runtime
        publish = runtime.draft

        def paced(session, step, draft):
            publish(session, step, draft)
            if draft.content_length == len(first):
                assert release.wait(10)

        monkeypatch.setattr(runtime, "draft", paced)
        sid = cli("send", "Stream a reply", "--mode", "workspace", "--cd", str(tmp_path),
                  "--no-wait")["session"]
        connection = Connection(paths)
        watch = ["session", "watch", sid, "--until-settled", "--json"]
        seen = []

        def detach(line):
            event = json.loads(line)
            seen.append(event)
            if event.get("draft", {}).get("text") == first:
                raise KeyboardInterrupt

        def next_event(field):
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                event = json.loads(events.get(timeout=max(0, deadline - time.monotonic())))
                assert "record" not in event or event["record"]["seq"] > after
                if field in event:
                    return event[field]
            pytest.fail(f"watch did not emit {field}")

        with ThreadPoolExecutor(max_workers=1) as worker:
            try:
                left = worker.submit(commands.run, watch, connection, detach)
                assert left.result(timeout=6) == 0
                assert seen[-1]["draft"]["text"] == first
                after = max(event["record"]["seq"] for event in seen if "record" in event)
                resumed = worker.submit(commands.run, [*watch, "--after", str(after)],
                                        connection, events.put)
                assert next_event("draft")["text"] == first
                release.set()
                delta = next_event("draft_delta")
                assert (delta["offset"], delta["delta"]) == (len(first), tail)
                assert cli("stop", sid)["stopped"]
                assert resumed.result(timeout=6) == 0
                records = [json.loads(events.get_nowait()) for _ in range(events.qsize())]
                assert any(
                    event.get("record", {}).get("entry", {}).get("fields", {}).get("outcome")
                    == "interrupted" for event in records
                )
                continued = cli("continue", sid, status=2)
                assert continued["ask"]["kind"] == "question"
                answered = cli("send", "Blue", "--session", sid,
                               "--reply-to", continued["ask"]["id"])
                assert answered["outcome"] == "answered"
                assert answered["answer"] == "Blue confirmed."
            finally:
                release.set()
                runtime.close_watchers("stopped")


@pytest.mark.parametrize("script, expected, status", [
    ([{"content": "scripted answer"}], "scripted answer", 0),
    ([], "crashed", 1),
])
def test_piped_client_starts_detached_and_another_client_sees_the_records(
    paths, tmp_path, script, expected, status
):
    config = tmp_path / "model.json"
    gate = tmp_path / "release"
    config.write_text(json.dumps({
        "workspace": str(tmp_path / "workspace"), "script": script,
        "wait_for": str(gate),
    }))
    command = [sys.executable, str(SERVE_SCRIPTED), str(config)]
    code = (
        "import sys; from apps.cli import main as zero; "
        f"status = zero.main(['-p', 'hello'], start_command={command!r}, "
        "systemd=False); "
        "assert 'prompt_toolkit' not in sys.modules; sys.exit(status)"
    )
    env = {**os.environ, "PYTHONPATH": str(ROOT), "PYTHONUNBUFFERED": "1"}
    client = subprocess.Popen(
        [sys.executable, "-B", "-c", code], env=env, cwd=tmp_path,
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True,
    )
    watcher = None
    server_pid = None
    reader = None
    try:
        wait_for(paths.socket.exists, timeout=10)
        server_pid = request(paths.socket, {
            "message": "server/hello", "protocol": version.PROTOCOL,
        })["pid"]
        wait_for(lambda: paths.db.exists() and Store(paths.db).sessions())
        sid = Store(paths.db).sessions()[0]["id"]
        wait_for(lambda: len(Log(paths.sessions / f"{sid}.jsonl").records()) >= 2)
        # Another client follows the same session over the socket, as the
        # CLI's screen does, and prints what it renders
        follow = (
            "import sys; from client.connection import Connection; "
            "from client.render import Renderer; from paths import Paths; "
            "r = Renderer('other'); "
            f"w = Connection(Paths()).watch({sid!r}); "
            "[print(line, flush=True) for e in w for line in r.event(e)]"
        )
        watcher = subprocess.Popen(
            [sys.executable, "-B", "-c", follow], env=env,
            cwd=tmp_path, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True,
        )
        lines = queue.Queue()

        def read():
            for line in watcher.stdout:
                lines.put(line)

        reader = threading.Thread(target=read)
        reader.start()
        seen = []
        deadline = time.monotonic() + 10
        while not any("> hello" in line for line in seen):
            seen.append(lines.get(timeout=max(0, deadline - time.monotonic())))
        gate.touch()
        stdout, stderr = client.communicate(timeout=15)
        assert client.returncode == status, stderr
        assert expected in stdout
        assert "Started ZERO's server as a detached process" in stderr
        check = subprocess.run(
            [sys.executable, "-B", str(ROOT / "apps/cli/main.py"), "server", "status"],
            env=env,
            cwd=tmp_path, capture_output=True, text=True, timeout=10,
        )
        assert check.returncode == 0 and f"pid {server_pid}" in check.stdout
        deadline = time.monotonic() + 5
        while not any(expected in line for line in seen):
            seen.append(lines.get(timeout=max(0, deadline - time.monotonic())))
        records = Log(paths.sessions / f"{sid}.jsonl").records()
        assert records[-1].entry.get("outcome") == (
            "answered" if status == 0 else "crashed"
        )
        assert paths.server_log.exists()
    finally:
        gate.touch()
        if client.poll() is None:
            client.kill()
            client.communicate(timeout=5)
        if server_pid is None and paths.socket.exists():
            server_pid = request(paths.socket, {
                "message": "server/hello", "protocol": version.PROTOCOL,
            })["pid"]
        if server_pid is not None:
            try:
                os.kill(server_pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            wait_for(lambda: not paths.socket.exists(), timeout=15)
        if watcher is not None:
            try:
                watcher.wait(timeout=5)
            except subprocess.TimeoutExpired:
                watcher.kill()
                watcher.wait(timeout=5)
            watcher.stdout.close()
            watcher.stderr.close()
        if reader is not None:
            reader.join(5)
            assert not reader.is_alive()


def test_install_and_uninstall_as_processes_use_only_temp_home_and_no_systemctl(
    paths, tmp_path
):
    # A systemctl first on the PATH records any call; nothing should make one
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    calls = tmp_path / "systemctl.jsonl"
    fake = fake_bin / "systemctl"
    fake.write_text(
        f"#!{sys.executable}\nimport json, sys\n"
        f"with open({str(calls)!r}, 'a') as stream:\n"
        "    stream.write(json.dumps(sys.argv[1:]) + '\\n')\n"
    )
    fake.chmod(0o755)
    env = {**os.environ, "PATH": str(fake_bin) + os.pathsep + os.environ["PATH"]}
    from dev.engine_fixture import runnable

    env.update(HOME=str(tmp_path / "home"), XDG_DATA_HOME=str(tmp_path / "data"))
    command = [str(runnable(tmp_path / "engine") / "bin/zero")]
    installed = subprocess.run(
        [*command, "install"], env=env, cwd=tmp_path, capture_output=True,
        text=True, timeout=15,
    )
    assert installed.returncode == 0, installed.stderr
    launcher = tmp_path / "home/.local/bin/zero"
    assert launcher.exists()
    assert launcher.stat().st_mode & 0o777 == 0o755
    # Something that needs no server: the launcher only has to reach the CLI
    forwarded = subprocess.run(
        [str(launcher), "--help"], env=env, cwd=tmp_path, capture_output=True,
        text=True, timeout=10,
    )
    assert forwarded.returncode == 0 and "usage: zero" in forwarded.stdout
    removed = subprocess.run(
        [str(launcher), "uninstall"], env=env, cwd=tmp_path, capture_output=True,
        text=True, timeout=15,
    )
    assert removed.returncode == 0, removed.stderr
    assert not launcher.exists()
    assert not calls.exists()
