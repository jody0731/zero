"""SIGKILL a real server during a real sandboxed command, then resume it."""

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from core import entries, replay, timeline

from helpers import assert_history_valid

from client.connection import request
from sessions.log import Log
from server.store import Store

SERVE_SCRIPTED = Path(__file__).parents[1] / "serve_scripted.py"


def wait_for(check, process, timeout=15):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = check()
        if result:
            return result
        assert process.poll() is None, "the server exited before the check passed"
        time.sleep(0.05)
    raise AssertionError("the server did not reach the expected state before timeout")


def process_table():
    rows = {}
    for path in Path("/proc").glob("[0-9]*/stat"):
        try:
            text = path.read_text()
            tail = text[text.rindex(")") + 2:].split()
            name = text[text.index("(") + 1:text.rindex(")")]
            rows[int(path.parent.name)] = (int(tail[1]), tail[0], name, tail[19])
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue
    return rows


def sleeping_children(pid):
    table = process_table()
    family = {pid}
    while True:
        children = {p for p, row in table.items() if row[0] in family}
        if children <= family:
            break
        family |= children
    return {p: table[p][3] for p in family if p in table and table[p][2] == "sleep"}


def still_running(children):
    table = process_table()
    return {p for p, start in children.items()
            if p in table and table[p][1] != "Z" and table[p][3] == start}


def test_sigkill_during_command_resumes_and_kills_the_sleeping_command(paths, tmp_path):
    workspace = tmp_path / "workspace"
    marker = workspace / "started"
    config = tmp_path / "model.json"
    output = tmp_path / "server-output.txt"
    config.write_text(json.dumps({
        "workspace": str(workspace),
        "script": [{"tools": [["run_command", {
            "command": "printf ready > started; sleep 300"
        }]]}],
    }))
    processes = []
    sleepers = {}
    env = {**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONDONTWRITEBYTECODE": "1"}
    with output.open("w+") as log_output:
        try:
            first = subprocess.Popen(
                [sys.executable, str(SERVE_SCRIPTED), str(config)],
                env=env, cwd=tmp_path, stdout=log_output, stderr=subprocess.STDOUT)
            processes.append(first)
            wait_for(lambda: paths.socket.exists(), first)
            from protocol import version
            # A live hello avoids racing a socket left over from the first process
            hello = request(paths.socket, {
                "message": "server/hello", "protocol": version.PROTOCOL,
            })
            assert hello["pid"] == first.pid
            ack = request(paths.socket, {
                "message": "session/send", "protocol": version.PROTOCOL,
                "id": "kill-test",
                "text": "complete the task", "source": "cli",
            })
            assert ack["ok"]
            sid = ack["session"]
            wait_for(marker.exists, first)
            assert marker.read_text() == "ready"
            sleepers = wait_for(lambda: sleeping_children(first.pid), first)
            first.send_signal(signal.SIGKILL)
            assert first.wait(timeout=10) == -signal.SIGKILL
            config.write_text(json.dumps({
                "workspace": str(workspace), "script": [{"content": "resumed answer"}]
            }))
            second = subprocess.Popen(
                [sys.executable, str(SERVE_SCRIPTED), str(config)],
                env=env, cwd=tmp_path, stdout=log_output, stderr=subprocess.STDOUT)
            processes.append(second)
            store = Store(paths.db)
            wait_for(lambda: store.rows(sid)[0]["status"] == "done", second)
            records = Log(paths.sessions / f"{sid}.jsonl").records()
            assert records[-1].entry.get("outcome") == "answered"
            assert records[-1].entry.get("answer") == "resumed answer"
            assert records[-1].entry.get("inbox") == "kill-test"
            unknown = [r for r in records if r.entry.get("closed") == "unknown"]
            [interrupted] = unknown
            assert interrupted.entry.get("result") == replay.UNKNOWN
            assert any(
                entries.has(r.entry, "note") and r.entry.get("kind") == "restarted"
                for r in records
            )
            assert store.rows(sid)[0]["resume_count"] == 1
            assert store.session(sid)["state"] == "idle"
            assert len(timeline.turns(records)) == 1
            assert_history_valid(replay.replay(records))
            wait_for(lambda: not still_running(sleepers), second)
        finally:
            for process in processes:
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=10)
            for pid in still_running(sleepers):
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
