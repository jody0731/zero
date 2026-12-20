"""Conservative install cleanup while another command could still be using a release."""

import os
from pathlib import Path

from operating_system import SYSTEM, process_identity


def running_from(folder, **options):
    if SYSTEM == "linux":
        return process_identity.running_from(folder, **options)
    import psutil
    try:
        prefix = str(Path(folder).resolve()).casefold() + os.sep
        users = []
        own = os.getpid()
        username = psutil.Process().username()
        # Some protected processes expose their image but deny argv (and
        # conversely). These fields are supplementary to the live leases.
        for process in psutil.process_iter(["username", "exe", "cmdline"], ad_value=None):
            if process.pid == own or process.info["username"] != username:
                continue
            args = [process.info["exe"], *(process.info["cmdline"] or ())]
            for item in args:
                if not item or not Path(item).is_absolute():
                    continue
                try:
                    absolute = Path(item).resolve()
                except (ValueError, OSError):
                    continue
                if str(absolute).casefold().startswith(prefix):
                    users.append(process.pid)
                    break
        return users
    except (OSError, psutil.Error, ValueError):
        return None


def shutting_down(home, server_pid=None, web_pid=None):
    """Pin process lifetimes before asking either service to stop."""
    pids = {pid for pid in (server_pid, web_pid) if pid}
    if SYSTEM == "linux":
        roles, unknown, _ = process_identity.discover_role_holders(home)
        if unknown:
            raise PermissionError("Unable to verify ZERO service lifetimes.")
        pids.update(pid for _, pid in roles)
    return sorted(pids)
