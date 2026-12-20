"""Identify live shell and foreground processes in the controlling session."""

import ctypes as c
import os

from operating_system import posix_interactive_terminal


PROC_PGRP_ONLY = 2
proc_listpidspath = c.CDLL("/usr/lib/libproc.dylib", use_errno=True).proc_listpidspath
proc_listpidspath.argtypes = [c.c_uint32, c.c_uint32, c.c_char_p, c.c_uint32, c.c_void_p, c.c_int]
proc_listpidspath.restype = c.c_int


def holds_terminal(group, terminal):
    # One holder in this job is sufficient to identify the whole pipeline.
    pid = c.c_int()
    return proc_listpidspath(PROC_PGRP_ONLY, group, os.fsencode(terminal), 0,
                             c.byref(pid), c.sizeof(pid)) == c.sizeof(pid)


class InteractiveTerminal(posix_interactive_terminal.InteractiveTerminal):
    @staticmethod
    def attached(session, groups, *, terminal=None):
        import psutil

        live = set()
        for pid in psutil.pids():
            try:
                group = os.getpgid(pid)
                if group in live or (group not in groups and terminal is None):
                    continue
                if os.getsid(pid) != session or psutil.Process(pid).status() == psutil.STATUS_ZOMBIE:
                    continue
                if group in groups or holds_terminal(group, terminal) or holds_terminal(group, "/dev/tty"):
                    live.add(group)
            except (OSError, psutil.Error):
                continue
        return live
