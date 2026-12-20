"""Values that cross the host boundary and the specific operations each caller needs."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Protocol

if TYPE_CHECKING:
    from operating_system.display import Bounds, RawCapture


MODES = ("readOnly", "workspace", "full")


@dataclass(frozen=True, slots=True)
class SandboxCapabilities:
    engine: str
    modes: tuple[str, ...]
    blocks_network: bool
    problem: str = ""
    network_problem: str = ""
    offline_host_problem: str = ""

    @property
    def networks(self):
        if not self.modes:
            return ()
        return ("off", "on") if self.blocks_network else ("on",)

    def unavailable(self, mode=None, network=None):
        if not self.modes or (mode in MODES and mode not in self.modes):
            return self.problem or f"Mode {mode!r} is unavailable."
        if network == "off" and not self.blocks_network:
            return self.network_problem or "Network isolation is unavailable."
        if network == "off" and mode == "full" and self.offline_host_problem:
            return self.offline_host_problem
        return None


@dataclass(frozen=True, slots=True)
class HostProfile:
    os_name: str
    shell: str
    sandbox: SandboxCapabilities

    @property
    def dialect(self):
        return self.shell.casefold()


@dataclass(frozen=True, slots=True)
class PeerIdentity:
    pid: int
    owner: int | str
    started_at: int


class SandboxError(Exception):
    """Confinement could not be established before a command."""


@dataclass(frozen=True, slots=True)
class Worktree:
    path: Path
    identity: tuple[int, int]
    admin_dir: Path
    admin_identity: tuple[int, int]
    common_dir: Path
    common_identity: tuple[int, int]


WORKTREE_ADMIN_PROTECTED = ("gitdir", "commondir", "config.worktree")


@dataclass(frozen=True, slots=True)
class MountPlan:
    workspace: Path
    scratch: Path | None
    writable: tuple[Path, ...] | None
    hidden: tuple[Path, ...]
    readable: tuple[Path, ...]
    protected: tuple[Path, ...]
    network: str
    workspace_identity: tuple[int, int] | None = None
    worktrees: tuple[Worktree, ...] = ()
    early_covers: tuple[Path, ...] = ()
    custody: tuple[Path, ...] = ()
    shown: tuple[tuple[str, Path], ...] = ()
    checkouts: tuple[Path, ...] = ()
    runtime: tuple[Path, ...] = ()
    inputs: tuple[tuple[Path, Path], ...] = ()
    reader: Path | None = None
    reader_file: Path | None = None
    host_reads: bool = False
    explicit: bool = False
    agent_workspace: bool = False
    workspace_only: bool = False
    no_changes: bool = False

    @property
    def strict(self):
        return self.reader is None and (self.no_changes or self.workspace_only)

    @property
    def writable_worktrees(self):
        return tuple(wt for wt in self.worktrees
                     if any(path.is_relative_to(wt.path) for path in self.writable or ()))

    @property
    def write_roots(self):
        if self.writable is None:
            return None
        roots = self.writable
        roots += tuple(wt.admin_dir for wt in self.writable_worktrees)
        if self.reader:
            roots += (self.reader,)
        elif self.scratch and not self.strict:
            roots += (self.scratch,)
        return roots


@dataclass(frozen=True, slots=True)
class CommandScript:
    folder: Path
    content: bytes
    system_tls: bool = False


@dataclass(frozen=True, slots=True)
class ShellCommand:
    argv: tuple[str, ...]
    script: CommandScript | None = None


@dataclass(frozen=True, slots=True)
class SpawnSpec:
    argv: tuple[str, ...]
    plan: MountPlan
    environment: tuple[tuple[str, str], ...]
    stdin: Any = None
    stdout: Any = None
    stderr: Any = None
    cwd: Path | None = None
    extra_readable: tuple[Path, ...] = ()
    session: bool = True
    display_folders: tuple[Path, ...] = ()
    cpu_seconds: int | None = None
    memory_bytes: int | None = None
    file_bytes: int | None = None
    script: CommandScript | None = None


class SpawnedProcess(Protocol):
    pid: int
    returncode: int | None
    stdin: Any
    stdout: Any
    stderr: Any

    def poll(self) -> int | None: ...
    def wait(self, timeout=None) -> int: ...
    def communicate(self, input=None, timeout=None) -> tuple: ...
    def terminate(self) -> None: ...
    def kill(self) -> None: ...


class InteractiveTerminal(Protocol):
    """One interactive host shell, with independent input and output."""

    @classmethod
    def open(cls, directory: Path, identity: tuple[int, int], cols: int, rows: int) -> "InteractiveTerminal": ...
    def read(self, size: int) -> bytes: ...
    def write(self, data: bytes) -> None: ...
    def resize(self, cols: int, rows: int) -> None: ...
    def wait(self, timeout=None) -> int: ...
    def close(self) -> None: ...


class Sandbox(Protocol):
    def spawn(self, spec: SpawnSpec) -> SpawnedProcess: ...


class ProcessTree(Protocol):
    def stop_group(self, process: SpawnedProcess) -> None: ...


class ProcessInspector(Protocol):
    def identity(self, pid: int) -> PeerIdentity: ...


class FileLock(Protocol):
    def lock(self, fd: int, *, shared=False, blocking=True) -> None: ...
    def unlock(self, fd: int) -> None: ...


class SafeFiles(Protocol):
    def sync(self, fd: int) -> None: ...
    def replace(self, source: Path, destination: Path) -> None: ...


class LocalDoor(Protocol):
    def run_folder(self, home: Path) -> Path: ...
    def connect(self, path: Path, timeout: float): ...
    def listen(self, path: Path, backlog: int): ...
    def peer(self, connection) -> tuple[int, int | str]: ...


class CommandShell(Protocol):
    def command(self, text: str, scratch: Callable[[], str], *, background: bool) -> ShellCommand: ...


class Keyring(Protocol):
    def get(self) -> str | None: ...
    def set(self, value: str) -> None: ...


class Desktop(Protocol):
    def window_state(self) -> dict: ...
    def bounds(self) -> Bounds: ...
    def capture_raw(self, scope: str, *, window_id=None) -> RawCapture: ...


class ServiceLauncher(Protocol):
    def available(self) -> bool: ...


class Installation(Protocol):
    """The native paths, launcher and path hooks for one user's engine store."""

    command: str
    interpreter: Path

    def default_folder(self) -> Path: ...
    def default_bin(self) -> Path: ...
    def add_to_path(self, directory: Path, write_whole) -> list[str]: ...
    def remove_from_path(self, directory: Path, changes: list[str], write_whole) -> None: ...
    def retire(self, paths: list[Path], *, lock: Path, pointer: Path) -> None: ...
    def server(self, generation: Path) -> tuple[str, ...]: ...
