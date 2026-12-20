"""Storage: writer ownership and small repairs."""

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from apps.cli import main as zero
from helpers import Reader, run_bash
import settings
import components.shell.tool as bash_tool
from sessions import repair
from sessions.lock import Busy, SessionLock
from sessions.log import Log
from components.sandbox.sandbox import Unsandboxed

ROOT = Path(__file__).resolve().parents[3]


def test_receipt_sync_has_write_access_but_never_creates_or_truncates(tmp_path, monkeypatch):
    from operating_system import files

    target = tmp_path / "receipt"
    log = Log(target)
    with pytest.raises(FileNotFoundError):
        log.sync()
    target.write_bytes(b"already durable\n")
    real_sync = files.sync
    flushed = []

    def check_handle(fd):
        assert os.write(fd, b"") == 0
        real_sync(fd)
        flushed.append(fd)

    monkeypatch.setattr(files, "sync", check_handle)
    log.sync()
    assert len(flushed) == 1 and target.read_bytes() == b"already durable\n"


def test_two_locks_conflict_and_release_keeps_the_inode(tmp_path):
    path = tmp_path / "session.lock"
    first, second = SessionLock(path), SessionLock(path)
    first.acquire()
    inode = path.stat().st_ino
    try:
        assert first.held and not second.held
        with pytest.raises(Busy, match=f"pid {os.getpid()}"):
            second.acquire()
    finally:
        first.release()
    second.acquire()
    assert not first.held and second.held
    second.release()
    assert path.stat().st_ino == inode


def test_a_killed_holder_leaves_the_lock_free(tmp_path):
    path = tmp_path / "session.lock"
    code = (
        "import sys, time; from pathlib import Path; "
        "from sessions.lock import SessionLock; "
        "lock = SessionLock(Path(sys.argv[1])); lock.acquire(); "
        "print('held', flush=True); time.sleep(30)"
    )
    proc = subprocess.Popen(
        [sys.executable, "-B", "-c", code, str(path)],
        env={**os.environ, "PYTHONPATH": str(ROOT)},
        stdout=subprocess.PIPE, text=True,
    )
    lock = SessionLock(path)
    try:
        assert proc.stdout.readline().strip() == "held"
        with pytest.raises(Busy, match=f"pid {proc.pid}"):
            lock.acquire()
        proc.kill()
        proc.wait(timeout=5)
        lock.acquire()
        assert lock.held
    finally:
        lock.release()
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        proc.stdout.close()


def test_a_locked_log_refuses_writes_without_its_lock(tmp_path):
    lock = SessionLock(tmp_path / "session.lock")
    log = Log(tmp_path / "s.jsonl", lock=lock)
    with pytest.raises(RuntimeError, match="lock must be held"):
        log.append("user", text="no")
    lock.acquire()
    log.append("user", text="yes")
    lock.release()
    original = log.path.read_bytes()
    with pytest.raises(RuntimeError, match="lock must be held"):
        repair.record_failure(log, "m", "no")
    with pytest.raises(RuntimeError, match="lock must be held"):
        log.append_repair(b"refused")
    assert log.path.read_bytes() == original


def test_paths_include_private_locks_and_the_server_log(paths):
    paths.make()
    assert paths.locks == paths.state / "locks"
    assert paths.locks.stat().st_mode & 0o777 == 0o700
    assert paths.logs == paths.home / "logs"
    assert paths.server_log == paths.logs / "server.log"


def test_show_counts_time_across_restarts(paths):
    from server.store import Store

    paths.make()
    store = Store(paths.db)
    info = {"title": "q", "source": "cli", "model": "scripted",
            "mode": "workspace", "network": "on"}
    store.admit("m", "s", "user", "cli", {"text": "q"}, new_session=info)
    log = Log(paths.sessions / "s.jsonl")
    log.append("session")
    log.append("user", text="q", time="2026-10-27T12:00:00+00:00")
    log.append("note", kind="restarted", text="back")
    log.append(
        "turn_end", outcome="answered", answer="done", seconds=4,
        time="2026-10-27T12:00:24+00:00",
    )
    assert "done  (24 s in all, resumed once)" in zero.show(Reader(paths), "s")


def test_timeout_cuts_a_pipe_held_outside_the_group(tmp_path, monkeypatch):
    monkeypatch.setitem(settings.DEFAULTS, "command_foreground_seconds", 0.3)
    workspace = tmp_path / "workspace"
    started = time.monotonic()
    try:
        result = run_bash(
            "setsid sleep 30 & echo $! > escaped.pid; sleep 30",
            sandbox=Unsandboxed(workspace),
        )
        assert time.monotonic() - started < 3.8
        assert result.text.startswith("Timed out")
        assert bash_tool.CUT_OUTPUT.strip() in result.text
    finally:
        pid_file = workspace / "escaped.pid"
        if pid_file.exists():
            try:
                os.kill(int(pid_file.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass


def test_a_logs_last_record_is_read_from_its_end(tmp_path):
    from sessions import log as session_log

    log = Log(tmp_path / "s.jsonl")
    assert log.last_record() is None
    log.append("user", text="x" * 10)
    log.append("note", text="y" * (3 * session_log.TAIL_BYTES))
    assert log.last_record().seq == 2
    log.append("note", text="z")
    # A half line at the end, as a crash mid-write leaves it, isn't one
    with open(log.path, "ab") as stream:
        stream.write(b'{"seq": 4, "ty')
    assert log.last_record().seq == 3
