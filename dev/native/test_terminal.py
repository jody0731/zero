"""Exercise the actual control terminal and both close directions on each OS."""

import threading

import pytest

from operating_system import InteractiveTerminal, SYSTEM


@pytest.mark.parametrize("close", [True, False])
def test_checkout_terminal_is_interactive_and_exits(tmp_path, monkeypatch, close):
    checkout = (tmp_path / "terminal checkout").resolve()
    checkout.mkdir()
    info = checkout.stat()
    identity = info.st_dev, info.st_ino
    monkeypatch.setenv("ZERO_DESKTOP_START", "internal")
    monkeypatch.setenv("ZERO_CALLER", "internal")
    if SYSTEM == "windows":
        (checkout / "check.cmd").write_text(
            '@if not defined ZERO_DESKTOP_START if not defined ZERO_CALLER echo ZERO-PTY-OK\r\n',
            encoding="ascii")
        command = b".\\check.cmd\r"
    else:
        monkeypatch.setenv("SHELL", "/bin/sh")
        (checkout / "check.sh").write_text(
            'test -t 0 && test -t 1 && test "$(stty size)" = "40 110" && '
            'test -z "$ZERO_DESKTOP_START$ZERO_CALLER" && echo ZERO-PTY-OK\n', encoding="ascii")
        command = b"sh check.sh\r"
    shell = InteractiveTerminal.open(checkout, identity, 84, 24)
    output = bytearray()
    confirmed = threading.Event()

    def monitor():
        try:
            while data := shell.read(16384):
                output.extend(data)
                if b"ZERO-PTY-OK" in output:
                    confirmed.set()
        except BrokenPipeError:
            pass

    reader = threading.Thread(target=monitor, daemon=True)
    reader.start()
    try:
        shell.resize(110, 40)
        shell.write(command)
        assert confirmed.wait(25), bytes(output[-1024:])
        if not close:
            shell.write(b"exit 7\r")
            assert shell.wait(timeout=12) == 7
    finally:
        shell.close()
        reader.join(timeout=5)
    assert not reader.is_alive()
    assert shell.wait(timeout=1) is not None
    checkout.rename(tmp_path / "old")
    checkout.mkdir()
    with pytest.raises(ValueError, match="checkout changed"):
        InteractiveTerminal.open(checkout, identity, 84, 24)


if SYSTEM != "windows":
    @pytest.mark.parametrize("job", ["foreground", "background", "tty"])
    def test_session_ends_continuous_writer_before_draining_output(tmp_path, monkeypatch, job):
        import os
        import select
        import shlex
        import signal
        import sys
        import time

        monkeypatch.setenv("SHELL", "/bin/sh")
        checkout = tmp_path.resolve()
        info = checkout.stat()
        shell = InteractiveTerminal.open(checkout, (info.st_dev, info.st_ino), 80, 25)
        session = shell.child.pid
        group = None
        try:
            # Leave the master's output queue untouched through loss of
            # the supervisor. The writer stays alive even on tty revocation.
            program = """import errno, os, signal, sys, time
signal.signal(signal.SIGHUP, signal.SIG_IGN)
signal.signal(signal.SIGTERM, signal.SIG_IGN)
assert (os.tcgetpgrp(1) == os.getpgrp()) == (sys.argv[1] == "foreground")
os.write(1, b'WRITER-READY')
with open("writer", "w") as entry:
    entry.write(str(os.getpgrp()))
while not os.path.exists("go"):
    time.sleep(0.01)
try:
    # An unread Darwin slave can fill before a 1 KiB write returns.
    # Signal the first write or actual kernel backpressure, then keep
    # producing until the terminal host terminates this group.
    os.set_blocking(1, False)
    try:
        assert os.write(1, b'z' * 1024) > 0
        open("streaming", "w").close()
    except BlockingIOError:
        open("backpressure", "w").close()
    finally:
        os.set_blocking(1, True)
    while True:
        os.write(1, b'z' * 4096)
except OSError as error:
    if sys.platform != "darwin" or error.errno not in (errno.EIO, errno.ENXIO):
        raise
    open("revoked", "w").close()
    time.sleep(30)
"""
            # Keep one short input line. This fixture deliberately leaves the
            # PTY's echo queue unread while waiting for the writer to start.
            (checkout / "writer.py").write_text(program, encoding="utf-8")
            command = shlex.join([sys.executable, "-I", "writer.py"])
            arguments = {"foreground": "foreground", "background": "background &",
                         "tty": "foreground </dev/tty >/dev/tty 2>&1"}
            shell.write(f"{command} {arguments[job]}\r".encode())
            writer = checkout / "writer"
            deadline = time.monotonic() + 8
            while not writer.exists() or not writer.stat().st_size:
                if time.monotonic() >= deadline:
                    ready = select.select([shell.master], [], [], 0)[0]
                    pytest.fail(f"Writer did not start. PTY output {os.read(shell.master, 4096) if ready else b''!r}")
                time.sleep(0.01)
            group = int(writer.read_text(encoding="ascii"))
            assert group not in (session, shell.shell_pid)
            assert group in shell.attached(session, (), terminal=shell.terminal)
            if job == "background":
                shell.write(b"exit\r")
            else:
                shell.child.kill()
            # Darwin reaps the leader only once the unread output drains.
            if SYSTEM == "macos":
                assert select.select([shell.child.stdout], [], [], 3)[0]
            else:
                shell.wait(timeout=3)
            (checkout / "go").touch()
            signals = ("streaming", "backpressure", "revoked")
            while not any((checkout / name).exists() for name in signals):
                assert time.monotonic() < deadline
                time.sleep(0.01)
            if SYSTEM == "linux":
                assert (checkout / "streaming").exists()
            assert shell.attached(session, {group}) == {group}
            output = bytearray(shell.read(1))
            assert output
            assert not shell.attached(session, {group})
            while data := shell.read(4096):
                output.extend(data)
                assert time.monotonic() < deadline
            assert b"WRITER-READY" in output
            if (checkout / "streaming").exists():
                assert b"z" in output.split(b"WRITER-READY", 1)[1]
            assert shell.wait(timeout=3) is not None
        finally:
            if group and shell.attached(session, {group}):
                os.killpg(group, signal.SIGKILL)
            shell.close()
