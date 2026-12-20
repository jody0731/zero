"""Hold only an absent config.worktree in the external Git admin directory.

The index must remain writable. Bubblewrap needs an existing mount target
to seal the optional config next to it. Holders share the same inode, and
the last one removes an unchanged reservation even after an earlier crash.
"""

from contextlib import ExitStack, contextmanager, suppress
import ctypes
import fcntl
import os
import signal
import stat
import subprocess
import sys

CONFIG = "config.worktree"
MARK = "user.zero.managed-config"


@contextmanager
def directory_lock(directory):
    fcntl.flock(directory, fcntl.LOCK_EX)
    try:
        yield
    finally:
        fcntl.flock(directory, fcntl.LOCK_UN)


@contextmanager
def hold(admin, identity):
    directory = os.open(admin, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    handle = None
    try:
        info = os.fstat(directory)
        if (info.st_dev, info.st_ino) != identity:
            raise OSError("Managed worktree admin directory changed after admission.")
        with directory_lock(directory):
            flags = os.O_NOFOLLOW | os.O_NONBLOCK | os.O_RDONLY
            try:
                handle = os.open(CONFIG, flags | os.O_CREAT | os.O_EXCL, 0o444, dir_fd=directory)
                reserved = True
                with suppress(OSError):
                    os.setxattr(handle, MARK, b"1")
            except FileExistsError:
                handle = os.open(CONFIG, flags, dir_fd=directory)
                reserved = False
                with suppress(OSError):
                    reserved = os.getxattr(handle, MARK) == b"1"
            if not stat.S_ISREG(os.fstat(handle).st_mode):
                raise OSError("Managed worktree config must be a regular file.")
            fcntl.flock(handle, fcntl.LOCK_SH)
        try:
            yield
        finally:
            if reserved:
                with directory_lock(directory), suppress(OSError):
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    current = os.stat(CONFIG, dir_fd=directory, follow_symlinks=False)
                    if not current.st_size and os.path.samestat(os.fstat(handle), current):
                        os.unlink(CONFIG, dir_fd=directory)
    finally:
        if handle is not None:
            os.close(handle)
        os.close(directory)


def main(count, *command):
    # Propagate parent death like bubblewrap's --die-with-parent.
    ctypes.CDLL(None).prctl(1, signal.SIGTERM, 0, 0, 0)
    with ExitStack() as held:
        for _ in range(int(count)):
            admin, device, inode, *command = command
            held.enter_context(hold(admin, (int(device), int(inode))))
        child = subprocess.Popen(command)

        def forward(number, frame):
            child.send_signal(number)

        for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(number, forward)
        code = child.wait()
    return code if code >= 0 else 128 - code


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
