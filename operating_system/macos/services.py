"""Start a single on-demand server in the user's launchd domain."""

import os
import plistlib
import shutil
import subprocess
import tempfile

from operating_system import home_lock


start_seconds = 10
needs_supervisor = False


def description(unit):
    return f"a launchd agent, {unit}"


def detached():
    return {"start_new_session": True, "cwd": "/"}


def domain():
    return f"gui/{os.getuid()}"


def available(run=subprocess.run):
    if not shutil.which("launchctl"):
        return False
    try:
        check = run(["launchctl", "print", domain()], stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3)
        return check.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def browser_command(paths, unit, argv):
    return unit_command(paths, unit, argv)


def unit_command(paths, unit, argv, *, once=False):
    # RunAtLoad starts the process once. No KeepAlive or login item survives it.
    job = {
        "Label": unit, "RunAtLoad": True, "KeepAlive": False,
        "ProgramArguments": list(map(str, argv)),
        "EnvironmentVariables": {**paths.environment(), "PATH": os.environ["PATH"]},
        "WorkingDirectory": str(paths.home.parent),
    }
    if once:
        job["LaunchOnlyOnce"] = True
    path = home_lock.runtime_dir() / (unit + ".plist")
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        plistlib.dump(job, stream)
    os.replace(stream.name, path)
    subprocess.run(["launchctl", "bootout", f"{domain()}/{unit}"], timeout=5,
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return ["launchctl", "bootstrap", domain(), str(path)]


def separate_update(paths, argv, operation):
    """A one-shot job independent of the retiring HTTP service."""
    if not available():
        return False
    command = unit_command(paths, "zero-update-" + operation, argv, once=True)
    try:
        subprocess.run(command, check=True, timeout=15, stdin=subprocess.DEVNULL,
                       capture_output=True)
    except subprocess.SubprocessError as error:
        raise OSError("Could not start an independent update service.") from error
    finally:
        os.unlink(command[-1])
    return True
