"""Open-handle byte range locks and directory identity mutexes."""

import ctypes as c
from ctypes import wintypes as w
import errno

from operating_system.windows import api, files


lock_file = api.function(api.kernel, "LockFileEx", w.BOOL, w.HANDLE, w.DWORD,
                         w.DWORD, w.DWORD, w.DWORD, api.POINTER)
unlock_file = api.function(api.kernel, "UnlockFileEx", w.BOOL, w.HANDLE, w.DWORD,
                           w.DWORD, w.DWORD, api.POINTER)
create_mutex = api.function(api.kernel, "CreateMutexW", w.HANDLE, api.POINTER, w.BOOL, w.LPCWSTR)
release_mutex = api.function(api.kernel, "ReleaseMutex", w.BOOL, w.HANDLE)


def lock(fd, *, shared=False, blocking=True):
    if files.is_directory_handle(fd):
        stamp = files.fstat(fd)
        name = f"Local\\zero-dir-{stamp.st_dev:x}-{stamp.st_ino:x}"
        with api.owner_only() as attributes:
            mutex = api.handle(create_mutex(attributes, False, name))
        result = api.wait_for(mutex, 0xFFFFFFFF if blocking else 0)
        if result in (0, 0x80):
            fd.mutex = mutex
            return
        api.close_handle(mutex)
        if result == 258:
            raise BlockingIOError(errno.EAGAIN, "Directory busy.")
        raise c.WinError(c.get_last_error())
    # Use a byte beyond any payload so the current holder's PID stays readable.
    offset = api.Overlapped(offset_high=1)
    options = (0 if shared else 2) | (0 if blocking else 1)
    if not lock_file(files.raw(fd), options, 0, 1, 0, c.byref(offset)):
        if c.get_last_error() == 33:
            raise BlockingIOError(errno.EAGAIN, "File busy.")
        raise c.WinError(c.get_last_error())


def unlock(fd):
    if files.is_directory_handle(fd):
        mutex, fd.mutex = fd.mutex, None
        try:
            api.checked(release_mutex(mutex))
        finally:
            api.close_handle(mutex)
        return
    offset = api.Overlapped(offset_high=1)
    api.checked(unlock_file(files.raw(fd), 0, 1, 0, c.byref(offset)))


def remove_new_lock(directory, name, fd):
    # A waiter can already have opened the file.
    return
