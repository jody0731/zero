"""Publication cleanup must retain an inode shared with a possible waiting writer."""

import errno
import os

import pytest

from operating_system.linux import locks


@pytest.mark.parametrize("failure", [errno.EINVAL, errno.EACCES, errno.EOPNOTSUPP, errno.EAGAIN, errno.EPERM])
def test_unavailable_leases_preserve_the_lock_and_allow_rollback(tmp_path, monkeypatch, failure):
    path = tmp_path / "writer"
    calls = []

    def unavailable(fd, op, value):
        calls.append(op)
        if op == locks.fcntl.F_SETLEASE:
            raise OSError(failure, os.strerror(failure))

    monkeypatch.setattr(locks.fcntl, "fcntl", unavailable)
    folder = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with path.open("w") as stream:
            locks.lock(stream)
            locks.remove_new_lock(folder, path.name, stream.fileno())
            assert os.path.samestat(path.stat(), os.fstat(stream.fileno()))
            with path.open() as other, pytest.raises(BlockingIOError):
                locks.lock(other, blocking=False)
        assert calls == [locks.fcntl.F_SETSIG, locks.fcntl.F_SETLEASE]
        with path.open() as next_writer:
            locks.lock(next_writer, blocking=False)
    finally:
        os.close(folder)


def test_rollback_reports_real_lease_io_errors(monkeypatch):
    def broken(*args):
        raise OSError(errno.EIO, "lease error")

    monkeypatch.setattr(locks.fcntl, "fcntl", broken)
    with pytest.raises(OSError, match="lease error"):
        locks.remove_new_lock(None, None, None)
