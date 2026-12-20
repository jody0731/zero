"""A private ConPTY. The output pump stays alive through ClosePseudoConsole."""

from contextlib import ExitStack
import ctypes as c
from ctypes import wintypes as w
import msvcrt
import os
from pathlib import Path
import queue
import subprocess
import threading

from operating_system.terminal import check_directory, environment
from operating_system.windows import api, job


create_console = api.function(api.kernel, "CreatePseudoConsole", c.c_long, w.DWORD, w.HANDLE,
                              w.HANDLE, w.DWORD, api.POINTER)
resize_console = api.function(api.kernel, "ResizePseudoConsole", c.c_long, w.HANDLE, w.DWORD)
close_console = api.function(api.kernel, "ClosePseudoConsole", None, w.HANDLE)


def size(cols, rows):
    # COORD has two consecutive SHORT members passed by value.
    return (rows << 16) | cols


def checked(result):
    if result < 0:
        raise OSError(f"ConPTY failed (HRESULT 0x{result & 0xffffffff:08X}).")


def shell_path():
    return Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"


def launch(directory, identity, console, group):
    shell = str(shell_path())
    text = c.create_unicode_buffer(subprocess.list2cmdline([shell, "-NoLogo"]))
    flags = job.EXTENDED_STARTUPINFO_PRESENT | job.CREATE_UNICODE_ENVIRONMENT
    env = job.environment_block(environment().items())
    child = job.Child()
    with job.attributes(group, (), None, console=console) as attributes:
        # Explicit null standard handles keep the parent's redirected pipes
        # out of the new console (microsoft/terminal issue 11276).
        startup = job.Startup(size=c.sizeof(job.Startup), flags=job.STARTF_USESTDHANDLES,
                              attributes=attributes)
        check_directory(directory, identity)
        api.checked(job.create_process(shell, text, None, None, False, flags, env, str(directory),
                                         c.byref(startup), c.byref(child)))
    api.close_handle(child.thread)
    return child.handle


class InteractiveTerminal:
    @staticmethod
    def open_console(cleanup, cols, rows):
        with ExitStack() as remote:
            source, writer = os.pipe()
            remote.callback(os.close, source)
            cleanup.callback(os.close, writer)
            reader, target = os.pipe()
            remote.callback(os.close, target)
            cleanup.callback(os.close, reader)
            console = w.HANDLE()
            checked(create_console(size(cols, rows), msvcrt.get_osfhandle(source),
                                   msvcrt.get_osfhandle(target), 0, c.byref(console)))
            cleanup.callback(close_console, console)
        return reader, writer, console

    @classmethod
    def available(cls, *, verify):
        if verify:
            with ExitStack() as cleanup:
                cls.open_console(cleanup, 80, 24)
        return shell_path().is_file()

    @classmethod
    def open(cls, directory, identity, cols, rows):
        check_directory(directory, identity)
        with ExitStack() as cleanup:
            reader, writer, console = cls.open_console(cleanup, cols, rows)
            group = job.allocate()
            cleanup.callback(job.release, group)
            process = launch(directory, identity, console, group)
            cleanup.callback(api.close_handle, process)
            terminal = cls(reader, writer, console, group, process)
            cleanup.pop_all()
            return terminal

    def __init__(self, reader, writer, console, group, process):
        self.writer = writer
        self.console = console
        self.group = group
        self.lock = threading.Lock()
        self.stopped = threading.Event()
        self.done = threading.Event()
        self.code = 1
        self.chunks = queue.Queue(2)
        self.remaining = b""
        self.pump = threading.Thread(target=self._drain, args=(reader,), daemon=True)
        self.pump.start()
        threading.Thread(target=self._reap, args=(process,), daemon=True).start()

    def _deliver(self, data):
        while not self.stopped.is_set():
            try:
                self.chunks.put(data, timeout=0.1)
                break
            except queue.Full:
                continue

    def _drain(self, reader):
        try:
            while data := os.read(reader, 16384):
                self._deliver(data)
        except OSError:
            pass
        finally:
            os.close(reader)
            self._deliver(b"")

    def _reap(self, process):
        try:
            api.wait_for(process, job.INFINITE)
            code = w.DWORD()
            if job.exit_code(process, c.byref(code)):
                self.code = code.value
        finally:
            api.close_handle(process)
            with self.lock:
                group, self.group = self.group, None
                console, self.console = self.console, None
                os.close(self.writer)
            try:
                job.release(group)
            finally:
                close_console(console)
                self.done.set()

    def read(self, size):
        while not self.remaining:
            if self.stopped.is_set():
                return b""
            try:
                self.remaining = self.chunks.get(timeout=0.1)
            except queue.Empty:
                continue
            if not self.remaining:
                return b""
        data, self.remaining = self.remaining[:size], self.remaining[size:]
        return data

    def write(self, data):
        with self.lock:
            if not self.console:
                raise BrokenPipeError("Terminal closed.")
            writer = os.dup(self.writer)
        try:
            view = memoryview(data)
            while view:
                view = view[os.write(writer, view):]
        finally:
            os.close(writer)

    def resize(self, cols, rows):
        with self.lock:
            if self.console:
                checked(resize_console(self.console, size(cols, rows)))

    def wait(self, timeout=None):
        if not self.done.wait(timeout):
            raise subprocess.TimeoutExpired("PowerShell", timeout)
        return self.code

    def close(self):
        self.stopped.set()
        with self.lock:
            if self.group:
                job.terminate_job(self.group, 1)
        self.done.wait(5)
        self.pump.join(timeout=2)
