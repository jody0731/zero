"""Create each child suspended in a private, non-breakaway Job Object."""

from contextlib import ExitStack, contextmanager
import ctypes as c
from ctypes import wintypes as w
import msvcrt
import os
import shutil
import subprocess
import threading
import time

from operating_system.windows import api, process_identity


POINTER = api.POINTER
SIZE = c.c_size_t
JOB_OBJECT_LIMIT_ACTIVE_PROCESS = 0x8
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
JOB_OBJECT_LIMIT_PROCESS_TIME = 2
JOB_OBJECT_LIMIT_PROCESS_MEMORY = 0x100
PROC_THREAD_ATTRIBUTE_JOB_LIST = 0x2000D
PROC_THREAD_ATTRIBUTE_HANDLE_LIST = 0x20002
PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES = 0x20009
CREATE_SUSPENDED = 0x4
CREATE_UNICODE_ENVIRONMENT = 0x400
EXTENDED_STARTUPINFO_PRESENT = 0x80000
STARTF_USESTDHANDLES = 0x100
INFINITE = 0xFFFFFFFF
MAX_DESCENDANTS = 512
_launch_lock = threading.Lock()


class Accounting(c.Structure):
    _fields_ = [("times", c.c_int64 * 4), ("faults", w.DWORD), ("total", w.DWORD),
                ("active", w.DWORD), ("terminated", w.DWORD)]


class BasicLimits(c.Structure):
    _fields_ = [
        ("process_time", c.c_int64), ("job_time", c.c_int64), ("flags", w.DWORD),
        ("min_set", SIZE), ("max_set", SIZE), ("count", w.DWORD), ("affinity", SIZE),
        ("priority", w.DWORD), ("scheduling", w.DWORD),
    ]


class ExtendedLimits(c.Structure):
    _fields_ = [
        ("basic", BasicLimits), ("io", c.c_uint64 * 6), ("process_memory", SIZE),
        ("job_memory", SIZE), ("peak_process", SIZE), ("peak_job", SIZE),
    ]


class Startup(c.Structure):
    _fields_ = [
        ("size", w.DWORD), ("reserved", POINTER), ("desktop_name", w.LPWSTR), ("title", POINTER),
        ("x", w.DWORD), ("y", w.DWORD), ("width", w.DWORD), ("height", w.DWORD),
        ("columns", w.DWORD), ("rows", w.DWORD), ("fill", w.DWORD), ("flags", w.DWORD),
        ("show", w.WORD), ("size2", w.WORD), ("reserved2", POINTER),
        ("stdin", w.HANDLE), ("stdout", w.HANDLE), ("stderr", w.HANDLE),
        ("attributes", POINTER),
    ]


class Child(c.Structure):
    _fields_ = [("handle", w.HANDLE), ("thread", w.HANDLE), ("pid", w.DWORD), ("tid", w.DWORD)]


class Capabilities(c.Structure):
    _fields_ = [("sid", POINTER), ("capabilities", POINTER), ("count", w.DWORD),
                ("reserved", w.DWORD)]


create_job = api.function(api.kernel, "CreateJobObjectW", w.HANDLE, POINTER, w.LPCWSTR)
set_info = api.function(api.kernel, "SetInformationJobObject", w.BOOL,
                        w.HANDLE, c.c_int, POINTER, w.DWORD)
query_info = api.function(api.kernel, "QueryInformationJobObject", w.BOOL, w.HANDLE,
                          c.c_int, POINTER, w.DWORD, POINTER)
terminate_job = api.function(api.kernel, "TerminateJobObject", w.BOOL, w.HANDLE, w.UINT)
initialize = api.function(api.kernel, "InitializeProcThreadAttributeList", w.BOOL,
                          POINTER, w.DWORD, w.DWORD, POINTER)
update = api.function(api.kernel, "UpdateProcThreadAttribute", w.BOOL,
                      POINTER, w.DWORD, SIZE, POINTER, SIZE, POINTER, POINTER)
destroy = api.function(api.kernel, "DeleteProcThreadAttributeList", None, POINTER)
startup_arguments = (w.LPCWSTR, w.LPWSTR, POINTER, POINTER, w.BOOL,
                     w.DWORD, POINTER, w.LPCWSTR, POINTER, POINTER)
create_restricted = api.function(api.security, "CreateProcessAsUserW", w.BOOL, w.HANDLE, *startup_arguments)
create_process = api.function(api.kernel, "CreateProcessW", w.BOOL, *startup_arguments)
resume_thread = api.function(api.kernel, "ResumeThread", w.DWORD, w.HANDLE)
exit_code = api.function(api.kernel, "GetExitCodeProcess", w.BOOL, w.HANDLE, api.DWORD_PTR)


def allocate(spec=None):
    job = api.handle(create_job(None, None))
    try:
        limits = ExtendedLimits()
        limits.basic.flags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | JOB_OBJECT_LIMIT_ACTIVE_PROCESS
        limits.basic.count = MAX_DESCENDANTS
        if spec and spec.cpu_seconds:
            limits.basic.flags |= JOB_OBJECT_LIMIT_PROCESS_TIME
            limits.basic.process_time = spec.cpu_seconds * 10_000_000
        if spec and spec.memory_bytes:
            limits.basic.flags |= JOB_OBJECT_LIMIT_PROCESS_MEMORY
            limits.process_memory = spec.memory_bytes
        api.checked(set_info(job, 9, c.byref(limits), c.sizeof(limits)))
        process_identity.register_job(job)
        return job
    except BaseException:
        api.close_handle(job)
        raise


def release(job):
    # Retain command-tree membership until the kernel has ended the last member.
    try:
        api.checked(terminate_job(job, 1))
        deadline = time.monotonic() + 2
        info = Accounting()
        while True:
            api.checked(query_info(job, 1, c.byref(info), c.sizeof(info), None))
            if not info.active:
                break
            if time.monotonic() >= deadline:
                raise TimeoutError("Windows is still closing the command group.")
            time.sleep(0.005)
    finally:
        process_identity.forget_job(job)
        api.close_handle(job)


@contextmanager
def attributes(job, streams, container, *, console=None, network=False):
    with ExitStack() as resources:
        yield from _attributes(resources, job, streams, container, console, network)


def _attributes(resources, job, streams, container, console, network):
    jobs = (w.HANDLE * 1)(job)
    handles = tuple(dict.fromkeys(streams))
    inherited = (w.HANDLE * len(handles))(*handles)
    entries = [(PROC_THREAD_ATTRIBUTE_JOB_LIST, jobs)]
    if handles:
        entries.append((PROC_THREAD_ATTRIBUTE_HANDLE_LIST, inherited))
    if container:
        from operating_system.windows import access
        application = Capabilities(sid=container)
        names = [access.engine_reader()]
        if network:
            # Internet client and private network client/server are independent capabilities.
            names.extend(("S-1-15-3-1", "S-1-15-3-3"))
        grants = (access.SidAttributes * len(names))(*(
            access.SidAttributes(access.sid(resources, name), 4) for name in names
        ))
        application.capabilities = c.cast(grants, POINTER)
        application.count = len(grants)
        entries.append((PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES, application))
    size = SIZE()
    count = len(entries) + int(console is not None)
    initialize(None, count, 0, c.byref(size))
    data = c.create_string_buffer(size.value)
    api.checked(initialize(data, count, 0, c.byref(size)))
    try:
        for key, value in entries:
            api.checked(update(data, 0, key, c.byref(value), c.sizeof(value), None, None))
        if console is not None:
            # PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE takes HPCON directly.
            api.checked(update(data, 0, 0x20016, console, c.sizeof(w.HANDLE), None, None))
        yield c.cast(data, POINTER)
    finally:
        destroy(data)


def pipe(target, child_fds, parent, *, input=False):
    stream = None
    if target == subprocess.PIPE:
        read, write = os.pipe()
        child, ours = (read, write) if input else (write, read)
        child_fds.callback(os.close, child)
        stream = parent.enter_context(os.fdopen(ours, "wb" if input else "rb"))
    else:
        if target is None or target == subprocess.DEVNULL:
            child = os.open(os.devnull, os.O_RDONLY if input else os.O_WRONLY)
        else:
            child = os.dup(target if isinstance(target, int) else target.fileno())
        child_fds.callback(os.close, child)
    os.set_inheritable(child, True)
    return msvcrt.get_osfhandle(child), stream


def environment_block(environment):
    values = {key.upper(): value for key, value in environment}
    for name in ("SystemRoot", "WINDIR", "ComSpec", "PATHEXT"):
        if name in os.environ:
            values.setdefault(name.upper(), os.environ[name])
    if "TMPDIR" in values:
        values["TEMP"] = values["TMP"] = values["TMPDIR"]
    pairs = []
    for key, value in sorted(values.items()):
        if not key or "=" in key or "\0" in key or "\0" in value:
            raise ValueError("Invalid command environment.")
        pairs.append(f"{key}={value}")
    return c.create_unicode_buffer("\0".join(pairs) + "\0")


def launch(spec, *, job, token, container, desktop_name, check_token):
    from operating_system.windows.shell import current_path

    environment = dict(spec.environment)
    if environment.get("PATH") == os.environ.get("PATH"):
        environment["PATH"] = current_path()
    binary = shutil.which(spec.argv[0], path=environment.get("PATH"))
    if not binary:
        raise FileNotFoundError(spec.argv[0])
    env = environment_block(environment.items())
    text = c.create_unicode_buffer(subprocess.list2cmdline([binary, *spec.argv[1:]]))
    child = Child()
    flags = (CREATE_SUSPENDED | CREATE_UNICODE_ENVIRONMENT | EXTENDED_STARTUPINFO_PRESENT
             | subprocess.CREATE_NO_WINDOW)
    with _launch_lock, ExitStack() as parent, ExitStack() as child_fds:
        source, stdin = pipe(spec.stdin, child_fds, parent, input=True)
        sink, stdout = pipe(spec.stdout, child_fds, parent)
        if spec.stderr == subprocess.STDOUT:
            error, stderr = sink, None
        else:
            error, stderr = pipe(spec.stderr, child_fds, parent)
        with attributes(job, (source, sink, error), container, network=spec.plan.network == "on") as data:
            startup = Startup(size=c.sizeof(Startup), desktop_name=desktop_name, flags=STARTF_USESTDHANDLES, stdin=source,
                              stdout=sink, stderr=error, attributes=data)
            args = (binary, text, None, None, True, flags, env,
                    str(spec.cwd or spec.plan.workspace), c.byref(startup), c.byref(child))
            if token is None:
                api.checked(create_process(*args))
            else:
                api.checked(create_restricted(token, *args))
        child_fds.callback(api.close_handle, child.thread)
        try:
            belongs = w.BOOL()
            api.checked(process_identity.is_in_job(child.handle, job, c.byref(belongs)))
            if not belongs.value:
                raise PermissionError("The child was not admitted to the command job.")
            if check_token is not None:
                check_token(child.handle)
            if resume_thread(child.thread) == INFINITE:
                raise c.WinError(c.get_last_error())
        except BaseException:
            process_identity.terminate(child.handle, 1)
            api.close_handle(child.handle)
            raise
        parent.pop_all()
        return child, stdin, stdout, stderr
