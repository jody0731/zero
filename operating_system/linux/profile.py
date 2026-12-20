"""Test the same private process and network namespaces used by commands."""

from functools import lru_cache
from pathlib import Path
import platform
import shutil
import subprocess
import tempfile

from operating_system.contracts import HostProfile, MODES, SandboxCapabilities, SandboxError


def os_name():
    try:
        for line in Path("/etc/os-release").read_text().splitlines():
            if line.startswith("PRETTY_NAME="):
                return line.partition("=")[2].strip('"')
    except OSError:
        pass
    return platform.system()


def trial(binary, *, offline, overlay=False):
    try:
        with tempfile.TemporaryDirectory(prefix="zero-cover-") as scratch:
            cover = (["--overlay-src", scratch, "--tmp-overlay", scratch]
                     if overlay else ["--tmpfs", scratch])
            result = subprocess.run(
                [binary, "--die-with-parent", "--unshare-user", "--unshare-pid",
                 "--unshare-ipc", "--unshare-uts", *(["--unshare-net"] if offline else []),
                 "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
                 *cover,
                 "--remount-ro", scratch, "--", "/bin/true"],
                stdin=subprocess.DEVNULL, capture_output=True, timeout=5, text=True, errors="replace",
            )
    except (OSError, subprocess.TimeoutExpired) as error:
        return str(error)
    if result.returncode:
        return result.stderr.strip() or f"bwrap exited with {result.returncode}."
    return ""


@lru_cache(maxsize=1)
def require_overlay(binary):
    """Only a missing credential directory on a read-only mount needs an overlay."""
    if problem := trial(binary, offline=False, overlay=True):
        raise SandboxError(f"Cannot cover the missing custody directory: {problem}")


def capabilities():
    binary = shutil.which("bwrap")
    if not binary or not shutil.which("bash"):
        return SandboxCapabilities("bwrap", (), False, "Commands require bwrap and bash.")
    problem = trial(binary, offline=False)
    if problem:
        return SandboxCapabilities("bwrap", (), False, problem)
    network_problem = trial(binary, offline=True)
    return SandboxCapabilities("bwrap", MODES, not network_problem, network_problem=network_problem)


def probe():
    return HostProfile(os_name(), "bash", capabilities())
