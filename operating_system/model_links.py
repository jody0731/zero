"""Loopback readiness and OpenSSH direct TCP streams owned by this process."""

import atexit
from contextlib import suppress
import errno
import os
import selectors
import shutil
import socket
import subprocess
import threading
from time import monotonic


def listening(ports):
    """Try the configured IPv4 loopback endpoints together, on one short deadline."""
    deadline = monotonic() + 0.008
    connected = set()
    selector = selectors.DefaultSelector()
    pending = {}
    try:
        for port in ports:
            stream = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                stream.setblocking(False)
                status = stream.connect_ex(("127.0.0.1", port))
                if status == 0:
                    connected.add(port)
                elif status in (errno.EINPROGRESS, errno.EWOULDBLOCK, errno.EALREADY):
                    selector.register(stream, selectors.EVENT_WRITE, port)
                    pending[stream] = port
            finally:
                if stream not in pending:
                    stream.close()
        while pending and (remaining := deadline - monotonic()) > 0:
            ready = selector.select(remaining)
            if not ready:
                break
            for key, _ in ready:
                stream = key.fileobj
                selector.unregister(stream)
                with stream:
                    port = pending.pop(stream)
                    if not stream.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR):
                        connected.add(port)
    finally:
        selector.close()
        for stream in pending:
            stream.close()
    return connected


_lock = threading.Lock()
_active = set()


def readable(stream):
    with selectors.DefaultSelector() as selector:
        selector.register(stream, selectors.EVENT_READ)
        return bool(selector.select(0))


def same_target(left, right):
    # HTTP clients may normalize the authority. OpenSSH gets the configured spelling.
    return left[0].lower() == right[0].lower() and left[1:] == right[1:]


def close_forwards(target=None):
    with _lock:
        streams = [conn for conn in _active if target is None or same_target(conn.target, target)]
    for stream in streams:
        stream.close()


atexit.register(close_forwards)


def _send(connection, sink):
    try:
        with sink:
            while chunk := connection.recv(65536):
                sink.write(chunk)
                sink.flush()
    except (OSError, ValueError):
        pass


def _receive(source, connection):
    try:
        with source:
            while chunk := source.read1(65536):
                connection.sendall(chunk)
    except (OSError, ValueError):
        pass
    finally:
        with suppress(OSError):
            connection.shutdown(socket.SHUT_WR)


class Forward:
    """A connected socket pair is private to ZERO and SSH. No listening port.

    OpenSSH owns authentication and known_hosts. Windows native pipes need a
    pair of pumps because a Winsock handle cannot serve as redirected stdio.
    """

    def __init__(self, target):
        host, ssh_port, port = target
        executable = shutil.which("ssh")
        if not executable:
            raise OSError("Install the OpenSSH client to use SSH model servers.")
        command = [
            executable, "-T", "-S", "none", "-o", "BatchMode=yes",
            "-o", "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=5",
            "-o", "PermitLocalCommand=no", "-o", "ClearAllForwardings=yes",
            "-o", "ForkAfterAuthentication=no", "-o", "ServerAliveInterval=15",
            "-o", "ServerAliveCountMax=2", "-W", f"127.0.0.1:{port}",
        ]
        if ssh_port:
            command.extend(("-p", str(ssh_port)))
        command.extend(("--", host))
        self.target = target
        self.pumps = []
        self.stream, self.peer = socket.socketpair()
        try:
            with _lock:
                if len(_active) >= 64:
                    raise OSError("All 64 SSH model connections are busy.")
                pipe = os.name == "nt"
                handle = subprocess.PIPE if pipe else self.peer
                self.process = subprocess.Popen(
                    command, stdin=handle, stdout=handle, stderr=subprocess.DEVNULL,
                    creationflags=subprocess.CREATE_NO_WINDOW if pipe else 0,
                )
                if pipe:
                    for run, args in ((_send, (self.peer, self.process.stdin)),
                                      (_receive, (self.process.stdout, self.peer))):
                        pump = threading.Thread(target=run, args=args, name="model-ssh", daemon=True)
                        pump.start()
                        self.pumps.append(pump)
                else:
                    self.peer.close()
                _active.add(self)
        except BaseException:
            if hasattr(self, "process"):
                self.process.kill()
                self.process.wait()
            self.stream.close()
            self.peer.close()
            raise

    def close(self):
        with _lock:
            if self not in _active:
                return
            _active.remove(self)
        for stream in (self.stream, self.peer):
            with suppress(OSError):
                stream.shutdown(socket.SHUT_RDWR)
            stream.close()
        if self.process.poll() is None:
            with suppress(ProcessLookupError):
                self.process.terminate()
        try:
            self.process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        for pump in self.pumps:
            pump.join(timeout=1)
