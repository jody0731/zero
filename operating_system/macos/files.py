"""Durable Darwin file publication and descriptor paths."""

import errno
import fcntl
import os
from pathlib import Path
import stat as modes

from operating_system.posix_files import (
    O_CLOEXEC, O_DIRECTORY, O_NOFOLLOW, O_NONBLOCK, account_home, close, dup, fchmod, fstat,
    is_directory_handle, link, listdir, lstat, mkdir, open, private, remove_directory,
    remove_link, replace,
    stat, unlink,
)


def path_of(fd):
    path = fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024))
    return os.fsdecode(path.split(b"\0", 1)[0])


def sync(fd):
    if modes.S_ISREG(os.fstat(fd).st_mode):
        try:
            fcntl.fcntl(fd, fcntl.F_FULLFSYNC)
            return
        except OSError as error:
            if error.errno not in (errno.EINVAL, errno.ENOTSUP, errno.ENOTTY):
                raise
    os.fsync(fd)


def process_umask():
    mask = os.umask(0o077)
    os.umask(mask)
    return mask


def start_writeback(fd, offset, length):
    # Durability is synchronous at the commit boundary.
    return


def lock_root():
    return Path("/private/tmp") / f"zero-runtime-{os.getuid()}"
