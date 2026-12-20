"""One detached host per verified terminal. The private stream owns its lifetime."""

import base64
import json
from pathlib import Path
import queue
import sys
import threading

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from client.connection import Connection, ProtocolError
from client.local import ClientPaths
from operating_system import InteractiveTerminal
from protocol.messages import request


class Bridge:
    def __init__(self, channel, shell):
        self.channel = channel
        self.shell = shell
        self.writes = threading.Lock()
        self.input = queue.Queue(1024)
        self.ready = threading.Condition()
        self.stopped = False
        self.drained = threading.Event()
        self.offset = 0
        self.rendered = 0

    def send(self, kind, **fields):
        frame = (json.dumps(dict(kind=kind, **fields)) + "\n").encode()
        with self.writes:
            self.channel.conn.sendall(frame)

    def stop(self):
        with self.ready:
            owner = not self.stopped
            self.stopped = True
            self.ready.notify_all()
        if owner:
            try:
                self.shell.close()
            finally:
                self.drained.set()
        else:
            # The output pump may reach EOF before the foreground group exits.
            self.drained.wait()

    def keyboard(self):
        try:
            while True:
                data = self.input.get()
                self.shell.write(data)
                self.send("written")
        except OSError:
            self.stop()

    def commands(self, events):
        try:
            for event in events:
                kind = event["kind"]
                if kind == "input":
                    self.input.put_nowait(base64.b64decode(event["data"], validate=True))
                elif kind == "resize":
                    self.shell.resize(event["cols"], event["rows"])
                elif kind == "ack":
                    with self.ready:
                        self.rendered = event["offset"]
                        self.ready.notify_all()
                elif kind == "ping":
                    self.send("ping")
                else:
                    break
        except (OSError, ValueError, ProtocolError, queue.Full):
            pass
        finally:
            self.stop()

    def pump(self, events):
        threading.Thread(target=self.keyboard, daemon=True).start()
        threading.Thread(target=self.commands, args=(events,), daemon=True).start()
        try:
            while True:
                with self.ready:
                    self.ready.wait_for(lambda: self.stopped or self.offset - self.rendered < 256 * 1024)
                    if self.stopped:
                        break
                    available = 256 * 1024 - (self.offset - self.rendered)
                data = self.shell.read(min(16 * 1024, available))
                if not data:
                    break
                with self.ready:
                    self.offset += len(data)
                self.send("data", data=base64.b64encode(data).decode("ascii"))
        except OSError:
            pass
        finally:
            self.stop()
        self.send("exit", code=self.shell.wait(timeout=5))


def main():
    admission = json.loads(sys.stdin.buffer.read(4096))
    connection = Connection(ClientPaths(), source="web", relayed=True)
    with connection.stream(request("terminal/host", **admission)) as channel:
        events = iter(channel)
        start = next(events)
        if start.get("kind") != "start":
            raise ValueError("Terminal admission failed.")
        shell = InteractiveTerminal.open(**{k: start[k] for k in ("directory", "identity", "cols", "rows")})
        try:
            Bridge(channel, shell).pump(events)
        finally:
            shell.close()


if __name__ == "__main__":
    try:
        main()
    except (OSError, ProtocolError, StopIteration, ValueError):
        raise SystemExit(1)
