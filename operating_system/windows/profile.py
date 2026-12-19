"""Exercise the actual token and a networkless AppContainer before advertising modes."""

from functools import cache
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
import time

from operating_system.contracts import HostProfile, MODES, MountPlan, SandboxCapabilities, SpawnSpec
from operating_system.windows import files, shell
from operating_system.windows.sandbox import Process


def git_runtime(executable):
    """Git for Windows' cmd launcher delegates to a sibling native distribution."""
    if executable.name.lower() != "git.exe" or executable.parent.name.lower() not in ("cmd", "bin"):
        return
    root = executable.parent.parent
    for prefix in ("ucrt64", "mingw64", "mingw32", "clangarm64"):
        native = root / prefix
        if not (native / "bin/git.exe").is_file():
            continue
        for folder in (executable.parent, native / "bin", native / "libexec/git-core",
                       native / "share/git-core", root / "usr/bin", root / "etc/gitconfig"):
            if folder.exists() and folder.resolve() == folder:
                yield folder
        return


def tool_paths(command=None, *, search=None):
    # System and Program Files already provide read access to application packages.
    system = [Path(os.environ[key]).resolve() for key in ("SystemRoot", "ProgramFiles", "ProgramFiles(x86)")
              if key in os.environ]
    result = []
    tools = (command,) if command else (
        shutil.which("git.exe", path=search or shell.current_path()), sys.executable, shell.executable(),
    )
    for tool in tools:
        if tool:
            path = Path(tool).resolve()
            if not any(path.is_relative_to(folder) for folder in system):
                # Keep the capability local to the binary and its language runtime.
                git = tuple(git_runtime(path))
                result.extend(git or (path,))
                if path == Path(sys.executable).resolve():
                    result.extend(path.parent.glob("python*.dll"))
                    # Isolated Python locates its prefix via Lib/os.py and
                    # imports modules outside encodings before running a worker.
                    result.extend(path.parent.glob("python*.zip"))
                    for root in (path.parent, Path(sys.prefix), Path(sys.base_prefix)):
                        result.extend(root / name for name in ("DLLs", "Lib"))
    return tuple(dict.fromkeys(result))


def trial_error(data):
    # Native tools may emit the local Windows code page even with UTF-8 Python.
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("mbcs", errors="replace")


def trial(folder, argv, *, container, deadline, plan=None):
    if plan is None:
        plan = MountPlan(folder, folder, (folder,), (), (), (), "off" if container else "on")
    env = {key: os.environ[key] for key in ("PATH", "SystemRoot", "WINDIR", "ComSpec", "PATHEXT")
           if key in os.environ}
    env.update(PATH=shell.current_path(), TEMP=str(folder), TMP=str(folder), HOME=str(folder), USERPROFILE=str(folder),
               LOCALAPPDATA=str(folder), APPDATA=str(folder))
    spec = SpawnSpec(tuple(argv), plan, tuple(env.items()), subprocess.DEVNULL,
                     subprocess.PIPE, subprocess.PIPE)
    try:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return "The command trial reached its deadline."
        executable = shutil.which(argv[0], path=env["PATH"])
        if not executable:
            return f"{argv[0]} is unavailable on PATH."
        proc = Process(spec, container=container,
                       toolchain=tool_paths(executable) if container else ())
        try:
            output, error = proc.communicate(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate(timeout=2)
            return "The command trial reached its deadline."
        if proc.returncode or not output.strip():
            return f"exit {proc.returncode:#x} {trial_error(error).strip()[-480:]}"
    except (OSError, subprocess.SubprocessError) as error:
        return str(error)
    return ""


CHECK_ACCESS = """
from pathlib import Path
import sys

control, ordinary = map(Path, sys.argv[1:3])
Path("local").touch()
if sys.argv[3] == "full":
    control.read_bytes()
    control.open("ab").close()
    ordinary.open("ab").close()
else:
    for access in ("rb", "ab"):
        try:
            control.open(access).close()
        except PermissionError:
            continue
        raise SystemExit("An instance file was accessible.")
    if sys.argv[3] == "workspace":
        ordinary.read_bytes()
    try:
        ordinary.open("ab").close()
    except PermissionError:
        pass
    else:
        raise SystemExit("The write boundary did not hold.")
print("ok")
"""


def check_access(folder, *, container=False):
    """A working shell alone is insufficient to advertise the filesystem boundary."""
    root = folder.parent / "control"
    files.mkdir(root, 0o700)
    nested = root / "sealed"
    files.mkdir(nested, 0o700)
    control = nested / "instance"
    control.touch()
    outside = folder.parent / "other"
    files.mkdir(outside, 0o700)
    ordinary = outside / "ordinary"
    ordinary.touch()
    deadline = time.monotonic() + 12
    # An AppContainer can confine a workspace but cannot inherit full host access.
    cases = [("workspace", (folder,))]
    if not container:
        cases.append(("full", None))
    for mode, writable in cases:
        hidden = () if mode == "full" else (root,)
        plan = MountPlan(folder, folder, writable, hidden, (), (), "off" if container else "on")
        argv = (sys.executable, "-I", "-B", "-c", CHECK_ACCESS, str(control), str(ordinary),
                "offline" if container else mode)
        problem = trial(folder, argv, container=container, deadline=deadline, plan=plan)
        if problem:
            return f"{mode}: {problem}"
    return ""


@cache
def offline_interpreter_problem():
    # Python workers can still be isolated if the interactive shell fails.
    with tempfile.TemporaryDirectory(prefix="zero-interpreter-check-") as scratch:
        workspace = Path(scratch).resolve() / "workspace"
        files.mkdir(workspace, 0o700)
        if problem := check_access(workspace, container=True):
            return f"AppContainer trial failed. Python: {problem}"
    return None


def offline_git_problem():
    """An optional tool diagnostic for System Health, never an admission condition."""
    with tempfile.TemporaryDirectory(prefix="zero-git-check-") as scratch:
        problem = trial(
            Path(scratch).resolve(), ("git.exe", "--version"), container=True,
            deadline=time.monotonic() + 12,
        )
    if problem:
        return f"Git is unavailable inside Windows network isolation. {problem}"


def capabilities():
    offline_interpreter_problem.cache_clear()
    shell_path = shell.executable()
    if not shell_path:
        return SandboxCapabilities("Job Object", (), False, "PowerShell is unavailable.")
    with tempfile.TemporaryDirectory(prefix="zero-command-check-") as scratch:
        folder = Path(scratch).resolve() / "workspace"
        files.mkdir(folder, 0o700)
        baseline = check_access(folder)
        if baseline:
            return SandboxCapabilities("Job Object", (), False, f"Restricted token: {baseline}")
        if problem := offline_interpreter_problem():
            return SandboxCapabilities("Job Object", MODES, False, network_problem=problem)
        argv = (shell_path, "-NoProfile", "-NonInteractive", "-Command", "Write-Output 42")
        if problem := trial(folder, argv, container=True, deadline=time.monotonic() + 12):
            return SandboxCapabilities(
                "Job Object", MODES, False,
                network_problem=f"AppContainer trial failed. PowerShell: {problem}",
            )
    return SandboxCapabilities(
        "Job Object", MODES, True,
        offline_host_problem=("Windows AppContainer isolates the network in confined modes. "
                              "Full filesystem access requires network on."),
    )


def probe():
    return HostProfile(f"Windows {platform.release()}", "PowerShell", capabilities())
