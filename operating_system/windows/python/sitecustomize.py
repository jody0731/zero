"""Private directories made by standard Python commands inside a Windows job.

CPython 3.14 gives mode 0700 a protected descriptor, so the directory loses
the inherited job grant. Supply both trustees atomically at creation. The
child still needs the OS grant on the parent to create anything there.
"""


def configure():
    import os
    import stat
    import sys

    principals = os.environ.get("ZERO_PRIVATE_DIRECTORY_SIDS")
    if not principals or sys.platform != "win32":
        return

    # AppContainer rewrites TEMP and TMP on entry. As in the PowerShell
    # launch script, restore the session scratch before tempfile chooses.
    if scratch := os.environ.get("TMPDIR"):
        os.environ["TEMP"] = os.environ["TMP"] = scratch
    user, capability = principals.split(",")
    original = os.mkdir

    def mkdir(path, mode=stat.S_IRWXU | stat.S_IRWXG | stat.S_IRWXO, *, dir_fd=None):
        if mode != 0o700 or dir_fd is not None:
            return original(path, mode, dir_fd=dir_fd)

        import ctypes as c
        from ctypes import wintypes as w

        class Attributes(c.Structure):
            _fields_ = [("length", w.DWORD), ("descriptor", c.c_void_p), ("inherit", w.BOOL)]

        name = os.fsdecode(path)
        if "\0" in name:
            raise ValueError("embedded null character")
        sys.audit("os.mkdir", path, mode, -1)
        kernel = c.WinDLL("kernel32", use_last_error=True)
        security = c.WinDLL("advapi32", use_last_error=True)
        build = security.ConvertStringSecurityDescriptorToSecurityDescriptorW
        build.argtypes = w.LPCWSTR, w.DWORD, c.POINTER(c.c_void_p), c.c_void_p
        pointer = c.c_void_p()
        descriptor = f"O:{user}D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;{user})(A;OICI;0x1301bf;;;{capability})"
        if not build(descriptor, 1, c.byref(pointer), None):
            raise c.WinError(c.get_last_error())
        try:
            attributes = Attributes(c.sizeof(Attributes), pointer, False)
            create = kernel.CreateDirectoryW
            create.argtypes = w.LPCWSTR, c.POINTER(Attributes)
            if not create(name, c.byref(attributes)):
                code = c.get_last_error()
                raise OSError(0, c.FormatError(code), name, code)
        finally:
            kernel.LocalFree(pointer)

    os.mkdir = mkdir


if __name__ == "sitecustomize":
    import importlib.machinery
    import os
    import sys

    # Preserve any site configuration the command would otherwise have loaded.
    folder = os.path.dirname(__file__)
    sys.path[:] = [path for path in sys.path if os.path.normcase(path) != os.path.normcase(folder)]
    if importlib.machinery.PathFinder.find_spec(__name__) is not None:
        del sys.modules[__name__]
        importlib.import_module(__name__)
    configure()
