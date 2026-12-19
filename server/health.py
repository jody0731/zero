"""Information about this running installation for the local user."""

from concurrent.futures import Future
import json
import os
from pathlib import Path
import subprocess
import threading

import paths
from installation import install_folder
from server.services import Refused


ROOT = Path(__file__).resolve().parents[1]


def check_active(engine):
    """Only the same running generation may cover a passive query under its lease.

    A handoff, recovery or different client takes the normal launcher path.
    Inspect our own store exclusively, never a path supplied by the caller.
    """
    if not isinstance(engine, str) or Path(engine) != ROOT:
        raise Refused("Use the launcher to attach to this engine.")
    store = install_folder.installed()
    if store is not None:
        try:
            with store.locked():
                if store.transaction.exists() or store.current_version() != ROOT.parent.name:
                    raise Refused("Use the launcher during an update.")
                store.checked(ROOT.parent.name)
        except (install_folder.Busy, install_folder.InstallError, OSError, ValueError):
            raise Refused("Use the launcher to check the installed engine.") from None


class Checks:
    """Concurrent views of one workspace share just the running check."""

    def __init__(self, home):
        self.home = home
        self.lock = threading.Lock()
        self.pending = {}

    def check(self, workspace):
        if workspace is not None:
            if not isinstance(workspace, str) or not Path(workspace).is_absolute():
                raise Refused("Select an absolute project folder.")
            workspace = Path(workspace)
        with self.lock:
            result = self.pending.get(workspace)
            owner = result is None
            if owner:
                self.pending[workspace] = result = Future()
        if owner:
            try:
                result.set_result(_report(self.home, workspace))
            except BaseException as error:
                result.set_exception(error)
            finally:
                with self.lock:
                    del self.pending[workspace]
        return result.result()


def _report(home, workspace):
    argv = [*paths.own_python(), str(ROOT / "doctor.py"), "--app"]
    if workspace is not None:
        argv.append(str(workspace))
    try:
        # Component probes can redirect stderr. Run a separate interpreter so
        # they cannot affect other threads, session logs or model requests.
        result = subprocess.run(
            argv, env={**os.environ, **home.environment()}, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=45, check=True,
        )
        return {"ok": True, **json.loads(result.stdout)}
    except (subprocess.SubprocessError, ValueError, OSError):
        raise Refused("The health check did not finish. Run zero doctor in a terminal.") from None


def about(home, release, build):
    installed = paths.release_folder() is not None
    return {
        "ok": True, "version": release, "build": build, "engine": str(ROOT), "home": str(home.home),
        "development": not installed, "owners": install_folder.owners(),
        "license": (ROOT / "LICENSE").read_text(encoding="utf-8"),
        "notices": (ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8"),
    }
