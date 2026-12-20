"""Linux paths, extended attributes and durable file operations."""

import errno
import os
from pathlib import Path

from operating_system.posix_files import (
    O_CLOEXEC, O_DIRECTORY, O_NOFOLLOW, O_NONBLOCK, account_home, close, dup, fchmod, fstat,
    is_directory_handle, link, listdir, lstat, mkdir, open, private, remove_directory,
    remove_link, replace,
    stat, unlink,
)


def path_of(fd):
    return os.readlink(f"/proc/self/fd/{fd}")


def sync(fd):
    os.fsync(fd)


def process_umask():
    """The process's umask, read without setting it (Linux's status file);
    else set and set back, once, as the module loads, before any thread."""
    try:
        for line in Path("/proc/self/status").read_text().splitlines():
            if line.startswith("Umask:"):
                return int(line.split()[1], 8)
    except (OSError, ValueError):
        pass
    mask = os.umask(0o077)
    os.umask(mask)
    return mask


SYNC_FILE_RANGE_WRITE = getattr(os, "SYNC_FILE_RANGE_WRITE", 2)


def _load_sync_file_range():
    if native := getattr(os, "sync_file_range", None):
        return native
    try:
        import ctypes

        syscall = ctypes.CDLL(None, use_errno=True).sync_file_range
    except (AttributeError, ImportError, OSError):
        return None
    syscall.argtypes = (ctypes.c_int, ctypes.c_int64, ctypes.c_int64, ctypes.c_uint)
    syscall.restype = ctypes.c_int

    def sync_file_range(fd, offset, length, flags):
        if syscall(fd, offset, length, flags):
            number = ctypes.get_errno()
            raise OSError(number, os.strerror(number))

    return sync_file_range


_sync_file_range = _load_sync_file_range()


def start_writeback(fd, offset, length):
    """Queue the appended bytes for writeback before any required fsync."""
    if _sync_file_range is None:
        return
    try:
        _sync_file_range(fd, offset, length, SYNC_FILE_RANGE_WRITE)
    except OSError as error:
        # A filesystem or sandbox may decline the optional hint.
        if error.errno not in (errno.ENOSYS, errno.ENOTSUP, errno.EPERM):
            raise


def write_temporary(path, text, *, permissions=0o600):
    """Create a fresh configuration file inside a private temporary directory."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, permissions)
    with os.fdopen(fd, encoding="utf-8", mode="w") as stream:
        stream.write(text)
