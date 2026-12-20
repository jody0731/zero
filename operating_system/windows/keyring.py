"""A DPAPI-wrapped sealing key in the current user's local credential store."""

import ctypes as c
from ctypes import wintypes as w

from operating_system.windows import api


class Blob(c.Structure):
    _fields_ = [("size", w.DWORD), ("data", api.POINTER)]

    @classmethod
    def of(cls, value):
        return cls(len(value), c.cast(c.create_string_buffer(value), api.POINTER))


class Credential(c.Structure):
    _fields_ = [
        ("flags", w.DWORD), ("type", w.DWORD), ("target", w.LPWSTR), ("comment", w.LPWSTR),
        ("written", w.FILETIME), ("size", w.DWORD), ("data", api.POINTER),
        ("persist", w.DWORD), ("count", w.DWORD),
        ("attributes", api.POINTER), ("alias", w.LPWSTR), ("user", w.LPWSTR),
    ]


protect = api.function(api.crypt, "CryptProtectData", w.BOOL,
                       api.POINTER, w.LPCWSTR, api.POINTER, api.POINTER, api.POINTER, w.DWORD, api.POINTER)
unprotect = api.function(api.crypt, "CryptUnprotectData", w.BOOL,
                         *([api.POINTER] * 5), w.DWORD, api.POINTER)
read = api.function(api.security, "CredReadW", w.BOOL, w.LPCWSTR, w.DWORD, w.DWORD, api.POINTER)
write = api.function(api.security, "CredWriteW", w.BOOL, api.POINTER, w.DWORD)
free = api.function(api.security, "CredFree", None, api.POINTER)
CRYPTPROTECT_UI_FORBIDDEN = 1
CRED_TYPE_GENERIC, CRED_PERSIST_LOCAL_MACHINE = 1, 2


def transform(operation, name, value):
    source, label, result = Blob.of(value), Blob.of(name.encode()), Blob()
    api.checked(operation(c.byref(source), None, c.byref(label), None, None,
                          CRYPTPROTECT_UI_FORBIDDEN, c.byref(result)))
    try:
        return c.string_at(result.data, result.size)
    finally:
        api.local_free(result.data)


def get_password(service, account):
    name = f"{service}/{account}"
    credential = c.POINTER(Credential)()
    if not read(name, CRED_TYPE_GENERIC, 0, c.byref(credential)):
        if c.get_last_error() == 1168:
            return None
        raise c.WinError(c.get_last_error())
    try:
        blob = credential.contents
        return transform(unprotect, name, c.string_at(blob.data, blob.size)).decode()
    finally:
        free(credential)


def set_password(service, account, value):
    name = f"{service}/{account}"
    wrapped = transform(protect, name, value.encode())
    data = Blob.of(wrapped)
    item = Credential(type=CRED_TYPE_GENERIC, target=name, user=account,
                      persist=CRED_PERSIST_LOCAL_MACHINE,
                      size=data.size, data=data.data)
    api.checked(write(c.byref(item), 0))
