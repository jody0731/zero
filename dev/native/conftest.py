"""The local source gate and native CI collect shared cases plus the host's real backend."""

import faulthandler
import os
from pathlib import Path
import sys
import tempfile

import pytest


HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))
HOSTS = {"linux": "linux", "win32": "windows", "darwin": "macos"}
collect_ignore = sorted(set(HOSTS.values()) - {HOSTS[sys.platform]})


@pytest.fixture(autouse=True)
def native_deadline():
    # A blocked native call can outlive the Python timeout around the operation.
    # Print all threads before ending the standalone disposable runner.
    if os.environ.get("ZERO_NATIVE_TESTS") != "1":
        yield
        return
    faulthandler.dump_traceback_later(60, exit=True)
    try:
        yield
    finally:
        faulthandler.cancel_dump_traceback_later()


@pytest.fixture(autouse=True)
def native_home(monkeypatch):
    with tempfile.TemporaryDirectory(prefix="zero-native-user-") as temp:
        profile = Path(temp).resolve()
        runtime = profile / "run"
        runtime.mkdir(mode=0o700)
        # The running server has already created its home before starting workers.
        (profile / ".zero").mkdir(mode=0o700)
        for name, value in {
            "HOME": profile, "USERPROFILE": profile,
            "ZERO_HOME": profile / ".zero", "ONE_HOME": profile / ".one",
            "ZERO_CUSTODY_BACKEND": "local_file", "XDG_RUNTIME_DIR": runtime,
            "XDG_CONFIG_HOME": profile / "config", "XDG_DATA_HOME": profile / "data",
            "XDG_CACHE_HOME": profile / "cache", "LOCALAPPDATA": profile / "local",
            "PYTHONPATH": HERE.parents[1], "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1",
        }.items():
            monkeypatch.setenv(name, str(value))
        for key in ("ZERO_CUSTODY_DIR", "ZERO_LAUNCHER", "ZERO_DEV_HOME"):
            monkeypatch.delenv(key, raising=False)
        yield
