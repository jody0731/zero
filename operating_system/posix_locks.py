"""Whole-file locks, scoped to the open file description."""

import fcntl


def lock(fd, *, shared=False, blocking=True):
    operation = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
    if not blocking:
        operation |= fcntl.LOCK_NB
    fcntl.flock(fd, operation)


def unlock(fd):
    fcntl.flock(fd, fcntl.LOCK_UN)
