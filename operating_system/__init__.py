"""Select native implementations once. Probes run on demand, outside import time."""

from _thread import allocate_lock
from functools import cache
from importlib import import_module
import os
import sys



SYSTEM = {"linux": "linux", "win32": "windows", "darwin": "macos"}.get(sys.platform)
if SYSTEM is None:
    raise RuntimeError(f"Unsupported operating system {sys.platform!r}")

# These can launch a different program under the same command prefix.
SERVICE_LAUNCHERS = frozenset({"systemd-run", "launchctl"})

_probe_lock = allocate_lock()
_profile = None


@cache
def native(job):
    return import_module(f"operating_system.{SYSTEM}.{job}")


def probe(*, refresh=False):
    """Return one consistent set of verified capabilities to all admission paths."""
    global _profile
    with _probe_lock:
        if refresh or _profile is None:
            _profile = native("profile").probe()
        return _profile


def offline_interpreter_problem(mode):
    """The bundled interpreter may run independently of shell toolchains."""
    caps = probe().sandbox
    if SYSTEM == "windows" and mode in caps.modes and mode != "full" and not caps.blocks_network:
        with _probe_lock:
            return native("profile").offline_interpreter_problem()
    return caps.unavailable(mode, "off")


def offline_git_problem():
    if SYSTEM == "windows":
        return native("profile").offline_git_problem()


def sandbox_remedy(problem):
    if SYSTEM == "linux" and native("sandbox").namespace_failure(problem):
        return "user_namespaces"
    return "sandbox"


def python_command():
    return sys.executable, "-I", "-B", "-X", "utf8"


def loopback_listening(port, seconds):
    """Probe a local IPv4 listener without waiting for Windows to retry a refused connection."""
    import socket
    address = ("127.0.0.1", port)
    if SYSTEM == "windows":
        # A successful exclusive bind proves there is no listener. Never
        # listen here. If the port is occupied, still check the live peer.
        try:
            with socket.socket() as probe:
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                probe.bind(address)
                return False
        except OSError:
            pass
    try:
        with socket.create_connection(address, timeout=seconds):
            return True
    except OSError:
        return False


def drive_roots():
    """Enumerate assigned letters without touching removable or network volumes."""
    return os.listdrives() if SYSTEM == "windows" else []


def server_python():
    launcher = getattr(sys, "_zero_launcher", None)
    if launcher:
        return launcher, "--server-entry"
    return python_command()


def enter(argv):
    """Run a separate entry in place, preserving the native command's PID and stdio."""
    if SYSTEM != "windows" and not hasattr(sys, "_zero_launcher"):
        return os.execv(sys.executable, argv)
    import runpy
    sys.argv = argv[len(python_command()):]
    runpy.run_path(sys.argv[0], run_name="__main__")
    raise SystemExit(0)


def stdio_entry():
    """In a Windows job the wrapper owns the channel for the child's lifetime."""
    if SYSTEM == "windows":
        return "import subprocess\nraise SystemExit(subprocess.call(sys.argv[1:], env=env))"
    return "os.execvpe(sys.argv[1], sys.argv[1:], env)"


def loadable(relative):
    """Native registries are tested on the machine that provides their system calls."""
    if relative.parts[0] != "operating_system":
        return True
    backend = relative.parts[1]
    if backend in ("linux", "windows", "macos"):
        return backend == SYSTEM
    return SYSTEM != "windows" or not backend.startswith(("posix_", "unix_"))


def directory_identity(path):
    """Open each component without following redirects, retaining the parent through lookup."""
    files = native("files")
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("Expected an absolute directory.")
    flags = os.O_RDONLY | files.O_DIRECTORY | files.O_NOFOLLOW | files.O_CLOEXEC
    fd = files.open(path.anchor, flags)
    try:
        for part in path.relative_to(path.anchor).parts:
            child = files.open(part, flags, dir_fd=fd)
            files.close(fd)
            fd = child
        info = files.fstat(fd)
        return info.st_dev, info.st_ino
    finally:
        files.close(fd)


def force_stop(target):
    import signal
    target.send_signal(signal.SIGTERM if SYSTEM == "windows" else signal.SIGKILL)


def make_scratch(prefix):
    """Give a child its own scratch directory, even if the launcher has a group owner."""
    import tempfile
    if SYSTEM != "windows":
        return tempfile.mkdtemp(prefix=prefix)
    from pathlib import Path
    import secrets
    root = Path(tempfile.gettempdir()).resolve()
    if not prefix or Path(prefix).name != prefix:
        raise ValueError("Scratch needs a filename prefix.")
    directory = root / (prefix + secrets.token_hex(12))
    native("files").mkdir(directory, 0o700)
    return str(directory)


def archive_machine():
    import platform
    machine = platform.machine().lower()
    architecture = {"amd64": "x86_64", "arm64": "aarch64"}.get(machine, machine)
    return f"{architecture}-{SYSTEM}"


def __getattr__(name):
    if name == "activation":
        return native("activation") if SYSTEM == "linux" else import_module("operating_system.on_demand")
    if name == "home_lock" and SYSTEM != "linux":
        return import_module("operating_system.shared_home_lock")
    if name in {"installation", "files", "locks", "home_lock", "process_identity", "door", "services", "process_tree"}:
        return native(name)
    if name == "InteractiveTerminal":
        return native("interactive_terminal").InteractiveTerminal
    if name == "Sandbox":
        return native("sandbox").Sandbox
    raise AttributeError(name)
