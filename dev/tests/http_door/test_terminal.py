"""Exercise the complete web admission, host, worktree lease and reconnect path."""

import base64
import json
from pathlib import Path
import subprocess
import time

import pytest

from client.connection import Connection, ProtocolError
from components.terminals.service import CHUNK, WINDOW, Terminal, Terminals
from helpers import server_process
from server.services import Principal, Refused
from test_http_door import door, paired, read_events, send


def encode(data):
    return base64.b64encode(data).decode("ascii")


def test_acknowledgements_release_only_whole_frames_and_bound_both_pipes():
    terminal = Terminal("document", "terminal", {}, None, (80, 24))
    chunk = {"kind": "data", "data": encode(b"A" * CHUNK)}
    for _ in range(WINDOW // CHUNK):
        terminal.receive(chunk)
        terminal.apply("terminal/input", chunk)
    assert terminal.pending == terminal.total == WINDOW
    with pytest.raises(Refused):
        terminal.apply("terminal/input", chunk)
    with pytest.raises(Refused):
        terminal.receive(chunk)
    for offset in [-1, True, 1, WINDOW + 1]:
        with pytest.raises(Refused):
            terminal.apply("terminal/ack", {"offset": offset})
    terminal.apply("terminal/ack", {"offset": CHUNK})
    terminal.receive(chunk)
    assert terminal.output[0]["seq"] == 2 and terminal.output[-1]["offset"] == WINDOW + CHUNK
    assert terminal.next_command() == {"kind": "ack", "offset": CHUNK}
    assert terminal.next_command() == {"kind": "input", "data": chunk["data"]}
    terminal.receive({"kind": "written"})
    terminal.apply("terminal/input", chunk)
    assert terminal.pending == WINDOW
    terminal.last_seen = 0
    assert terminal.next_command()["kind"] == "close"


def test_no_command_injection_volatile_or_model_access(door, paths, tmp_path, monkeypatch):
    service = Terminals()
    assert set(service.volatile_replies) == set(service.messages())
    for principal in (Principal(), Principal(relayed=True)):
        for command in service.messages().values():
            with pytest.raises(Refused, match="human"):
                command({"source": "web"}, principal)
    assert send(door, "POST", "/api/terminals", {})[0].status == 401
    with server_process(paths, tmp_path, []):
        client = Connection(paths)
        sid = client.start("Terminal", workspace=str(tmp_path / "work"))["session"]
        opening = dict(message="terminal/open", document="document", terminal="terminal",
                       directory=str(tmp_path / "work"), session=sid, id="one", cols=80, rows=30)
        with pytest.raises(ProtocolError, match="human"):
            client.call(opening)
        for field, value in (("directory", str(tmp_path)), ("cols", False), ("rows", 601),
                             ("command", "ls"), ("env", {"VAR": "value"})):
            response, raw = paired(door, "POST", "/api/request", {**opening, field: value})
            assert response.status == 200 and not json.loads(raw)["ok"]
        for name in ("terminal/host", "terminal/watch"):
            response, _ = paired(door, "POST", "/api/request", {"message": name})
            assert response.status == 400
        admissions = []
        monkeypatch.setattr("apps.http_door.door.launch_host",
                            lambda script, home, entry: admissions.append(entry))
        for i in range(9):
            entry = dict(opening, id=str(i), terminal="terminal" + str(i))
            reply = json.loads(paired(door, "POST", "/api/request", entry)[1])
            assert "ticket" not in reply and reply["ok"] == (i < 8)
            assert json.loads(paired(door, "POST", "/api/request", entry)[1]) == reply
        assert len(admissions) == 8
        assert not any("terminal/" in path.read_text(encoding="utf-8") for path in paths.sessions.glob("*.jsonl"))


@pytest.mark.parametrize("killed", [None, "shell", "supervisor", "supervisor-tty"])
def test_live_terminal_lease_replay_and_close(door, paths, tmp_path, monkeypatch, killed):
    monkeypatch.setenv("SHELL", "/bin/sh")
    with server_process(paths, tmp_path, []):
        repo = tmp_path / "work"
        for args in (["init", "-b", "main"], ["-c", "user.name=Test", "-c", "user.email=t@example.com",
                                              "commit", "--allow-empty", "-m", "test"]):
            subprocess.run(["git", "-C", str(repo), *args], check=True)
        client = Connection(paths)
        sid = client.start("Managed", workspace=str(repo), worktree=True)["session"]
        folder = client.call({"message": "workspace/checkout", "session": sid})["directory"]
        def records():
            return {file.name: file.read_bytes() for file in paths.sessions.glob("*.jsonl")}

        before = records()
        target = dict(document="document", terminal="terminal")
        door.ensure = lambda: pytest.fail("Launcher discovery on an admitted terminal")

        def control(action, **fields):
            response, data = paired(door, "POST", "/api/request", {
                "message": "terminal/" + action, **target, "id": action, **fields,
            })
            reply = json.loads(data)
            assert response.status == 200 and reply["ok"], reply
            return reply

        opened = control("open", directory=folder, session=sid, cols=120, rows=40)
        assert "ticket" not in opened
        target["epoch"] = opened["epoch"]
        with pytest.raises(ProtocolError, match="terminal"):
            client.call({"message": "session/cleanup_worktree", "session": sid, "id": "busy"})

        def receive(after, marker):
            conn, reply = paired(door, "POST", "/api/terminals", {
                "document": "document", "positions": {"terminal": {"epoch": opened["epoch"], "seq": after}},
            }, read=False)
            text = bytearray()

            def reached(kind, frame):
                assert kind == "terminal" and frame["kind"] != "exit", frame
                if frame["kind"] == "data":
                    text.extend(base64.b64decode(frame["data"]))
                return marker in text

            try:
                data = read_events(reply, reached)
                return bytes(text), [event for _, event in data if event["kind"] == "data"]
            finally:
                reply.close()
                conn.close()

        command = encode(b"printf 'ready-%s\\n' $((21*2)); pwd; stty size; printf 'end-%s\\n' $((2+2))\r")
        control("input", data=command)
        control("input", data=command)
        text, frames = receive(0, b"end-4")
        assert text.count(b"ready-42") == 1 and b"40 120" in text
        assert Path(folder).name.encode() in text
        assert frames == receive(0, b"end-4")[1]
        last = frames[-1]
        control("ack", offset=last["offset"])
        control("resize", cols=100, rows=22)
        control("input", data=encode(b"stty size; printf 'done-%s\\n' $((9*2))\r"), id="second")
        text, tail = receive(last["seq"], b"done-18")
        assert b"22 100" in text and b"ready-42" not in text and tail[0]["seq"] == last["seq"] + 1
        control("ack", id="second-ack", offset=tail[-1]["offset"])
        # More than two output windows, including a multi-byte character that
        # can straddle a PTY read. Reconnect after successive rendered offsets.
        control("input", id="bulk", data=encode(
            b"printf '%0550000d' 1; printf '\\342\\230\\203 finished-%s\\n' $((5*6))\r"))
        output = bytearray()
        offset, seq = tail[-1]["offset"], tail[-1]["seq"]
        with paired(door, "POST", "/api/terminals", {
            "document": "document", "positions": {"terminal": {"epoch": opened["epoch"], "seq": seq}},
        }, read=False)[1] as stream:
            while b"finished-30" not in output:
                frames = read_events(stream, lambda _, event: event.get("kind") == "data")
                frame = frames[-1][1]
                chunk = base64.b64decode(frame["data"])
                output.extend(chunk)
                offset += len(chunk)
                seq += 1
                assert (frame["offset"], frame["seq"]) == (offset, seq)
                control("ack", id=f"offset-{offset}", offset=offset)
        assert b"0" * 549999 + "1☃ finished-30".encode() in output
        if killed:
            import os
            import shlex
            import signal
            import sys
            from operating_system import InteractiveTerminal

            # Keep the slave open after an abrupt shell exit. The terminal host
            # must detect that exit independently of EOF or a browser close.
            program = """import os, signal, time
signal.signal(signal.SIGHUP, signal.SIG_IGN)
signal.signal(signal.SIGTERM, signal.SIG_IGN)
assert os.tcgetpgrp(0) == os.getpgrp()
print()
print("foreground", os.getpid(), os.getppid(), os.getsid(0), "ready", flush=True)
time.sleep(20)
"""
            line = shlex.join([sys.executable, "-c", program])
            if killed == "supervisor-tty":
                line += " </dev/tty >/dev/tty 2>&1"
            control("input", data=encode((line + "\r").encode()), id="foreground")
            text, _ = receive(seq, b" ready\r\n")
            report, = [line for line in text.splitlines() if line.startswith(b"foreground ")]
            pid, parent, session = map(int, report.split()[1:4])
            group = os.getpgid(pid)
            assert group != os.getpgid(parent) and os.getsid(parent) == session
            if killed == "supervisor-tty":
                assert all(Path(f"/proc/{pid}/fd/{fd}").samefile("/dev/tty") for fd in range(3))
            os.kill(parent if killed == "shell" else session, signal.SIGKILL)
        else:
            control("close")
        deadline = time.monotonic() + 10
        while client.call({"message": "server/hello"})["busy_with"].get("terminals"):
            assert time.monotonic() < deadline
            time.sleep(0.05)
        if killed:
            if InteractiveTerminal.attached(session, {group}):
                os.killpg(group, signal.SIGKILL)
                pytest.fail("Checkout lease released with a live foreground process")
        assert records() == before
        client.call({"message": "session/cleanup_worktree", "session": sid, "id": "clean"})
        assert not Path(folder).exists()


def test_watch_only_renews_confirmed_epochs_and_replays_late_first_frame():
    from core.attribution import DEFAULT_USER_ACTOR

    service = Terminals()
    actor = Principal(relayed=True, actor=DEFAULT_USER_ACTOR)
    first, late = (Terminal("document", key, {}, None, (80, 24)) for key in ("terminalA", "terminalB"))
    for record in (first, late):
        service.active["document", record.terminal] = record
        record.receive({"kind": "data", "data": encode(b"prompt")})
        record.last_seen = 0

    def stream(entries):
        positions = {terminal.terminal: {"epoch": epoch, "seq": seq} for terminal, epoch, seq in entries}
        request = {"source": "web", "document": "document", "positions": positions}
        frames = []

        def capture(frame):
            frames.append(frame)
            service.stopping = True

        service.stopping = False
        service.watch(None, request, None, actor, capture)
        return frames

    assert stream([(first, first.epoch, 0)]) == list(first.output)
    assert late.last_seen == 0 and first.last_seen > 0
    assert stream([(late, first.epoch, 0)])[0]["kind"] == "expired"
    assert late.last_seen == 0
    assert stream([(first, first.epoch, 1), (late, late.epoch, 0)]) == list(late.output)
    first.last_seen = 0
    stream([(late, late.epoch, 0)])
    assert first.next_command() == {"kind": "close"}


@pytest.mark.parametrize("crash", [False, True])
def test_pty_drains_foreground_that_ignores_hangup_before_return(tmp_path, monkeypatch, crash):
    import os
    import signal
    import sys
    from operating_system import InteractiveTerminal

    monkeypatch.setenv("SHELL", "/bin/sh")
    info = tmp_path.stat()
    shell = InteractiveTerminal.open(tmp_path, (info.st_dev, info.st_ino), 80, 25)
    ready = tmp_path / "ready"
    try:
        shell.write(f"""{sys.executable} -c 'import os, signal, time
signal.signal(signal.SIGHUP, signal.SIG_IGN)
signal.signal(signal.SIGTERM, signal.SIG_IGN)
print("first tail", flush=True)
open("ready","w").write(str(os.getpid()))
while not os.path.exists("again"):
    time.sleep(0.01)
print("late output", flush=True)
open("late","w").close()
time.sleep(20)'\r""".encode())
        deadline = time.monotonic() + 5
        while not ready.exists() or not ready.stat().st_size:
            assert time.monotonic() < deadline
            time.sleep(0.02)
        pid = int(ready.read_text())
        foreground = os.tcgetpgrp(shell.master)
        assert os.getpgid(pid) == foreground != shell.child.pid
        assert os.getsid(pid) == shell.child.pid
        if crash:
            os.kill(shell.shell_pid, signal.SIGKILL)
            shell.wait(timeout=3)
            assert os.tcgetpgrp(shell.master) == 0
            assert shell.attached(shell.child.pid, {foreground})
            tail = shell.read(1)
            # The final read phase begins only after the writer is gone.
            assert not shell.attached(shell.child.pid, {foreground})
            (tmp_path / "again").touch()
            while data := shell.read(32):
                tail += data
            assert tail.endswith(b"first tail\r\n"), tail
            assert not (tmp_path / "late").exists()
    finally:
        shell.close()
    assert shell.child.poll() is not None
    assert not shell.attached(shell.child.pid, {foreground})


def test_subscription_membership_close_retry_and_bounded_scrollback():
    script = Path(__file__).parents[3] / "apps/web_ui/terminal.js"
    body = """
import assert from 'node:assert/strict';
const window = { addEventListener() {} };
let nextId = 0;
const newId = () => String(++nextId);
const closes = [];
async function change(message, fields) {
  assert.equal(message, "terminal/close");
  closes.push(fields);
  if (closes.length === 1) throw Error("lost close");
}
const streams = [];
function fetch(url, options) {
  streams.push({ ...JSON.parse(options.body), signal: options.signal });
  return new Promise(() => {});
}
const page =""" + script.read_text(encoding="utf-8").split("const page =", 1)[1] + """
let disposed = 0, removed = 0, disconnected = 0;
function add(session) {
  const view = { id: session, session, seq: 0, epoch: session, rendered: 0, ack: 0,
    terminal: { dispose() { disposed++; }, options: {}, writeln() {} },
    observer: { disconnect() { disconnected++; } },
    frame: { dataset: {}, remove() { removed++; } } };
  terminals.set(session, view);
  subscribe();
  return view;
}
const first = add("first");
first.seq = 4;
const second = add("second");
assert.equal(streams[0].signal.aborted, true);
assert.deepEqual(streams.at(-1).positions, {
  first: { seq: 4, epoch: "first" }, second: { seq: 0, epoch: "second" },
});
release("second");
assert.deepEqual(Object.keys(streams.at(-1).positions), ["first"]);
await new Promise(resolve => setTimeout(resolve, 300));
assert.equal(closes.length, 2);
assert.deepEqual(closes[0], closes[1]);
for (let i = 0; i < 100; i++) end(add("past" + i), "Done");
assert.equal(terminals.size, 9);
assert.deepEqual(active(), [first]);
assert.equal(disposed, 93);
assert.equal(removed, disposed);
assert.ok(disconnected >= disposed);
"""
    subprocess.run(["node", "--input-type=module", "-"], input=body, text=True, check=True, timeout=10)


@pytest.mark.parametrize("lost_supervisor", [False, True])
def test_pty_close_preserves_a_deliberately_detached_job(tmp_path, monkeypatch, lost_supervisor):
    import os
    import signal
    from operating_system import InteractiveTerminal

    monkeypatch.setenv("SHELL", "/bin/bash")
    info = tmp_path.stat()
    shell = InteractiveTerminal.open(tmp_path, (info.st_dev, info.st_ino), 80, 25)
    ready = tmp_path / "detached"
    pid = None
    try:
        shell.write(b"sleep 15 </dev/null >/dev/null 2>&1 & pid=$!; disown; echo $pid >detached\r")
        deadline = time.monotonic() + 5
        while not ready.exists() or not ready.stat().st_size:
            assert time.monotonic() < deadline
            time.sleep(0.02)
        pid = int(ready.read_text())
        assert os.getpgid(pid) == pid != os.tcgetpgrp(shell.master)
        if lost_supervisor:
            shell.child.kill()
            shell.wait(timeout=3)
        shell.close()
        assert shell.attached(shell.child.pid, {pid})
    finally:
        shell.close()
        if pid and shell.attached(shell.child.pid, {pid}):
            os.kill(pid, signal.SIGKILL)


def test_pty_alias_in_a_new_session_is_outside_the_terminal_lease(tmp_path, monkeypatch):
    import os
    import shlex
    import signal
    import sys
    from operating_system import InteractiveTerminal

    monkeypatch.setenv("SHELL", "/bin/sh")
    info = tmp_path.stat()
    shell = InteractiveTerminal.open(tmp_path, (info.st_dev, info.st_ino), 80, 25)
    ready = tmp_path / "detached"
    pid = None
    try:
        program = """import subprocess
child = subprocess.Popen(["sleep", "15"], start_new_session=True)
with open("detached", "w") as report:
    report.write(str(child.pid))
child.wait()
"""
        line = shlex.join([sys.executable, "-c", program])
        shell.write((line + " </dev/tty >/dev/tty 2>&1\r").encode())
        deadline = time.monotonic() + 5
        while not ready.exists() or not ready.stat().st_size:
            assert time.monotonic() < deadline
            time.sleep(0.01)
        pid = int(ready.read_text())
        assert os.getsid(pid) == pid != shell.child.pid
        assert Path(f"/proc/{pid}/fd/1").samefile("/dev/tty")
        shell.child.kill()
        shell.wait(timeout=3)
        shell.close()
        assert shell.attached(pid, {pid}) == {pid}
    finally:
        shell.close()
        if pid and shell.attached(pid, {pid}):
            os.kill(pid, signal.SIGKILL)


def test_pty_delivers_completed_tail_after_full_ack_window(tmp_path, monkeypatch):
    import queue
    import sys
    import threading
    from types import SimpleNamespace
    from apps.http_door.terminal_host import Bridge
    from operating_system import InteractiveTerminal

    # No prompt or terminal echo. Exactly 5,012 bytes remain when the
    # bridge stops reading until the renderer acknowledges its window.
    writer = tmp_path / "writer"
    writer.write_text(f"""#!{sys.executable}
import sys
sys.stdout.buffer.write(b'x' * {WINDOW} + b'y' * 5000 + b'FINAL-RESULT')
""", encoding="utf-8")
    writer.chmod(0o700)
    monkeypatch.setenv("SHELL", str(writer))
    info = tmp_path.stat()
    shell = InteractiveTerminal.open(tmp_path, (info.st_dev, info.st_ino), 80, 25)
    events = queue.Queue()
    full = threading.Event()
    output = bytearray()
    exits = []

    def receive(raw):
        frame = json.loads(raw)
        if frame["kind"] == "exit":
            exits.append(frame["code"])
        else:
            output.extend(base64.b64decode(frame["data"]))
            if len(output) == WINDOW:
                full.set()

    bridge = Bridge(SimpleNamespace(conn=SimpleNamespace(sendall=receive)), shell)
    pump = threading.Thread(target=bridge.pump, args=(iter(events.get, None),), daemon=True)
    pump.start()
    try:
        assert full.wait(5)
        assert shell.wait(timeout=5) == 0
        assert len(output) == WINDOW == 256 * 1024
        events.put({"kind": "ack", "offset": WINDOW})
        pump.join(timeout=5)
        assert not pump.is_alive() and exits == [0]
        assert len(output) == 267_156 and output.endswith(b"FINAL-RESULT")
        assert output == b"x" * WINDOW + b"y" * 5000 + b"FINAL-RESULT"
    finally:
        events.put(None)
        bridge.stop()
        bridge.input.put_nowait(b"")
        pump.join(timeout=5)
