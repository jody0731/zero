"""Non-reaping observation protects process-group identity through the final signal."""

import asyncio
import os
import selectors
import signal
import subprocess
import time

from operating_system import native


KILL_GRACE_SECONDS = 1.0


def read_chunks(proc, interval):
    with selectors.DefaultSelector() as selector:
        selector.register(proc.stdout, selectors.EVENT_READ)
        while True:
            if not selector.select(interval()):
                continue
            data = os.read(proc.stdout.fileno(), 65536)
            if not data:
                return
            yield data


def wait_leader(proc, interval):
    while proc.returncode is None:
        pause = interval()
        try:
            if os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG) is not None:
                break
        except ChildProcessError:
            break
        time.sleep(min(0.05, pause))


def kill_leftover(row):
    """Kill a lost job's process group, but only if its pid is still that job."""
    if row["pid_start"] is None or native("process_tree").pid_start(row["pid"]) != row["pid_start"]:
        return False
    try:
        if os.getpgid(row["pid"]) != row["pid"]:
            return False
        os.killpg(row["pid"], signal.SIGKILL)
    except OSError:
        return False
    return True


def group_alive(pgid):
    """Whether any process still belongs to process group `pgid`."""
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _leader_exited_without_reap(proc):
    """True when `proc` has exited, checking via non-reaping waitid when possible."""
    if proc.returncode is not None:
        return True
    return native("process_tree").exited(proc.pid)


def _reap_leader(proc, *, timeout=1.0):
    """Reap `proc` once every non-leader member of its process group has exited."""
    if proc.returncode is not None:
        return
    try:
        proc.wait(timeout=timeout)
        return
    except subprocess.TimeoutExpired:
        proc.poll()


def stopping(proc):
    """End a command's whole process group: SIGTERM, a short grace, then SIGKILL.

    The grace lets commands clean up (temp files, locks), as Codex and DSH do.
    Handles groups whose leader already exited while children remain alive,
    keeping the leader PID pinned un-reaped through SIGKILL so PGID cannot reuse.
    """
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        _reap_leader(proc, timeout=0.2)
        return
    deadline = time.monotonic() + KILL_GRACE_SECONDS
    while time.monotonic() < deadline:
        if _leader_exited_without_reap(proc) and not native("process_tree").has_children(proc.pid):
            _reap_leader(proc, timeout=0.2)
            return
        if not group_alive(proc.pid):
            _reap_leader(proc, timeout=0.2)
            return
        yield min(0.05, max(0.0, deadline - time.monotonic()))
    # Children may outlive bash itself, so kill whatever is left in the group.
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    kill_deadline = time.monotonic() + 1.0
    while time.monotonic() < kill_deadline and native("process_tree").has_children(proc.pid):
        yield 0.02
    if not native("process_tree").has_children(proc.pid):
        _reap_leader(proc, timeout=1.0)


def stop_group(proc):
    for pause in stopping(proc):
        time.sleep(pause)


async def stop_async(proc):
    try:
        for pause in stopping(proc):
            await asyncio.sleep(pause)
    finally:
        if proc.returncode is None:
            stop_group(proc)
