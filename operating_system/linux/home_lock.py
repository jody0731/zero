"""Linux admission for a ZERO home, without a lock file in the home."""

import fcntl
import hashlib
import os
import stat
import struct
import tempfile
import time
from contextlib import ExitStack
from pathlib import Path

PROC = Path("/proc")
LOCK_FD_ENV = "ZERO_SERVER_LOCK_FD"
LOCK_WAIT_SECONDS = 10
POLL_SECONDS = 0.05
F_OFD_GETLK = 36
F_OFD_SETLK = 37
FLOCK_FMT = "hhqqi0q"

SERVER, APP_WRITE, MAINTENANCE, START, DOOR_START = range(5)
CONFLICTS = {
    SERVER: ((SERVER, 1), (MAINTENANCE, 1)),
    APP_WRITE: ((MAINTENANCE, 1),),
    MAINTENANCE: ((SERVER, 3),),
    START: ((START, 1),),
    DOOR_START: ((DOOR_START, 1),),
}
BUSY_MESSAGES = {
    SERVER: "ZERO's server is already running or the home is under maintenance",
    APP_WRITE: "ZERO's home is under maintenance",
    MAINTENANCE: "ZERO's server is already using the home or another write is in progress",
    START: "Another zero is starting ZERO's server",
    DOOR_START: "Another zero is starting ZERO's HTTP door",
}


class HomeLockBusy(RuntimeError):
    """An operation that conflicts with this admission is in progress."""


def canonical_home(home):
    canonical = Path(os.path.realpath(os.path.abspath(home)))
    if canonical == Path("/"):
        raise ValueError("ZERO cannot use / as its home")
    return canonical


def home_id(home):
    return hashlib.sha256(os.fsencode(canonical_home(home))).hexdigest()[:32]


def private_directory(path, uid):
    try:
        entry = path.lstat()
    except FileNotFoundError:
        return False
    return (stat.S_ISDIR(entry.st_mode) and entry.st_uid == uid
            and not entry.st_mode & 0o077)


def runtime_dir(*, outside=None):
    """The user's private directory for detached logs independent of the home."""
    uid = os.getuid()
    parents = [Path("/run/user") / str(uid)]
    if value := os.environ.get("XDG_RUNTIME_DIR"):
        if Path(value).is_absolute():
            parents.append(Path(value))
    temporary = Path("/tmp")
    if not (temporary.is_dir() and os.access(temporary, os.W_OK | os.X_OK)):
        temporary = Path(tempfile.gettempdir())
    candidates = [
        parent / "zero-runtime" for parent in parents if private_directory(parent, uid)
    ]
    candidates.append(temporary / f"zero-runtime-{uid}")
    for path in candidates:
        if outside is not None and path.resolve().is_relative_to(outside):
            continue
        path.mkdir(mode=0o700, exist_ok=True)
        if not private_directory(path, uid):
            raise PermissionError(f"ZERO's runtime directory is not private ({path})")
        return path
    raise PermissionError("ZERO's runtime directory must be outside its home")


def http_door_log_path(home):
    return runtime_dir(outside=canonical_home(home)) / f"{home_id(home)}.http-door.log"


def slot_base(canonical):
    digest = hashlib.sha256(os.fsencode(canonical.name)).digest()
    bucket = int.from_bytes(digest[:8], "big") & ((1 << 58) - 1)
    return bucket * 8 + 8


def open_parent(canonical, *, ensure_parent=False):
    if ensure_parent:
        canonical.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    return os.open(canonical.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)


def byte_range(lock, start, length=1):
    return struct.pack(FLOCK_FMT, lock, os.SEEK_SET, start, length, 0)


def is_occupied(fd, start, length=1):
    query = byte_range(fcntl.F_WRLCK, start, length)
    answer = fcntl.fcntl(fd, F_OFD_GETLK, query)
    return struct.unpack(FLOCK_FMT, answer)[0] != fcntl.F_UNLCK


def register(fd, base, slot, deadline):
    # A zero timeout means fail immediately on a conflicting home slot.
    # Distinct homes can still share the parent's brief registration mutex.
    now = time.monotonic()
    mutex_deadline = deadline if deadline > now else now + 0.05
    while True:
        # This flock serializes only probing and registering the OFD ranges.
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if time.monotonic() < mutex_deadline:
                time.sleep(0.001)
                continue
        else:
            try:
                if not any(is_occupied(fd, base + first, length)
                           for first, length in CONFLICTS[slot]):
                    fcntl.fcntl(fd, F_OFD_SETLK, byte_range(fcntl.F_RDLCK, base + slot))
                    return
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise HomeLockBusy(BUSY_MESSAGES[slot])
        time.sleep(min(POLL_SECONDS, remaining))


def open_legacy(path):
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError(f"Expected a regular file at {path}")
    # A regular file can be replaced with a FIFO after lstat.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"Expected a regular file at {path}")
        return fd
    except BaseException:
        os.close(fd)
        raise


def legacy_busy(path, fd, slot):
    if slot == MAINTENANCE:
        return HomeLockBusy(f"ZERO's server is already using the home ({path})")
    text = os.pread(fd, 256, 0).decode("utf-8", errors="replace")
    first = text.partition("\n")[0].strip()
    pid = first if first.isdecimal() else "?"
    return HomeLockBusy(f"ZERO's server is already running (pid {pid})")


def hold_legacy_lock(path, slot, deadline, held):
    while True:
        with ExitStack() as opened:
            try:
                fd = open_legacy(path)
            except FileNotFoundError:
                return
            opened.callback(os.close, fd)
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                if slot == MAINTENANCE or time.monotonic() >= deadline:
                    raise legacy_busy(path, fd, slot) from None
            else:
                try:
                    same_file = os.path.samestat(os.fstat(fd), path.lstat())
                except FileNotFoundError:
                    return
                if same_file:
                    held.enter_context(opened.pop_all())
                    return
                if time.monotonic() >= deadline:
                    raise HomeLockBusy(f"The legacy server lock changed ({path})")
        time.sleep(min(POLL_SECONDS, max(0, deadline - time.monotonic())))


class HomeLockLease:
    """Own a home admission and any legacy read locks held with it."""

    def __init__(self, parent_fd, held):
        self._parent_fd = parent_fd
        self._held = held
        self.closed = False

    @property
    def inheritable_fd(self):
        if self.closed:
            raise ValueError("The home lock is closed")
        return self._parent_fd

    def close(self):
        if not self.closed:
            self.closed = True
            self._held.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def acquire(home, slot, wait_seconds, *, paths=None):
    canonical = canonical_home(home)
    deadline = time.monotonic() + wait_seconds
    with ExitStack() as held:
        fd = open_parent(canonical, ensure_parent=slot != MAINTENANCE)
        held.callback(os.close, fd)
        register(fd, slot_base(canonical), slot, deadline)
        if paths is not None:
            hold_legacy_lock(paths.lock, slot, deadline, held)
        return HomeLockLease(fd, held.pop_all())


def fd_holds_lock(info, kind, mode, offset=None):
    try:
        lines = info.read_text().splitlines()
    except OSError:
        return False
    for line in lines:
        fields = line.split()
        if (len(fields) != 9 or fields[0] != "lock:"
                or fields[2:5] != [kind, "ADVISORY", mode]):
            continue
        if offset is None:
            return True
        first, last = fields[-2:]
        if first.isdecimal() and int(first) <= offset and (
                last == "EOF" or (last.isdecimal() and offset <= int(last))):
            return True
    return False


def adopt_server_lock(paths, raw_fd):
    """Accept an inherited directory descriptor only with its SERVER lock."""
    canonical = canonical_home(paths.home)
    try:
        fd = int(raw_fd)
        entry = os.fstat(fd)
        if not (stat.S_ISDIR(entry.st_mode)
                and os.path.samestat(entry, canonical.parent.stat())
                and (fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE) == os.O_RDONLY
                and fd_holds_lock(PROC / "self" / "fdinfo" / str(fd),
                                  "OFDLCK", "READ", slot_base(canonical) + SERVER)):
            return None
    except (OSError, ValueError, OverflowError, TypeError):
        return None
    with ExitStack() as held:
        held.callback(os.close, fd)
        os.set_inheritable(fd, False)
        hold_legacy_lock(paths.lock, SERVER, time.monotonic(), held)
        return HomeLockLease(fd, held.pop_all())


def acquire_server_lock(paths, wait_seconds=LOCK_WAIT_SECONDS):
    raw_fd = os.environ.pop(LOCK_FD_ENV, None)
    if raw_fd is not None:
        lease = adopt_server_lock(paths, raw_fd)
        if lease is not None:
            return lease
    return acquire(paths.home, SERVER, wait_seconds, paths=paths)


def acquire_app_write_lock(home, wait_seconds=LOCK_WAIT_SECONDS):
    return acquire(home, APP_WRITE, wait_seconds)


def acquire_maintenance_lock(paths, wait_seconds=0):
    return acquire(paths.home, MAINTENANCE, wait_seconds, paths=paths)


def acquire_start_lock(paths, wait_seconds=LOCK_WAIT_SECONDS):
    return acquire(paths.home, START, wait_seconds)


def acquire_door_start_lock(paths, wait_seconds=LOCK_WAIT_SECONDS):
    return acquire(paths.home, DOOR_START, wait_seconds)


def pid_has_lock(pid, entry, kind, mode, *, offset=None, proc=PROC):
    folder = proc / str(pid)
    try:
        descriptors = list((folder / "fd").iterdir())
    except OSError:
        return False
    for descriptor in descriptors:
        try:
            matches = os.path.samestat(descriptor.stat(), entry)
        except OSError:
            continue
        if matches and fd_holds_lock(folder / "fdinfo" / descriptor.name, kind, mode, offset):
            return True
    return False


def pid_holds_server_admission(pid, home, *, proc=PROC):
    canonical = canonical_home(home)
    try:
        parent = canonical.parent.stat()
    except OSError:
        return False
    return pid_has_lock(pid, parent, "OFDLCK", "READ",
                        offset=slot_base(canonical) + SERVER, proc=proc)


def pid_holds_legacy_flock_write(pid, legacy_lock_path, *, proc=PROC):
    try:
        entry = legacy_lock_path.lstat()
    except OSError:
        return False
    return stat.S_ISREG(entry.st_mode) and pid_has_lock(pid, entry, "FLOCK", "WRITE", proc=proc)


def legacy_lock_is_exclusive(legacy_lock_path):
    try:
        fd = open_legacy(legacy_lock_path)
    except FileNotFoundError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return False
    except BlockingIOError:
        return True
    finally:
        os.close(fd)


def active_slots(home):
    try:
        fd = open_parent(canonical := canonical_home(home))
    except FileNotFoundError:
        return set()
    try:
        base = slot_base(canonical)
        return {slot for slot in CONFLICTS if is_occupied(fd, base + slot)}
    finally:
        os.close(fd)
