"""The line between the evals' host and a running throwaway VM: one
file, the standard library only, run on both sides with `python3 -I`.

In the guest, `serve PORT` listens on vsock as root, after vm.py's script
has mounted the layers; the host knows it's up when a connection takes (a
file it wrote would land in the guest's own /var layer). Each
connection is one command: its argv and folder, then its stdin; back come
its stdout and stderr, kept apart, and its exit status. A dropped connection
kills the command's whole process group, so the bash tool's SIGKILL of the
client ends the command in the guest too. With no connection for IDLE
seconds the server exits and the VM powers off (an eval that crashed leaves
no VM behind for long).

On the host, `run CID PORT -- ARGV` is the command as the box hands it to
subprocess: it streams the guest's output to its own stdout and stderr,
passes SIGTERM, SIGINT and SIGHUP on to the command, and ends as the command
did (its exit code, or killed by the same signal).

Prior art: virtme-ng's own `--console` (a vsock console through socat) and
`--ssh` (sshd over vsock). Ours runs one command per connection with exact
exec semantics: ssh with no terminal leaves a command running when its
client is killed.

Frames: a type byte, a 4-byte length, the payload. To the guest: R (the
request, JSON), I (stdin), E (stdin's end), K (a signal number). From it:
O (stdout), e (stderr), X (the exit status, JSON).
"""

import json
import os
import signal
import socket
import struct
import subprocess
import sys
import threading
import time

HEADER = struct.Struct("!cI")
CHUNK = 1 << 16
# Seconds with no connection before the server lets the VM power off
IDLE = 1800
# The signals the client passes on to the command
FORWARDED = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)


def send(sock, kind, data=b"", lock=None):
    frame = HEADER.pack(kind, len(data)) + data
    if lock is None:
        sock.sendall(frame)
        return
    with lock:
        sock.sendall(frame)


def exact(sock, size):
    """`size` bytes from `sock`, or None when it closed first."""
    data = b""
    while len(data) < size:
        part = sock.recv(size - len(data))
        if not part:
            return None
        data += part
    return data


def receive(sock):
    """(kind, payload), or (None, b"") when the connection closed."""
    head = exact(sock, HEADER.size)
    if head is None:
        return None, b""
    kind, size = HEADER.unpack(head)
    data = exact(sock, size) if size else b""
    if data is None:
        return None, b""
    return kind, data


# ------------------------------------------------------------- the guest


class Server:
    def __init__(self, port):
        self.port = port
        self.open = 0
        self.last = time.monotonic()
        self.lock = threading.Lock()

    def serve(self):
        listener = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
        listener.bind((socket.VMADDR_CID_ANY, self.port))
        listener.listen(64)
        threading.Thread(target=self.watch, daemon=True).start()
        while True:
            conn, _ = listener.accept()
            with self.lock:
                self.open += 1
            threading.Thread(target=self.handle, args=(conn,), daemon=True).start()

    def watch(self):
        while True:
            time.sleep(10)
            with self.lock:
                idle = self.open == 0 and time.monotonic() - self.last > IDLE
            if idle:
                os._exit(0)

    def handle(self, conn):
        try:
            run_one(conn)
        except OSError:
            pass
        finally:
            conn.close()
            with self.lock:
                self.open -= 1
                self.last = time.monotonic()


def run_one(conn):
    kind, data = receive(conn)
    # The host's knock to see the server is up sends nothing
    if kind != b"R":
        return
    request = json.loads(data)
    lock = threading.Lock()
    # Set before the exit status goes out: a client gone after it leaves
    # what the command started in the background running, as on the host
    finished = threading.Event()
    try:
        proc = subprocess.Popen(
            request["argv"], cwd=request.get("cwd") or "/",
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, start_new_session=True,
        )
    except OSError as error:
        send(conn, b"e", f"{request['argv'][0]}: {error.strerror}\n".encode())
        send(conn, b"X", json.dumps({"code": 127}).encode())
        return
    pumps = [
        threading.Thread(target=pump, args=(stream, conn, tag, lock))
        for stream, tag in ((proc.stdout, b"O"), (proc.stderr, b"e"))
    ]
    for thread in pumps:
        thread.start()
    threading.Thread(target=listen, args=(conn, proc, finished),
                     daemon=True).start()
    for thread in pumps:
        thread.join()
    code = proc.wait()
    finished.set()
    send(conn, b"X", json.dumps({"code": code}).encode(), lock)


def pump(stream, conn, tag, lock):
    try:
        for part in iter(lambda: stream.read1(CHUNK), b""):
            send(conn, tag, part, lock)
    except OSError:
        pass


def listen(conn, proc, finished):
    """The client's stdin and signals; a client dropped before the end
    kills the group."""
    while True:
        try:
            kind, data = receive(conn)
        except OSError:
            kind = None
        if kind is None:
            if not finished.is_set():
                kill(proc, signal.SIGKILL)
            return
        if kind == b"I":
            try:
                proc.stdin.write(data)
                proc.stdin.flush()
            except OSError:
                pass
        elif kind == b"E":
            try:
                proc.stdin.close()
            except OSError:
                pass
        elif kind == b"K":
            kill(proc, int(data))


def kill(proc, number):
    try:
        os.killpg(proc.pid, number)
    except (ProcessLookupError, PermissionError):
        pass


# -------------------------------------------------------------- the host


def run(cid, port, argv):
    """The command in the guest, as if it ran here: its exit status."""
    sock = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
    sock.connect((cid, port))
    lock = threading.Lock()
    request = {"argv": argv, "cwd": os.getcwd()}
    send(sock, b"R", json.dumps(request).encode(), lock)

    def forward(number, _frame):
        try:
            send(sock, b"K", str(number).encode(), lock)
        except OSError:
            pass

    for number in FORWARDED:
        signal.signal(number, forward)
    threading.Thread(target=feed, args=(sock, lock), daemon=True).start()
    out, err = sys.stdout.buffer, sys.stderr.buffer
    while True:
        kind, data = receive(sock)
        if kind is None:
            return 255
        if kind == b"O":
            out.write(data)
            out.flush()
        elif kind == b"e":
            err.write(data)
            err.flush()
        elif kind == b"X":
            return json.loads(data)["code"]


def feed(sock, lock):
    """This side's stdin to the command, then its end."""
    stdin = sys.stdin.buffer
    try:
        for part in iter(lambda: stdin.read1(CHUNK), b""):
            send(sock, b"I", part, lock)
        send(sock, b"E", b"", lock)
    except (OSError, ValueError):
        pass


def knock(cid, port):
    """True when the server in the guest takes a connection."""
    sock = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
    sock.settimeout(1)
    try:
        sock.connect((cid, port))
    except OSError:
        return False
    finally:
        sock.close()
    return True


def end_as(code):
    """Exit as the command did: killed by its signal, or with its code."""
    if code < 0:
        signal.signal(-code, signal.SIG_DFL)
        os.kill(os.getpid(), -code)
    sys.exit(code)


def main(argv):
    if argv[:1] == ["serve"]:
        Server(int(argv[1])).serve()
    elif argv[:1] == ["run"] and "--" in argv:
        split = argv.index("--")
        end_as(run(int(argv[1]), int(argv[2]), argv[split + 1:]))
    else:
        sys.exit("usage: vm_link.py serve PORT | run CID PORT -- ARGV")


if __name__ == "__main__":
    main(sys.argv[1:])
