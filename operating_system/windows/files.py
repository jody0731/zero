"""Whole-file replacement, non-following opens and pinned directories on NTFS."""

from contextlib import nullcontext
import ctypes as c
from ctypes import wintypes as w
import errno
import msvcrt
import os
from pathlib import Path
import shutil
import time

from operating_system.windows import api
from operating_system.windows.api import user_sid


# Private flag bits used by the portable descriptor callers.
O_DIRECTORY = 1 << 24
O_NOFOLLOW = 1 << 25
O_CLOEXEC = 0
O_NONBLOCK = 0
READ, WRITE = 0x80000000, 0x40000000
SHARE_READ_WRITE_DELETE = 1 | 2 | 4
BACKUP_SEMANTICS, OPEN_REPARSE_POINT = 0x02000000, 0x00200000
REPLACE_EXISTING, WRITE_THROUGH = 1, 8
OPEN_EXISTING, OPEN_ALWAYS, CREATE_NEW, CREATE_ALWAYS, TRUNCATE_EXISTING = 3, 4, 1, 2, 5

get_path = api.function(api.kernel, "GetFinalPathNameByHandleW", w.DWORD,
                        w.HANDLE, w.LPWSTR, w.DWORD, w.DWORD)
move_file = api.function(api.kernel, "MoveFileExW", w.BOOL, w.LPCWSTR, w.LPCWSTR, w.DWORD)
get_info = api.function(api.kernel, "GetFileInformationByHandleEx", w.BOOL,
                        w.HANDLE, c.c_int, api.POINTER, w.DWORD)
security_info = api.function(api.security, "GetSecurityInfo", w.DWORD, w.HANDLE, c.c_int,
                             w.DWORD, *([api.POINTER] * 5))
get_ace = api.function(api.security, "GetAce", w.BOOL, api.POINTER, w.DWORD, api.POINTER)
get_security = api.function(api.security, "GetNamedSecurityInfoW", w.DWORD,
                            w.LPCWSTR, w.DWORD, w.DWORD, *([api.POINTER] * 5))
make_directory = api.function(api.kernel, "CreateDirectoryW", w.BOOL, w.LPCWSTR, api.POINTER)


class Directory:
    def __init__(self, handle):
        self.handle = handle
        self.mutex = None


def is_directory_handle(value):
    return isinstance(value, Directory)


def raw(fd):
    return fd.handle if is_directory_handle(fd) else msvcrt.get_osfhandle(fd)


def path_of(fd):
    size = api.checked(get_path(raw(fd), None, 0, 0))
    buf = c.create_unicode_buffer(size + 1)
    used = api.checked(get_path(raw(fd), buf, len(buf), 0))
    if used >= len(buf):
        raise OSError("Directory path changed while being read.")
    value = buf.value
    if value.startswith("\\\\?\\UNC\\"):
        return "\\\\" + value[8:]
    return value.removeprefix("\\\\?\\")


def anchored(path, directory):
    path = os.fsdecode(path)
    if directory is None:
        return path
    if not path or path in (".", "..") or any(ch in path for ch in "\\/:") or path.endswith((" ", ".")):
        raise ValueError("Expected one directory entry.")
    return os.path.join(path_of(directory), path)


def private_creation(name, *, children=False):
    """A new protected DACL must also carry its parent's active read boundary."""
    owner, dacl = api.POINTER(), api.POINTER()
    result = get_security(os.path.dirname(os.path.abspath(name)), 1, 4,
                          None, None, c.byref(dacl), None, c.byref(owner))
    if result:
        raise c.WinError(result)
    try:
        if dacl:
            for index in range(w.WORD.from_address(dacl.value + 4).value):
                ace = api.POINTER()
                api.checked(get_ace(dacl, index, c.byref(ace)))
                kind, flags = (c.c_ubyte * 2).from_address(ace.value)
                if kind == 9 and flags & 3 and api.sid_text(ace.value + 8) == user_sid():
                    return api.owner_only(children=children, local=True)
        return api.owner_only(children=children)
    finally:
        api.local_free(owner)


def open(path, flags, permissions=0o777, *, dir_fd=None):
    name = anchored(path, dir_fd)
    access = READ if not flags & os.O_WRONLY else 0
    if flags & (os.O_RDWR | os.O_WRONLY):
        access |= WRITE
    if flags & os.O_CREAT:
        disposition = CREATE_NEW if flags & os.O_EXCL else CREATE_ALWAYS if flags & os.O_TRUNC else OPEN_ALWAYS
    else:
        disposition = TRUNCATE_EXISTING if flags & os.O_TRUNC else OPEN_EXISTING
    attrs = BACKUP_SEMANTICS if flags & O_DIRECTORY else 0
    if flags & O_NOFOLLOW:
        attrs |= OPEN_REPARSE_POINT
    secure = flags & os.O_CREAT and not permissions & 0o077
    with private_creation(name) if secure else nullcontext() as descriptor:
        handle = api.handle(api.create_file(name, access, SHARE_READ_WRITE_DELETE, descriptor,
                                           disposition, attrs, None))
    try:
        # FileAttributeTagInfo is read from the open handle, even after a rename.
        info = (w.DWORD * 2)()
        api.checked(get_info(handle, 9, info, c.sizeof(info)))
        if flags & O_NOFOLLOW and info[0] & 0x400:
            raise OSError(errno.ELOOP, "Unexpected reparse point", name)
        if flags & O_DIRECTORY:
            if not info[0] & 0x10:
                raise NotADirectoryError(errno.ENOTDIR, "Expected a directory", name)
            return Directory(handle)
        if info[0] & 0x10:
            raise IsADirectoryError(name)
        options = flags & (os.O_APPEND | os.O_RDWR | os.O_WRONLY)
        return msvcrt.open_osfhandle(handle, options | os.O_BINARY | os.O_NOINHERIT)
    except BaseException:
        api.close_handle(handle)
        raise


def close(fd):
    if not is_directory_handle(fd):
        return os.close(fd)
    if fd.mutex:
        from operating_system.windows.locks import unlock
        unlock(fd)
    api.checked(api.close_handle(fd.handle))


def dup(fd):
    if not is_directory_handle(fd):
        return os.dup(fd)
    import _winapi
    process = api.current_process()
    return Directory(_winapi.DuplicateHandle(process, fd.handle, process, 0, False, 2))


def fstat(fd):
    if not is_directory_handle(fd):
        return os.fstat(fd)
    return os.stat(path_of(fd), follow_symlinks=False)


def stat(name, *, dir_fd=None, follow_symlinks=True):
    return os.stat(anchored(name, dir_fd), follow_symlinks=follow_symlinks)


def lstat(name, *, dir_fd=None):
    return stat(name, dir_fd=dir_fd, follow_symlinks=False)


def listdir(fd):
    return os.listdir(path_of(fd) if is_directory_handle(fd) else fd)


def mkdir(path, permissions=0o777, *, dir_fd=None):
    name = anchored(path, dir_fd)
    with private_creation(name, children=True) if not permissions & 0o077 else nullcontext() as descriptor:
        api.checked(make_directory(name, descriptor))


def fchmod(fd, mode):
    # Creation sets the owner ACL. The DOS readonly flag has no group or owner bits.
    os.chmod(path_of(fd), mode)


def remove_directory(name, *, dir_fd):
    def remove_readonly(operation, path, error):
        if isinstance(error, PermissionError) and operation is os.unlink:
            remove_link(path)
        else:
            raise error

    shutil.rmtree(anchored(name, dir_fd), onexc=remove_readonly)


def unlink(path, *, dir_fd=None):
    os.unlink(anchored(path, dir_fd))


def link(source, destination, *, src_dir_fd=None, dst_dir_fd=None, follow_symlinks=False):
    os.link(anchored(source, src_dir_fd), anchored(destination, dst_dir_fd),
            follow_symlinks=follow_symlinks)


class RenameInfo(c.Structure):
    _fields_ = [("flags", w.DWORD), ("root", w.HANDLE), ("length", w.DWORD), ("name", w.WCHAR)]


set_info = api.function(api.kernel, "SetFileInformationByHandle", w.BOOL,
                        w.HANDLE, c.c_int, api.POINTER, w.DWORD)
FILE_DISPOSITION_INFO_EX = 21
DISPOSE, IGNORE_READONLY = 1, 16
FILE_RENAME_INFO_EX = 22
REPLACE_IF_EXISTS, POSIX_SEMANTICS = 1, 2
DELETE = 0x10000


def remove_link(path):
    # Changing the readonly attribute would also unseal the blob's remaining hardlinks.
    handle = api.create_file(os.fspath(path), DELETE, SHARE_READ_WRITE_DELETE, None,
                             OPEN_EXISTING, OPEN_REPARSE_POINT, None)
    if handle == api.INVALID:
        code = c.get_last_error()
        if code in (2, 3):
            return
        raise c.WinError(code)
    try:
        flags = w.DWORD(DISPOSE | POSIX_SEMANTICS | IGNORE_READONLY)
        api.checked(set_info(handle, FILE_DISPOSITION_INFO_EX, c.byref(flags), c.sizeof(flags)))
    finally:
        api.close_handle(handle)


def publish_over_reader(original, target):
    # Readers with delete sharing retain their generation until their last close.
    name = os.path.abspath(target).encode("utf-16-le")
    buffer = c.create_string_buffer(c.sizeof(RenameInfo) + len(name))
    info = RenameInfo.from_buffer(buffer)
    info.flags = REPLACE_IF_EXISTS | POSIX_SEMANTICS
    info.length = len(name)
    c.memmove(c.addressof(buffer) + RenameInfo.name.offset, name, len(name))
    handle = api.create_file(original, DELETE, SHARE_READ_WRITE_DELETE, None,
                             OPEN_EXISTING, OPEN_REPARSE_POINT | BACKUP_SEMANTICS, None)
    if handle == api.INVALID:
        return False
    try:
        return bool(set_info(handle, FILE_RENAME_INFO_EX, buffer, len(buffer)))
    finally:
        api.close_handle(handle)


def replace(source, destination, *, src_dir_fd=None, dst_dir_fd=None):
    original = anchored(source, src_dir_fd)
    target = anchored(destination, dst_dir_fd)
    deadline = time.monotonic() + 1.5
    delay = 0.005
    while not move_file(original, target, REPLACE_EXISTING | WRITE_THROUGH):
        error = c.get_last_error()
        if error not in (5, 32, 33) or time.monotonic() >= deadline:
            raise c.WinError(error)
        if publish_over_reader(original, target):
            return
        time.sleep(delay)
        delay = min(delay * 2, 0.1)


def sync(fd):
    # Directory publication uses MOVEFILE_WRITE_THROUGH.
    if not is_directory_handle(fd):
        os.fsync(fd)


def private(fd, info, mode=None):
    owner, acl, descriptor = api.POINTER(), api.POINTER(), api.POINTER()
    result = security_info(raw(fd), 1, 5, c.byref(owner), None, c.byref(acl), None, c.byref(descriptor))
    if result:
        raise c.WinError(result)
    try:
        allowed = {api.user_sid(), "S-1-5-18", "S-1-5-32-544"}
        if not acl or not owner or api.sid_text(owner) not in allowed:
            return False
        # OWNER RIGHTS refers to the verified owner, including on Python-created 0700 folders.
        allowed.add("S-1-3-4")
        # Ignore inherit-only entries and deny ACEs. Other writers fail parent validation.
        count = w.WORD.from_address(acl.value + 4).value
        for index in range(count):
            ace = api.POINTER()
            api.checked(get_ace(acl, index, c.byref(ace)))
            kind, flags = (c.c_ubyte * 2).from_address(ace.value)
            if kind == 1 or flags & 8:
                continue
            if kind not in (0, 9):
                return False
            mask = w.DWORD.from_address(ace.value + 4).value
            if api.sid_text(ace.value + 8) not in allowed:
                if mode is not None or mask & 0x500D0156:
                    return False
        return True
    finally:
        api.local_free(descriptor)


def account_home():
    return Path(os.environ["USERPROFILE"]).resolve()


def process_umask():
    return 0o077


def start_writeback(fd, offset, length):
    # FlushFileBuffers runs at commit.
    return


def lock_root():
    return Path(os.environ["LOCALAPPDATA"]) / "ZERO" / "run"
