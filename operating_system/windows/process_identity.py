"""Process creation times and membership in this server's live Job Objects."""

import ctypes as c
from ctypes import wintypes as w
import threading

from operating_system.contracts import PeerIdentity
from operating_system.shared_identity import (
    COMMAND_REFUSED, SUBREAPER_ENV, UNIT_ENV, UNVERIFIED_PROCESS, CommandRefused, PeerRefused,
    resolve_live_server_target, verify_peer_outside_server,
)
from operating_system.windows import api


SYNCHRONIZE, QUERY, TERMINATE = 0x100000, 0x1000, 1
get_times = api.function(api.kernel, "GetProcessTimes", w.BOOL, w.HANDLE, *([api.POINTER] * 4))
is_in_job = api.function(api.kernel, "IsProcessInJob", w.BOOL, w.HANDLE, w.HANDLE, api.POINTER)
terminate = api.function(api.kernel, "TerminateProcess", w.BOOL, w.HANDLE, w.UINT)
_jobs = set()
_job_lock = threading.RLock()


def register_job(job):
    with _job_lock:
        _jobs.add(job)


def forget_job(job):
    with _job_lock:
        _jobs.discard(job)


def from_handle(pid, handle):
    start, end, kernel, user = (c.c_uint64() for _ in range(4))
    api.checked(get_times(handle, c.byref(start), c.byref(end), c.byref(kernel), c.byref(user)))
    if end.value or api.wait_for(handle, 0) != 258:
        raise ProcessLookupError(pid)
    return PeerIdentity(pid, api.process_user(handle), start.value)


def identity(pid):
    if not 0 < pid < 1 << 32:
        raise ProcessLookupError(pid)
    handle = api.handle(api.open_process(QUERY | SYNCHRONIZE, False, pid))
    try:
        return from_handle(pid, handle)
    finally:
        api.close_handle(handle)


def in_command_tree(pid, server):
    handle = api.handle(api.open_process(QUERY, False, pid))
    try:
        with _job_lock:
            for job in _jobs:
                result = w.BOOL()
                api.checked(is_in_job(handle, job, c.byref(result)))
                if result.value:
                    return True
        return False
    finally:
        api.close_handle(handle)


class ProcessTarget:
    def __init__(self, pid):
        self.pid = pid
        self.handle = api.handle(api.open_process(SYNCHRONIZE | QUERY | TERMINATE, False, pid))
        try:
            self.identity = from_handle(pid, self.handle)
        except BaseException:
            self.close()
            raise

    def send_signal(self, signum):
        if self.wait_exited(0):
            raise ProcessLookupError(self.pid)
        api.checked(terminate(self.handle, 128 + signum))

    def wait_exited(self, timeout):
        result = api.wait_for(self.handle, int(timeout * 1000))
        if result not in (0, 258):
            raise c.WinError(c.get_last_error())
        return result == 0

    def close(self):
        api.close_handle(self.handle)


uses_cgroups = False


def pin(pid):
    target = ProcessTarget(pid)
    if target.identity.owner != api.user_sid():
        target.close()
        raise PeerRefused(UNVERIFIED_PROCESS)
    return target
