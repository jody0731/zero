"""Linux lock publication and safe removal of an unused new lock."""

from contextlib import suppress
import errno
import fcntl
import os
import signal

from operating_system.posix_locks import lock, unlock


def remove_new_lock(directory, name, fd):
    # A lock alone cannot exclude a waiter which opened the inode before us.
    # Only a write lease can keep new opens blocked through unlink and close.
    try:
        fcntl.fcntl(fd, fcntl.F_SETSIG, signal.SIGURG)
        fcntl.fcntl(fd, fcntl.F_SETLEASE, fcntl.F_WRLCK)
    except OSError as error:
        if error.errno in (errno.EAGAIN, errno.EINVAL, errno.EACCES, errno.EOPNOTSUPP,
                           errno.ENOSYS, errno.EPERM):
            return
        raise
    with suppress(FileNotFoundError):
        if os.path.samestat(os.fstat(fd), os.stat(name, dir_fd=directory, follow_symlinks=False)):
            os.unlink(name, dir_fd=directory)
            os.fsync(directory)
