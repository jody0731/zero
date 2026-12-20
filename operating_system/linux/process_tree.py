"""Isolate a background process group by its Linux start time."""

import os
from pathlib import Path

from operating_system.posix_process_tree import (
    KILL_GRACE_SECONDS, group_alive, kill_leftover, read_chunks, stop_group, wait_leader,
)


def pid_start(pid):
    """When the process with this pid started (/proc's field 22, in clock
    ticks since boot), or None if there is none."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    # The command name, field 2, is in brackets and may hold spaces
    return stat.rsplit(")", 1)[1].split()[19]


def has_children(pgid):
    """Whether any non-zombie process other than `pgid` belongs to process group `pgid`."""
    if not isinstance(pgid, int) or pgid <= 0:
        return False
    try:
        proc_entries = os.scandir("/proc")
    except OSError:
        return False
    with proc_entries:
        for entry in proc_entries:
            name = entry.name
            if not name.isdigit():
                continue
            pid = int(name)
            if pid == pgid:
                continue
            try:
                stat_text = Path(entry.path, "stat").read_text(
                    encoding="utf-8", errors="replace",
                )
            except OSError:
                continue
            rparen = stat_text.rfind(")")
            if rparen < 0:
                continue
            fields = stat_text[rparen + 2:].split()
            if len(fields) < 3:
                continue
            state = fields[0]
            try:
                pgrp = int(fields[2])
            except ValueError:
                continue
            if pgrp == pgid and state not in ("Z", "X", "x"):
                return True
    return False


def exited(pid):
    try:
        return os.waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT | os.WNOHANG) is not None
    except ChildProcessError:
        return True
