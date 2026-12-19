"""A private local named pipe hands one Winsock stream to its identified peer.

The kernel duplicates the socket into the named process. A parked connection
then shares the selector with every other waiter, without a pipe relay thread.
"""

import ctypes as c
from ctypes import wintypes as w
import hashlib
import os
import socket
import time

from operating_system.windows import api, process_identity


socket_limit = None
owner = api.user_sid
FILE_FLAG_FIRST_PIPE_INSTANCE = 0x00080000
FILE_FLAG_OVERLAPPED = 0x40000000
PIPE_ACCESS_DUPLEX, PIPE_REJECT_REMOTE_CLIENTS = 3, 8
ERROR_IO_PENDING, ERROR_PIPE_CONNECTED, ERROR_PIPE_BUSY = 997, 535, 231
DWORD = w.DWORD
PIPE_BUFFER = 4096
create_pipe = api.function(api.kernel, "CreateNamedPipeW", w.HANDLE, w.LPCWSTR,
                           *([DWORD] * 6), api.POINTER)
connect_pipe = api.function(api.kernel, "ConnectNamedPipe", w.BOOL, w.HANDLE, api.POINTER)
wait_pipe = api.function(api.kernel, "WaitNamedPipeW", w.BOOL, w.LPCWSTR, DWORD)
complete = api.function(api.kernel, "GetOverlappedResult", w.BOOL,
                        w.HANDLE, api.POINTER, api.DWORD_PTR, w.BOOL)
cancel = api.function(api.kernel, "CancelIoEx", w.BOOL, w.HANDLE, api.POINTER)
client_pid = api.function(api.kernel, "GetNamedPipeClientProcessId", w.BOOL, w.HANDLE, api.DWORD_PTR)
server_pid = api.function(api.kernel, "GetNamedPipeServerProcessId", w.BOOL, w.HANDLE, api.DWORD_PTR)
read_file = api.function(api.kernel, "ReadFile", w.BOOL, w.HANDLE, api.POINTER, DWORD,
                         api.DWORD_PTR, api.POINTER)
write_file = api.function(api.kernel, "WriteFile", w.BOOL, w.HANDLE, api.POINTER, DWORD,
                          api.DWORD_PTR, api.POINTER)


def socket_path(home):
    return os.path.join(os.path.join(home, "run"), "zero.sock")


def run_folder(home):
    # The transport hashes the path into a fixed-length per-home pipe name.
    return home / "run"


def pipe_name(path):
    canonical = os.path.normcase(os.path.realpath(path))
    key = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:32]
    return rf"\\.\pipe\zero-{key}"


def _operation(handle, function, args, timeout):
    operation = api.Overlapped(event=api.handle(api.create_event(None, True, False, None)))
    amount = w.DWORD()
    try:
        if not function(handle, *args, c.byref(operation)):
            error = c.get_last_error()
            if function is connect_pipe and error == ERROR_PIPE_CONNECTED:
                return 0
            if error != ERROR_IO_PENDING:
                raise c.WinError(error)
            milliseconds = 0xFFFFFFFF if timeout is None else max(1, min(60000, int(timeout * 1000)))
            result = api.wait_for(operation.event, milliseconds)
            if result != 0:
                cancel(handle, c.byref(operation))
                # The OVERLAPPED and buffer must remain live until cancellation is complete.
                if complete(handle, c.byref(operation), c.byref(amount), True):
                    return amount.value
                if result == 258:
                    raise TimeoutError("The local connection deadline expired.")
                raise c.WinError(c.get_last_error())
        api.checked(complete(handle, c.byref(operation), c.byref(amount), True))
        return amount.value
    finally:
        api.close_handle(operation.event)


def _write(handle, data, timeout):
    buffer = c.create_string_buffer(data)
    if _operation(handle, write_file, (buffer, len(data), None), timeout) != len(data):
        raise ConnectionError("Incomplete local handle transfer.")


def _read(handle, length, timeout):
    buffer = c.create_string_buffer(length)
    read = 0
    while read < length:
        count = _operation(handle, read_file, (c.byref(buffer, read), length - read, None), timeout)
        if not count:
            raise ConnectionError("Local handle transfer closed.")
        read += count
    return buffer.raw


def _identity(handle, method):
    pid = DWORD()
    api.checked(method(handle, c.byref(pid)))
    identity = process_identity.identity(pid.value)
    if identity.owner != owner():
        raise PermissionError("Local pipe belongs to another user.")
    return identity


class Connection(socket.socket):
    def __init__(self, stream, identity):
        super().__init__(fileno=stream.detach())
        self.identity = identity


def peer(connection):
    expected = connection.identity
    if process_identity.identity(expected.pid) != expected:
        raise process_identity.PeerRefused(process_identity.UNVERIFIED_PROCESS)
    return expected.pid, expected.owner


def listener_pid(path):
    with connect(path, 1) as conn:
        return peer(conn)[0]


def connect(path, timeout):
    name = pipe_name(path)
    deadline = None if timeout is None else time.monotonic() + timeout
    while True:
        # Identification is sufficient for the server to check our process.
        pipe = api.create_file(name, 0xC0000000, 0, None, 3,
                               FILE_FLAG_OVERLAPPED | 0x00110000, None)
        if pipe != api.INVALID:
            break
        if c.get_last_error() != ERROR_PIPE_BUSY:
            raise c.WinError(c.get_last_error())
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError("Local pipe is busy.")
        wait_pipe(name, 25)
    try:
        identity = _identity(pipe, server_pid)
        size = int.from_bytes(_read(pipe, 4, timeout), "little")
        if not 0 < size <= PIPE_BUFFER:
            raise ConnectionError("Invalid local handle transfer.")
        stream = socket.fromshare(_read(pipe, size, timeout))
        try:
            _write(pipe, b"1", timeout)
            return Connection(stream, identity)
        finally:
            stream.close()
    finally:
        api.close_handle(pipe)


class Listener:
    def __init__(self, path):
        self.name = pipe_name(path)
        self.pipe = self.instance(first=True)

    def instance(self, *, first=False):
        flags = PIPE_ACCESS_DUPLEX | FILE_FLAG_OVERLAPPED
        if first:
            flags |= FILE_FLAG_FIRST_PIPE_INSTANCE
        with api.owner_only() as attrs:
            return api.handle(create_pipe(self.name, flags, PIPE_REJECT_REMOTE_CLIENTS,
                                          255, PIPE_BUFFER, PIPE_BUFFER, 0, attrs))

    def accept(self):
        pipe = self.pipe
        _operation(pipe, connect_pipe, (), 0.2)
        # Maintain ownership of the name continuously, including between accepts.
        self.pipe = self.instance()
        try:
            identity = _identity(pipe, client_pid)
            if process_identity.in_command_tree(identity.pid, os.getpid()):
                raise PermissionError(process_identity.COMMAND_REFUSED)
            local, remote = socket.socketpair()
            with local, remote:
                share = remote.share(identity.pid)
                _write(pipe, len(share).to_bytes(4, "little") + share, 1)
                if _read(pipe, 1, 1) != b"1" or _identity(pipe, client_pid) != identity:
                    raise PermissionError(process_identity.UNVERIFIED_PROCESS)
                return Connection(local, identity), self.name
        except OSError as error:
            # One disappearing or refused client cannot close the listener.
            raise TimeoutError("Client left during connection.") from error
        finally:
            api.close_handle(pipe)

    def close(self):
        api.close_handle(self.pipe)


def listen(path, backlog=255):
    return Listener(path)


def remove(path):
    # Closing the last handle releases the pipe name.
    return
