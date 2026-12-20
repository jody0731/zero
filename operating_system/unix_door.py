"""A local byte stream born private, shared by Linux and Darwin."""

import os
import socket
import time


def run_folder(home, limit, runtime_base):
    """Choose a socket name by its native encoded byte length."""
    from pathlib import Path
    return Path(run_path(home, limit, runtime_base))


def run_path(home, limit, runtime_base):
    run = os.path.join(home, "run")
    if len(os.fsencode(os.path.join(run, "zero.sock"))) <= limit:
        return run
    base = runtime_base()
    if not base:
        raise RuntimeError(f"ZERO's socket exceeds {limit} bytes and no runtime directory is available.")
    import hashlib
    tag = hashlib.sha256(os.fsencode(home)).hexdigest()[:12]
    run = os.path.join(base, f"zero-{tag}")
    if len(os.fsencode(os.path.join(run, "zero.sock"))) > limit:
        raise RuntimeError(f"ZERO's runtime socket path exceeds {limit} bytes: {run}")
    return run


def listen(path, backlog=socket.SOMAXCONN):
    path.unlink(missing_ok=True)
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        mask = os.umask(0o177)
        try:
            listener.bind(str(path))
        finally:
            os.umask(mask)
        listener.listen(backlog)
        listener.settimeout(0.2)
        return listener
    except BaseException:
        listener.close()
        raise


def connect(path, timeout):
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    deadline = None if timeout is None else time.monotonic() + float(timeout)
    try:
        while True:
            if deadline is not None:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TimeoutError("connect deadline expired")
                sock.settimeout(min(max(left, 0.001), 60.0))
            else:
                sock.settimeout(None)
            try:
                sock.connect(str(path))
                return sock
            except TimeoutError:
                if deadline is not None and time.monotonic() >= deadline:
                    raise
    except BaseException:
        sock.close()
        raise


def remove(path):
    path.unlink(missing_ok=True)
