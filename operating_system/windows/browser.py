"""Chrome on Windows receives a handle list with only its two DevTools streams."""

from contextlib import contextmanager
import ctypes as c
from ctypes import wintypes as w
import msvcrt
import os
import subprocess
import threading
import time

from operating_system.windows import api, job, process_identity


peek = api.function(api.kernel, "PeekNamedPipe", w.BOOL, w.HANDLE, api.POINTER, w.DWORD,
                    api.POINTER, api.POINTER, api.POINTER)
_launch_lock = threading.Lock()


def pipe_ready(fd, delay_ms, *, write):
    if write:
        # In non-blocking mode a full anonymous pipe returns a zero count.
        return True
    size = w.DWORD()
    if not peek(msvcrt.get_osfhandle(fd), None, 0, None, c.byref(size), None):
        if c.get_last_error() in (109, 232, 233):
            raise EOFError
        raise c.WinError(c.get_last_error())
    if not size.value:
        time.sleep(min(delay_ms / 1000, 0.005))
    return bool(size.value)


def launch(launcher, argv, env, source, sink):
    handles = [msvcrt.get_osfhandle(fd) for fd in (source, sink)]
    startup = subprocess.STARTUPINFO(lpAttributeList={"handle_list": handles})
    pipes = "--remote-debugging-io-pipes=" + ",".join(map(str, handles))
    with _launch_lock:
        try:
            for handle in handles:
                os.set_handle_inheritable(handle, True)
            return launcher([argv[0], pipes, *argv[1:]], env=env, close_fds=True, startupinfo=startup,
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        finally:
            for handle in handles:
                os.set_handle_inheritable(handle, False)


class Window:
    def __init__(self, child):
        self.pid, self.handle = child.pid, child.handle
        self.returncode = None
        self.lock = threading.Lock()

    def wait(self, timeout=None):
        with self.lock:
            if self.returncode is None:
                delay = job.INFINITE if timeout is None else max(0, int(timeout * 1000))
                result = api.wait_for(self.handle, delay)
                if result == 258:
                    raise subprocess.TimeoutExpired("Chrome", timeout)
                if result:
                    raise c.WinError(c.get_last_error())
                status = w.DWORD()
                api.checked(job.exit_code(self.handle, c.byref(status)))
                self.returncode = status.value
                api.close_handle(self.handle)
            return self.returncode

    def poll(self):
        try:
            return self.wait(0)
        except subprocess.TimeoutExpired:
            return None

    def terminate(self):
        with self.lock:
            if self.returncode is None and not process_identity.terminate(self.handle, 1):
                if api.wait_for(self.handle, 0) != 0:
                    raise c.WinError(c.get_last_error())

    def kill(self):
        self.terminate()


@contextmanager
def suspended(argv, env):
    child = job.Child()
    startup = job.Startup(size=job.Startup.attributes.offset)
    flags = job.CREATE_SUSPENDED | job.CREATE_UNICODE_ENVIRONMENT
    text = c.create_unicode_buffer(subprocess.list2cmdline(argv))
    api.checked(job.create_process(argv[0], text, None, None, False, flags, job.environment_block(env.items()),
                                     None, c.byref(startup), c.byref(child)))
    process = Window(child)
    try:
        yield process
        if job.resume_thread(child.thread) == job.INFINITE:
            raise c.WinError(c.get_last_error())
    except BaseException:
        process.terminate()
        process.wait(5)
        raise
    finally:
        api.close_handle(child.thread)
