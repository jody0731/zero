"""Typed Unicode Win32 calls and owner-only objects."""

from contextlib import contextmanager
import ctypes as c
from ctypes import wintypes as w
from functools import cache

kernel = c.WinDLL("kernel32", use_last_error=True)
security = c.WinDLL("advapi32", use_last_error=True)
crypt = c.WinDLL("crypt32", use_last_error=True)
POINTER = c.c_void_p
INVALID = POINTER(-1).value
DWORD_PTR = c.POINTER(w.DWORD)
LOCAL = "S-1-2-0"
LOCAL_CONDITION = f"(Member_of {{SID({LOCAL})}})"


class SecurityAttributes(c.Structure):
    _fields_ = [("length", w.DWORD), ("descriptor", POINTER), ("inherit", w.BOOL)]


class Overlapped(c.Structure):
    _fields_ = [("internal", c.c_size_t), ("high", c.c_size_t),
                ("offset", w.DWORD), ("offset_high", w.DWORD), ("event", w.HANDLE)]


def function(library, name, result, *arguments):
    fn = getattr(library, name)
    fn.argtypes = arguments
    fn.restype = result
    return fn


def checked(value):
    if not value:
        raise c.WinError(c.get_last_error())
    return value


def handle(value):
    if value in (None, INVALID):
        raise c.WinError(c.get_last_error())
    return value


close_handle = function(kernel, "CloseHandle", w.BOOL, w.HANDLE)
local_free = function(kernel, "LocalFree", POINTER, POINTER)
current_process = function(kernel, "GetCurrentProcess", w.HANDLE)
open_token = function(security, "OpenProcessToken", w.BOOL, w.HANDLE, w.DWORD, POINTER)
token_information = function(security, "GetTokenInformation", w.BOOL,
                             w.HANDLE, c.c_int, POINTER, w.DWORD, DWORD_PTR)
convert_sid = function(security, "ConvertSidToStringSidW", w.BOOL, POINTER, POINTER)
descriptor_from_text = function(security, "ConvertStringSecurityDescriptorToSecurityDescriptorW",
                                w.BOOL, w.LPCWSTR, w.DWORD, POINTER, DWORD_PTR)
create_file = function(kernel, "CreateFileW", w.HANDLE, w.LPCWSTR, w.DWORD, w.DWORD, POINTER,
                       w.DWORD, w.DWORD, w.HANDLE)
create_event = function(kernel, "CreateEventW", w.HANDLE, POINTER, w.BOOL, w.BOOL, w.LPCWSTR)
wait_for = function(kernel, "WaitForSingleObject", w.DWORD, w.HANDLE, w.DWORD)
open_process = function(kernel, "OpenProcess", w.HANDLE, w.DWORD, w.BOOL, w.DWORD)


def sid_text(sid):
    result = w.LPWSTR()
    checked(convert_sid(sid, c.byref(result)))
    try:
        return result.value
    finally:
        local_free(result)


def process_user(process):
    token = w.HANDLE()
    checked(open_token(process, 0x0008, c.byref(token)))
    try:
        size = w.DWORD()
        token_information(token, 1, None, 0, c.byref(size))
        data = c.create_string_buffer(size.value)
        checked(token_information(token, 1, data, size, c.byref(size)))
        return sid_text(POINTER.from_buffer(data))
    finally:
        close_handle(token)


@cache
def user_sid():
    return process_user(current_process())


@contextmanager
def owner_only(*, children=False, local=False):
    flags = "OICI" if children else ""
    kind, condition = ("XA", ";" + LOCAL_CONDITION) if local else ("A", "")
    acl = f"O:{user_sid()}D:P({kind};{flags};FA;;;{user_sid()}{condition})"
    descriptor = POINTER()
    checked(descriptor_from_text(acl, 1, c.byref(descriptor), None))
    try:
        attributes = SecurityAttributes(c.sizeof(SecurityAttributes), descriptor, False)
        yield c.byref(attributes)
    finally:
        local_free(descriptor)
