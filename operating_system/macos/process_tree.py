"""Observe the child's exit before reaping it or stopping the remaining group."""

import ctypes as c

from operating_system.macos.process_identity import ProcessTarget, identity, process
from operating_system.posix_process_tree import (
    KILL_GRACE_SECONDS, group_alive, kill_leftover, read_chunks, stop_group,
)


PROC_PGRP_ONLY = 2
ZOMBIE = 5
list_processes = c.CDLL("/usr/lib/libproc.dylib", use_errno=True).proc_listpids
list_processes.argtypes = [c.c_uint32, c.c_uint32, c.c_void_p, c.c_int]
list_processes.restype = c.c_int


def pid_start(pid):
    try:
        return str(identity(pid).started_at)
    except ProcessLookupError:
        return None


def has_children(pgid):
    count = 64
    while True:
        pids = (c.c_int * count)()
        length = list_processes(PROC_PGRP_ONLY, pgid, pids, c.sizeof(pids))
        if length < c.sizeof(pids):
            break
        count *= 2
    for pid in pids[:max(0, length) // c.sizeof(c.c_int)]:
        try:
            info = process(pid)
        except ProcessLookupError:
            continue
        if pid != pgid and info.group == pgid and info.status != ZOMBIE:
            return True
    return False


def exited(pid):
    try:
        return process(pid).status == ZOMBIE
    except ProcessLookupError:
        return True


def wait_leader(proc, interval):
    if proc.returncode is not None or exited(proc.pid):
        return
    try:
        target = ProcessTarget(proc.pid)
    except ProcessLookupError:
        return
    try:
        while not target.wait_exited(interval()):
            pass
    finally:
        target.close()
