"""A private controlling terminal for an ordinary login shell."""

import errno
import os
import pty
import pwd
import select
import signal
import subprocess
import termios
import threading
import time

from operating_system import python_command
from operating_system.terminal import check_directory, environment


# A single-threaded session leader keeps the kernel's foreground group alive
# until the interactive shell exits. Execing the shell in its place would
# erase that identity on a crash, even while a whole pipeline still runs.
START = """
import fcntl, os, signal, sys, termios
fcntl.ioctl(0, termios.TIOCSCTTY, 0)
info = os.stat(".")
if (info.st_dev, info.st_ino) != tuple(map(int, sys.argv[2:])):
    raise SystemExit("The checkout changed.")
pid = os.fork()
if pid == 0:
    os.setpgid(0, 0)
    signal.signal(signal.SIGTTOU, signal.SIG_IGN)
    os.tcsetpgrp(0, os.getpgrp())
    signal.signal(signal.SIGTTOU, signal.SIG_DFL)
    os.write(1, str(os.getpid()).encode() + b"\\n")
    os.dup2(0, 1)
    os.execv(sys.argv[1], [sys.argv[1], "-i"])
_, status = os.waitpid(pid, 0)
try:
    foreground = os.tcgetpgrp(0)
except OSError:
    foreground = 0
os.write(1, str(foreground).encode())
code = os.waitstatus_to_exitcode(status)
os._exit(code if code >= 0 else 128 - code)
"""


class InteractiveTerminal:
    @staticmethod
    def shell():
        shell = os.environ.get("SHELL")
        if shell and os.path.isabs(shell) and os.access(shell, os.X_OK):
            return shell
        return pwd.getpwuid(os.getuid()).pw_shell or "/bin/sh"

    @classmethod
    def available(cls, *, verify):
        if verify:
            master, slave = pty.openpty()
            os.close(slave)
            os.close(master)
        return os.access(cls.shell(), os.X_OK)

    @classmethod
    def open(cls, directory, identity, cols, rows):
        check_directory(directory, identity)
        env = environment()
        shell = cls.shell()
        env.update(SHELL=shell, PWD=str(directory))
        master, slave = pty.openpty()
        try:
            termios.tcsetwinsize(slave, (rows, cols))
            args = [*python_command(), "-S", "-c", START, shell, *map(str, identity)]
            # Only the leader retains the reporting pipe. The shell replaces
            # stdout with the PTY before exec, so its children cannot pin it.
            child = subprocess.Popen(args, stdin=slave, stdout=subprocess.PIPE, stderr=slave,
                                     bufsize=0, start_new_session=True, cwd=directory, env=env)
            try:
                ready = child.stdout.readline(32)
                if not ready.endswith(b"\n"):
                    raise OSError("The interactive shell could not start.")
                return cls(master, child, int(ready), os.ttyname(slave))
            except BaseException:
                child.stdout.close()
                child.kill()
                child.wait()
                raise
        except BaseException:
            os.close(master)
            raise
        finally:
            os.close(slave)

    def __init__(self, master, child, shell_pid, terminal):
        self.master = master
        self.child = child
        self.shell_pid = shell_pid
        self.terminal = terminal
        self.finished = False
        self.lock = threading.Lock()

    def _channel(self):
        with self.lock:
            if self.master is None:
                raise BrokenPipeError("Terminal closed.")
            return os.dup(self.master)

    def read(self, size):
        with self.lock:
            if self.master is None:
                return b""
            fd = os.dup(self.master)
            try:
                report = os.dup(self.child.stdout.fileno())
            except BaseException:
                os.close(fd)
                raise
        try:
            # A surviving command may keep the slave open after shell exit.
            while True:
                ready = select.select([fd, report], [], [], 0.2)[0]
                if report in ready:
                    # Stop the writers first. Each read can expose another
                    # line-discipline buffer, even after the shell has exited.
                    with self.lock:
                        if self.master is None:
                            return b""
                        self._finish(fd)
                    if not select.select([fd], [], [], 0.1)[0]:
                        return b""
                    return os.read(fd, size)
                if fd in ready:
                    return os.read(fd, size)
                with self.lock:
                    if self.master is None:
                        return b""
        except OSError as error:
            if error.errno == errno.EIO:
                return b""
            raise
        finally:
            os.close(report)
            os.close(fd)

    def write(self, data):
        fd = self._channel()
        try:
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view):]
        finally:
            os.close(fd)

    def resize(self, cols, rows):
        fd = self._channel()
        try:
            termios.tcsetwinsize(fd, (rows, cols))
        finally:
            os.close(fd)

    def wait(self, timeout=None):
        return self.child.wait(timeout=timeout)

    def _drain(self, groups):
        # Shell job control can give a pipeline a different group. The
        # leader may exit before its peers, so identify surviving members
        # by session as well as group before every escalation.
        for action, grace in ((signal.SIGHUP, 0.35), (signal.SIGTERM, 0.25), (signal.SIGKILL, 2)):
            live = self.attached(self.child.pid, groups)
            if not live:
                return
            for group in live:
                try:
                    os.killpg(group, action)
                except ProcessLookupError:
                    pass
            deadline = time.monotonic() + grace
            while time.monotonic() < deadline:
                if not self.attached(self.child.pid, groups):
                    return
                time.sleep(0.025)
        if self.attached(self.child.pid, groups):
            raise TimeoutError("Foreground terminal work did not exit.")

    def _finish(self, master):
        """Serialize foreground retirement with both EOF and explicit close."""
        if self.finished:
            return
        groups = {self.shell_pid}
        try:
            foreground = os.tcgetpgrp(master)
        except OSError:
            foreground = 0
        if foreground > 0:
            groups.add(foreground)
        self._drain(groups)
        # Darwin waits for the master to drain its output queue during
        # session leader exit. The report (or pipe EOF on death) comes first.
        if not select.select([self.child.stdout], [], [], 2)[0]:
            raise TimeoutError("Terminal supervisor did not finish reporting.")
        last = int(self.child.stdout.read(32) or b"0")
        # Leader death can clear the controlling device number too. Within
        # the original SID, descriptors for either the slave or /dev/tty
        # still identify attached jobs. Fully redirected jobs can survive.
        survivors = self.attached(self.child.pid, {last} if last > 0 else (), terminal=self.terminal)
        if survivors:
            self._drain(survivors)
        self.finished = True

    def close(self):
        with self.lock:
            if self.master is None:
                return
            try:
                self._finish(self.master)
            finally:
                self.child.stdout.close()
                os.close(self.master)
                self.master = None
        # A reader can hold the last duplicate while waiting for the lock.
        self.child.wait(timeout=2)
