"""Darwin peer lifetime pinning through libproc and EVFILT_PROC."""

import ctypes as c
import errno
import os
import select

from operating_system.contracts import PeerIdentity
from operating_system.shared_identity import (
    COMMAND_REFUSED, SUBREAPER_ENV, UNIT_ENV, UNVERIFIED_PROCESS, CommandRefused, PeerRefused,
    resolve_live_server_target, verify_peer_outside_server,
)


PROC_PIDTBSDINFO = 3


class BSDInfo(c.Structure):
    _fields_ = [
        ("flags", c.c_uint32), ("status", c.c_uint32), ("exit_status", c.c_uint32),
        ("pid", c.c_uint32), ("parent", c.c_uint32), ("uid", c.c_uint32),
        ("gid", c.c_uint32), ("real_uid", c.c_uint32), ("real_gid", c.c_uint32),
        ("saved_uid", c.c_uint32), ("saved_gid", c.c_uint32), ("reserved", c.c_uint32),
        ("command", c.c_char * 16), ("name", c.c_char * 32),
        ("open_files", c.c_uint32), ("group", c.c_uint32), ("jobs", c.c_uint32),
        ("terminal", c.c_uint32), ("foreground", c.c_uint32), ("nice", c.c_int32),
        ("pbi_start_tvsec", c.c_uint64), ("pbi_start_tvusec", c.c_uint64),
    ]


proc_pidinfo = c.CDLL("/usr/lib/libproc.dylib", use_errno=True).proc_pidinfo
proc_pidinfo.argtypes = [c.c_int, c.c_int, c.c_uint64, c.c_void_p, c.c_int]
proc_pidinfo.restype = c.c_int


def process(pid):
    info = BSDInfo()
    if (not 0 < pid < (1 << 31)
            or proc_pidinfo(pid, PROC_PIDTBSDINFO, 0, c.byref(info), c.sizeof(info)) != c.sizeof(info)
            or info.pid != pid):
        raise ProcessLookupError(errno.ESRCH, f"Cannot verify process {pid}.")
    return info


def identity(pid):
    info = process(pid)
    return PeerIdentity(pid, info.uid, info.pbi_start_tvsec * 1_000_000 + info.pbi_start_tvusec)


def process_owner(pid):
    return process(pid).uid


def process_parent(pid):
    return process(pid).parent


def in_command_tree(pid, server):
    seen = set()
    while pid != 1:
        if pid == server:
            return True
        if pid in seen or pid <= 0:
            raise PeerRefused(UNVERIFIED_PROCESS)
        seen.add(pid)
        pid = process_parent(pid)
    return False


class ProcessTarget:
    def __init__(self, pid):
        self.pid = pid
        self.identity = identity(pid)
        self.queue = select.kqueue()
        try:
            event = select.kevent(pid, filter=select.KQ_FILTER_PROC,
                                   flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
                                   fflags=select.KQ_NOTE_EXIT)
            self.queue.control([event], 0, 0)
            if self.identity != identity(pid):
                raise ProcessLookupError(pid)
        except BaseException:
            self.close()
            raise
        self.exited = False

    def wait_exited(self, timeout):
        self.exited = self.exited or bool(self.queue.control(None, 1, timeout))
        return self.exited

    def send_signal(self, signum):
        if self.wait_exited(0) or self.identity != identity(self.pid):
            raise ProcessLookupError(self.pid)
        os.kill(self.pid, signum)

    def close(self):
        self.queue.close()


uses_cgroups = False


def pin(pid):
    target = ProcessTarget(pid)
    if target.identity.owner != os.getuid():
        target.close()
        raise PeerRefused(UNVERIFIED_PROCESS)
    return target
