"""Bounded, process-owned binary logs for detached services and client crashes."""

from contextlib import contextmanager, ExitStack
import os
from pathlib import Path
import stat
import sys
import threading

from operating_system import files, locks


FILE_BYTES = 1024 * 1024
BACKUPS = 2


def rotate(folder, name):
    for index in range(BACKUPS, 0, -1):
        source = f"{name}.{index - 1}" if index > 1 else name
        try:
            files.replace(source, f"{name}.{index}", src_dir_fd=folder, dst_dir_fd=folder)
        except FileNotFoundError:
            pass


def append(path, data):
    """Close the file before every rename. A burst can span several files."""
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory = files.open(path.parent, os.O_RDONLY | files.O_DIRECTORY | files.O_NOFOLLOW)
    try:
        locks.lock(directory)
        remaining = memoryview(data)
        while True:
            flags = os.O_CREAT | os.O_WRONLY | os.O_APPEND | files.O_NOFOLLOW | files.O_NONBLOCK
            fd = files.open(path.name, flags, 0o600, dir_fd=directory)
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise PermissionError("A log must be a regular file with a single link.")
                capacity = FILE_BYTES - info.st_size
                while capacity > 0 and remaining:
                    written = os.write(fd, remaining[:capacity])
                    if not written:
                        raise OSError("Log write made no progress.")
                    capacity -= written
                    remaining = remaining[written:]
                if not remaining:
                    return
            finally:
                files.close(fd)
            rotate(directory, path.name)
    finally:
        files.close(directory)


def _drain(reader, done, write):
    # Stop even if a descendant inherited stdout and outlives the service.
    with os.fdopen(reader, "rb", buffering=0):
        tail = max(1024 * 1024, FILE_BYTES * (BACKUPS + 1))
        while True:
            # Read at least once after seeing shutdown. The final write can race
            # an empty read, before we reach the exception handler.
            draining = done.is_set()
            try:
                data = os.read(reader, 64 * 1024)
            except BlockingIOError:
                if draining:
                    return
                done.wait(0.05)
                continue
            except BrokenPipeError:
                return
            if not data:
                return
            if draining:
                tail -= len(data)
            try:
                write(data)
            except OSError:
                # A full disk must not block the service on its own output.
                pass
            if tail <= 0:
                return


@contextmanager
def capture(write):
    """Drain native stdout and stderr, restoring inherited descriptors before join."""
    write(b"")
    reader, writer = os.pipe()
    done = threading.Event()
    drain = threading.Thread(target=_drain, args=(reader, done, write), name="service log")
    try:
        os.set_blocking(reader, False)
        drain.start()
    except BaseException:
        os.close(reader)
        os.close(writer)
        raise
    try:
        with ExitStack() as saved:
            saved.callback(os.close, writer)
            for stream in (sys.stdout, sys.stderr):
                if stream is not None:
                    stream.flush()
            for fd in (1, 2):
                original = os.dup(fd)
                saved.callback(os.close, original)
                saved.callback(os.dup2, original, fd, inheritable=os.get_inheritable(fd))
                os.dup2(writer, fd)
            try:
                yield
            finally:
                for stream in (sys.stdout, sys.stderr):
                    if stream is not None:
                        stream.flush()
    finally:
        done.set()
        drain.join()


def redirect(path):
    return capture(lambda data: append(path, data))
