"""Server and maintenance exclusion using stable, per-home native lock files."""

from contextlib import ExitStack
import hashlib
import os
from pathlib import Path
import time

from operating_system import files, locks


LOCK_WAIT_SECONDS = 10
POLL_SECONDS = 0.05


class HomeLockBusy(RuntimeError):
    """The current owner is still using this home."""


def canonical_home(home):
    target = Path(os.path.realpath(os.path.abspath(home)))
    if target.parent == target:
        raise ValueError("ZERO needs a dedicated home folder.")
    return target


def home_id(home):
    name = os.path.normcase(str(canonical_home(home)))
    return hashlib.sha256(os.fsencode(name)).hexdigest()[:32]


def runtime_dir():
    directory = files.lock_root()
    directory.parent.mkdir(parents=True, exist_ok=True)
    try:
        files.mkdir(directory, 0o700)
    except FileExistsError:
        pass
    fd = files.open(directory, os.O_RDONLY | files.O_DIRECTORY | files.O_NOFOLLOW)
    try:
        if not files.private(fd, files.fstat(fd), 0o700):
            raise PermissionError(f"Runtime directory is not private ({directory}).")
    finally:
        files.close(fd)
    return directory


def http_door_log_path(home):
    return runtime_dir() / f"{home_id(home)}.http-door.log"


def _acquire(home, slots, seconds, message):
    folder = runtime_dir()
    prefix = home_id(home)
    deadline = time.monotonic() + seconds
    while True:
        with ExitStack() as held:
            try:
                for name, shared in slots:
                    path = folder / f"{prefix}.{name}.lock"
                    fd = files.open(path, os.O_RDWR | os.O_CREAT | files.O_NOFOLLOW, 0o600)
                    held.callback(files.close, fd)
                    locks.lock(fd, shared=shared, blocking=False)
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise HomeLockBusy(message) from None
            else:
                return held.pop_all()
        time.sleep(POLL_SECONDS)


def acquire_app_write_lock(home, wait_seconds=LOCK_WAIT_SECONDS):
    return _acquire(home, (("maintenance", True),), wait_seconds, "ZERO's home is under maintenance.")


def acquire_maintenance_lock(paths, wait_seconds=0):
    return _acquire(paths.home, (("maintenance", False),), wait_seconds, "ZERO's home is in use.")


def acquire_server_lock(paths, wait_seconds=LOCK_WAIT_SECONDS):
    return _acquire(paths.home, (("maintenance", True), ("server", False)),
                    wait_seconds, "ZERO's server is already running or the home is under maintenance.")


def acquire_start_lock(paths, wait_seconds=LOCK_WAIT_SECONDS):
    return _acquire(paths.home, (("start", False),), wait_seconds, "Another client is starting the server.")


def acquire_door_start_lock(paths, wait_seconds=LOCK_WAIT_SECONDS):
    return _acquire(paths.home, (("web", False),), wait_seconds, "Another client is starting the web UI.")
