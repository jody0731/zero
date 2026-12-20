"""Verify that the current login can enter a fresh Seatbelt sandbox."""

import ctypes
import os
from pathlib import Path
import platform
import subprocess

from operating_system.contracts import HostProfile, MODES, MountPlan, SandboxCapabilities
from operating_system.macos.sandbox import EXECUTABLE, profile


def outer_sandbox():
    try:
        check = ctypes.CDLL("/usr/lib/libsandbox.dylib").sandbox_check
    except (AttributeError, OSError):
        return None
    check.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int)
    check.restype = ctypes.c_int
    return check(os.getpid(), None, 0) == 1


def trial(network):
    plan = MountPlan(Path.cwd(), None, (), (), (), (), network)
    try:
        check = subprocess.run(
            [EXECUTABLE, "-p", profile(plan), "/usr/bin/true"],
            capture_output=True, stdin=subprocess.DEVNULL, timeout=5, text=True, errors="replace",
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return str(error)
    if check.returncode:
        return check.stderr.strip() or f"sandbox-exec exited with {check.returncode}."
    return ""


def probe():
    if outer_sandbox():
        problem = "An outer Seatbelt sandbox prevents starting an independent command sandbox."
    else:
        problem = trial("on")
    offline = problem or trial("off")
    return HostProfile(
        f"macOS {platform.mac_ver()[0]}", "bash",
        SandboxCapabilities("Seatbelt", () if problem else MODES, not offline, problem, offline),
    )
