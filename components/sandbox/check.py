"""Whether the sandbox can start on this machine, checked by starting it (design
rule 8): `zero doctor` asks at install and on demand, and a sandboxed command
that bwrap itself fails to start asks again (shell/tool.py), so what is wrong
reaches the model and the user with its known cause.
"""

import shutil
import sys

import operating_system
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from components.sandbox.sandbox import Sandbox, SandboxError

# How long the check's command may take; a check older than this many seconds
# is asked again, rather than every failed command running one
CHECK_SECONDS = 10
CHECK_KEPT_SECONDS = 60
# What a command's result gets when bwrap itself couldn't start it and the
# check finds why (shell/tool.py)
CANT_START = ("(The sandbox can't start on this machine: {why}. `zero doctor` "
              "checks it.)")
# One check at a time, and the last one's (time, finding)
CHECKING = threading.Lock()
LAST = {"at": None, "found": None}


def shell_status(values, verify):
    workspace = values.get("workspace")
    if workspace and not Path(workspace).is_dir():
        return False, "Workspace missing"
    host = operating_system.probe()
    if host.sandbox.unavailable(values.get("mode"), values.get("network")):
        return False, "Check process isolation"
    try:
        if not operating_system.InteractiveTerminal.available(verify=verify):
            return False, "Check the terminal shell"
    except (ImportError, KeyError, OSError):
        return False, "Terminal unavailable"
    if verify and check_sandbox():
        return False, "Confined command failed"
    return True, f"{host.shell} · {host.sandbox.engine} · PTY"


def check_sandbox():
    """None when a command runs in the sandbox here; else what is wrong, in a
    sentence, with the known cause where there is one."""
    workspace = Path(tempfile.mkdtemp(prefix="zero-check-"))
    try:
        capabilities = operating_system.probe().sandbox
        if not capabilities.modes:
            return capabilities.problem
        offline = capabilities.blocks_network
        box = Sandbox(workspace.resolve(), no_changes=offline, read_only=True, allow_network=not offline)
        try:
            done = box.run([sys.executable, "-I", "-B", "-c", "pass"], text=True, timeout=CHECK_SECONDS)
        except SandboxError as error:
            return str(error)
        except subprocess.TimeoutExpired:
            return f"a command in it didn't end in {CHECK_SECONDS} s"
        except OSError as error:
            return f"{capabilities.engine} could not start: {error}"
        if done.returncode == 0:
            return None
        said = (done.stderr + done.stdout).strip().splitlines()
        return cause_of(said[0] if said else f"exit code {done.returncode}")
    finally:
        shutil.rmtree(workspace, ignore_errors=True)


def cause_of(message):
    return operating_system.native("sandbox").cause_of(message)


def failed_to_start(exit_code, output_head):
    return operating_system.native("sandbox").failed_to_start(exit_code, output_head)


def why_it_cant_start(now=None):
    """check_sandbox's finding, asked again once CHECK_KEPT_SECONDS passed:
    each failed command doesn't start a check of its own."""
    now = time.monotonic() if now is None else now
    with CHECKING:
        if LAST["at"] is None or now - LAST["at"] > CHECK_KEPT_SECONDS:
            LAST["found"] = check_sandbox()
            LAST["at"] = now
        return LAST["found"]
