"""Match a recovered browser to its exact profile before closing the pinned process."""

import os
import signal

from operating_system import SYSTEM, native, process_identity
from operating_system.computer_processes import STOP_TIMEOUT_SECONDS, VISIBLE_STOP_TIMEOUT_SECONDS


def uses_profile(pid, profile, *, strict=False):
    if type(pid) is not int or pid < 2:
        return False
    if SYSTEM == "linux":
        return native("processes").uses_profile(pid, profile, strict=strict)
    import psutil
    try:
        identity = process_identity.identity(pid)
        if identity.owner != process_identity.identity(os.getpid()).owner:
            return False
        args = psutil.Process(pid).cmdline()
        return f"--user-data-dir={profile}" in args and identity == process_identity.identity(pid)
    except (ProcessLookupError, psutil.NoSuchProcess):
        return False
    except (OSError, psutil.Error) as error:
        if strict:
            raise OSError(f"Could not check the private browser window: {error}") from error
        return False


def stop_profile_process(pid, profile):
    if type(pid) is not int or pid < 2:
        return
    if SYSTEM == "linux":
        return native("processes").stop_profile_process(pid, profile)
    try:
        target = process_identity.pin(pid)
    except OSError as error:
        if isinstance(error, ProcessLookupError) or getattr(error, "winerror", None) == 87:
            return
        raise
    try:
        if not uses_profile(pid, profile, strict=True) or target.wait_exited(0):
            return
        target.send_signal(signal.SIGTERM)
        if not target.wait_exited(VISIBLE_STOP_TIMEOUT_SECONDS):
            target.send_signal(getattr(signal, "SIGKILL", signal.SIGTERM))
            if not target.wait_exited(STOP_TIMEOUT_SECONDS):
                raise TimeoutError("The private browser did not exit.")
    except ProcessLookupError:
        return
    finally:
        target.close()
