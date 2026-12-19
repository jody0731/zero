"""Linux process identity, command ancestry, and child cleanup."""

import ctypes
import errno
import math
import os
import secrets
import select
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import weakref
from dataclasses import dataclass
from pathlib import Path
from types import FunctionType, ModuleType

from operating_system.linux import home_lock

uses_cgroups = True
PROC = Path("/proc")
UNIT_ENV = "ZERO_SERVER_UNIT"
SUBREAPER_ENV = "ZERO_SERVER_SUBREAPER_PID"
ROLES = ("server", "supervisor")
EXITED_STATES = ("Z", "X", "x")
UNVERIFIED_PROCESS = "the peer's process could not be verified"
COMMAND_REFUSED = "Control access is reserved for the user's own clients, outside ZERO's commands."
REAP_SECONDS = 0.05
LAUNCH_SETTLE_SECONDS = 1.0
CHILD_CLEANUP_MESSAGE = "ZERO's server is cleaning up its children"


class PeerRefused(PermissionError):
    """The identified process cannot use ZERO's control door."""


class CommandRefused(PeerRefused):
    """The peer belongs to ZERO's own commands."""


def process_owner(pid, proc=PROC):
    """The real UID reported by the kernel, or None when unavailable."""
    try:
        lines = (proc / str(pid) / "status").read_text(errors="replace").splitlines()
    except OSError:
        return None
    for line in lines:
        key, sep, rest = line.partition(":")
        if sep and key == "Uid":
            uid = rest.split()
            return int(uid[0]) if uid and uid[0].isdecimal() else None
    return None


def process_stat(pid, proc):
    try:
        text = (proc / str(pid) / "stat").read_text(errors="replace")
    except OSError:
        return None, None
    # The command's name can contain spaces and parentheses.
    fields = text.rpartition(")")[2].split()
    if len(fields) < 2 or not fields[1].isdecimal():
        return None, None
    return fields[0], int(fields[1])


def process_parent(pid, proc=PROC):
    state, parent = process_stat(pid, proc)
    return parent if state not in EXITED_STATES else None


def process_state(pid, proc=PROC):
    state, _ = process_stat(pid, proc)
    return state


def process_cgroup(pid, proc=PROC):
    try:
        return (proc / str(pid) / "cgroup").read_text(errors="replace")
    except OSError:
        return None


def in_server_unit(cgroup, unit):
    return bool(cgroup and unit and any(
        f"{unit}.service" in line.split(":", 2)[-1].split("/")
        for line in cgroup.splitlines()
    ))


def unix_peer(conn):
    """(pid, uid) of the connected Unix socket, or (None, None)."""
    try:
        data = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    except (OSError, AttributeError):
        return None, None
    pid, uid, _ = struct.unpack("3i", data)
    return (pid, uid) if pid else (None, None)


def socket_listener_pid(path):
    """A same-UID Unix listener's PID, or None for an absent or stale socket."""
    try:
        path.lstat()
    except FileNotFoundError:
        return None
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(0.2)
        try:
            conn.connect(str(path))
        except (FileNotFoundError, ConnectionRefusedError):
            return None
        pid, uid = unix_peer(conn)
        if pid is None or pid <= 1 or uid != os.getuid():
            raise PermissionError(f"Could not verify the listener at {path}")
        return pid


def process_holds_socket(pid, inode, proc=PROC):
    target = f"socket:[{inode}]"
    try:
        descriptors = list((proc / str(pid) / "fd").iterdir())
    except OSError:
        return False
    for descriptor in descriptors:
        try:
            if os.readlink(descriptor) == target:
                return True
        except OSError:
            continue
    return False


class RoleRegistration:
    """Keep an abstract role address bound for this process's lifetime."""

    def __init__(self, stream):
        self._stream = stream

    def close(self):
        self._stream.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def bind_role(home, role):
    if role not in ROLES:
        raise ValueError(f"Unknown ZERO process role {role!r}")
    address = f"\0zero:{os.getuid()}:{home_lock.home_id(home)}:{role}:{os.getpid()}:{secrets.token_hex(8)}"
    stream = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM | socket.SOCK_CLOEXEC)
    try:
        stream.bind(address.encode("ascii"))
        return RoleRegistration(stream)
    except BaseException:
        stream.close()
        raise


class ProcessTarget:
    """A PID pinned to one process for liveness checks and signaling."""

    def __init__(self, pid, pidfd):
        self.pid = pid
        self.pidfd = pidfd

    def send_signal(self, signum):
        signal.pidfd_send_signal(self.pidfd, signum)

    def wait_exited(self, timeout):
        lifetime = select.poll()
        lifetime.register(self.pidfd, select.POLLIN)
        return any(events & select.POLLIN for _, events in lifetime.poll(math.ceil(timeout * 1000)))

    def close(self):
        if self.pidfd is not None:
            os.close(self.pidfd)
            self.pidfd = None


def pin_process(pid, uid, proc):
    if type(pid) is not int or pid < 2:
        return None
    try:
        target = ProcessTarget(pid, os.pidfd_open(pid))
    except (OSError, OverflowError, AttributeError):
        return None
    state = process_state(pid, proc)
    if (process_owner(pid, proc) != uid or state is None or state in EXITED_STATES
            or target.wait_exited(0)):
        target.close()
        return None
    return target


def pin_role_holders(home, roles, uid, proc):
    """Match abstract role addresses to the processes holding their sockets."""
    expected_home = home_lock.home_id(home)
    holders = []
    unverified = 0
    unverified_pids = set()
    lines = (proc / "net" / "unix").read_text(errors="replace").splitlines()[1:]
    for line in lines:
        fields = line.split(maxsplit=7)
        if len(fields) != 8:
            continue
        parts = fields[-1].split(":")
        if (len(parts) != 6 or parts[:3] != ["@zero", str(uid), expected_home]
                or parts[3] not in roles):
            continue
        role, raw_pid, nonce = parts[3:]
        raw_inode = fields[6]
        pid = int(raw_pid) if raw_pid.isdecimal() else 0
        target = None
        if (pid > 1 and raw_inode.isdecimal() and int(raw_inode) > 0
                and len(nonce) == 16 and all(char in "0123456789abcdef" for char in nonce)):
            target = pin_process(pid, uid, proc)
        if target is not None:
            inode = int(raw_inode)
            if process_holds_socket(target.pid, inode, proc) and not target.wait_exited(0):
                holders.append((role, target, inode))
                continue
            target.close()
        unverified += 1
        if pid > 1:
            unverified_pids.add(pid)
    return holders, unverified, unverified_pids


def discover_role_holders(home, roles=ROLES, *, uid=None, proc=PROC):
    """Return verified holders, the unverified socket count, and their named PIDs."""
    expected_uid = os.getuid() if uid is None else uid
    holders, unverified, unverified_pids = pin_role_holders(home, roles, expected_uid, proc)
    try:
        return sorted({(role, target.pid) for role, target, _ in holders}), unverified, unverified_pids
    finally:
        for _, target, _ in holders:
            target.close()


def verify_peer_outside_server(
        pid, *, paths=None, server_unit=None, live_cgroup=None, live_server_pid=None,
        live_subreaper_pid=None, revalidate_peer=None, proc=PROC):
    """Check a resolved peer through the same kernel evidence on both doors."""
    uid = os.getuid()
    target = pin_process(pid, uid, proc)
    if target is None:
        raise PeerRefused(UNVERIFIED_PROCESS)
    try:
        group = process_cgroup(pid, proc) if server_unit or live_cgroup else None
        if live_cgroup is not None and group is None:
            raise PeerRefused(UNVERIFIED_PROCESS)
        seen = set()
        current = pid
        while current != 1:
            if current is None or current < 2 or current in seen:
                raise PeerRefused(UNVERIFIED_PROCESS)
            seen.add(current)
            current = process_parent(current, proc)

        server_pids = {live_server_pid}
        if live_subreaper_pid == os.getppid():
            server_pids.add(live_subreaper_pid)
        from_legacy_server = False
        if paths is not None and live_server_pid is None:
            holders, _, unverified_pids = discover_role_holders(paths.home, uid=uid, proc=proc)
            if seen & unverified_pids:
                raise PeerRefused(UNVERIFIED_PROCESS)
            server_pids.update(holder_pid for _, holder_pid in holders)
            if home_lock.legacy_lock_is_exclusive(paths.lock):
                from_legacy_server = any(
                    process_owner(ancestor, proc) == uid
                    and home_lock.pid_holds_legacy_flock_write(ancestor, paths.lock, proc=proc)
                    for ancestor in seen
                )

        if ((revalidate_peer is not None and not revalidate_peer())
                or target.wait_exited(0)):
            raise PeerRefused(UNVERIFIED_PROCESS)
        if (seen & server_pids or from_legacy_server or in_server_unit(group, server_unit)
                or (live_cgroup is not None and group == live_cgroup)):
            raise CommandRefused(COMMAND_REFUSED)
    except PeerRefused:
        raise
    except (OSError, ValueError):
        raise PeerRefused(UNVERIFIED_PROCESS) from None
    finally:
        target.close()


@dataclass(frozen=True)
class StopResolution:
    status: str
    target: ProcessTarget | None = None
    detail: str | None = None


def resolve_live_server_target(paths):
    """Resolve both generations of server before permitting a force-stop."""
    pinned = []
    issued = None
    try:
        uid = os.getuid()
        holders, unverified, _ = pin_role_holders(paths.home, ("server",), uid, PROC)
        pinned.extend(target for _, target, _ in holders)
        current = {}
        for _, target, inode in holders:
            if (home_lock.pid_holds_server_admission(target.pid, paths.home)
                    and process_holds_socket(target.pid, inode) and not target.wait_exited(0)):
                current[target.pid] = target
            else:
                unverified += 1

        legacy = None
        exclusive = home_lock.legacy_lock_is_exclusive(paths.lock)
        listener = socket_listener_pid(paths.socket)
        if exclusive and listener is not None:
            candidate = pin_process(listener, uid, PROC)
            if candidate is not None:
                pinned.append(candidate)
                if (home_lock.pid_holds_legacy_flock_write(listener, paths.lock)
                        and not candidate.wait_exited(0)):
                    legacy = candidate

        if unverified:
            return StopResolution("ambiguous", detail="a server role could not be verified")
        if exclusive and legacy is None:
            return StopResolution("ambiguous", detail="the legacy server lock has no verified listener")
        if listener is not None and listener not in current and legacy is None:
            return StopResolution("ambiguous", detail="the server socket has no verified lock holder")
        verified = dict(current)
        if legacy is not None:
            verified[legacy.pid] = legacy
        if len(verified) > 1:
            return StopResolution("ambiguous", detail="multiple live server processes were found")
        if not verified:
            if home_lock.SERVER in home_lock.active_slots(paths.home):
                supervisors, _, _ = pin_role_holders(paths.home, ("supervisor",), uid, PROC)
                pinned.extend(target for _, target, _ in supervisors)
                if not any(
                    home_lock.pid_holds_server_admission(target.pid, paths.home)
                    and process_holds_socket(target.pid, inode)
                    and not target.wait_exited(0)
                    for _, target, inode in supervisors
                ):
                    return StopResolution(
                        "ambiguous", detail="server admission has no verified server or supervisor",
                    )
            return StopResolution("not_running")
        issued = next(iter(verified.values()))
        return StopResolution("target", issued)
    except (OSError, ValueError) as error:
        return StopResolution("ambiguous", detail=str(error))
    finally:
        for target in pinned:
            if target is not issued:
                target.close()


def enable_subreaper():
    if sys.platform == "linux":
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(36, 1, 0, 0, 0) != 0:
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error))


def _thread_children(pid, tid, *, proc=PROC):
    try:
        with open(f"{proc}/{pid}/task/{tid}/children", "rb") as stream:
            return {int(child) for child in stream.read().split() if child.isdigit()}
    except OSError:
        return None


def _thread_state(pid, tid, *, proc=PROC):
    return process_state(tid, proc=proc / str(pid) / "task")


def _could_belong_to_active_fork(zpid, active_tids, tracked, *, pid=None, proc=PROC):
    pid = os.getpid() if pid is None else pid
    for tid in active_tids:
        children = _thread_children(pid, tid, proc=proc)
        if children is None:
            return True
        if zpid not in children:
            continue
        # A thread blocked in vfork can have only one in-flight child.
        if _thread_state(pid, tid, proc=proc) == "D" and any(
            other != zpid and process_state(other, proc=proc) not in (None, *EXITED_STATES)
            for other in children - tracked
        ):
            continue
        return True
    return False


def direct_children_of(pid, *, proc=PROC):
    """Direct children attached to any thread of the process."""
    children = set()
    used_task_children = False
    task_root = f"{proc}/{pid}/task"
    try:
        tids = os.listdir(task_root)
    except OSError:
        tids = ()
    for tid in tids:
        thread_children = _thread_children(pid, tid, proc=proc)
        if thread_children is None:
            continue
        used_task_children = True
        children.update(thread_children)
    if used_task_children:
        return children
    try:
        entries = os.listdir(proc)
    except OSError:
        return children
    return {int(name) for name in entries if name.isdigit()
            and process_stat(name, proc)[1] == pid}


def terminate_adopted_children(reaper_pid):
    """Kill and reap remaining children, including descendants adopted on exit."""
    while True:
        try:
            exited, _ = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return
        if exited:
            continue
        for child in direct_children_of(reaper_pid):
            _kill_child(child, retry_recoverable=True)
        # A child exiting during the kernel's list traversal can hide a sibling
        # from that traversal. Check again until waitpid confirms there are none.
        time.sleep(REAP_SECONDS)


def _kill_child(pid, *, retry_recoverable=False):
    # A fork can return after shutdown has already reaped its child.
    try:
        pidfd = os.pidfd_open(pid)
        try:
            if os.waitid(os.P_PIDFD, pidfd, os.WEXITED | os.WNOHANG | os.WNOWAIT) is None:
                signal.pidfd_send_signal(pidfd, signal.SIGKILL)
        finally:
            os.close(pidfd)
    except (ChildProcessError, ProcessLookupError, PermissionError):
        pass
    except OSError as error:
        if not retry_recoverable or error.errno not in (
            errno.ENFILE, errno.EMFILE, errno.ENOMEM, errno.EAGAIN,
        ):
            raise


def _waitstatus_from_siginfo(info):
    if info.si_code == os.CLD_EXITED:
        return (info.si_status & 0xFF) << 8
    if info.si_code == os.CLD_KILLED:
        return info.si_status & 0x7F
    if info.si_code == os.CLD_DUMPED:
        return (info.si_status & 0x7F) | 0x80
    return None


def _child_was_reaped(pid):
    try:
        os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
    except ChildProcessError:
        return True
    return False


@dataclass(slots=True)
class _PopenLaunch:
    child: subprocess.Popen
    pid: int | None = None
    early_status: int | None = None


class ChildReaper:
    """Reap orphaned helpers while each Popen keeps its own child's status."""

    def __init__(self):
        from asyncio import get_running_loop, unix_events

        enable_subreaper()
        self._lock = threading.RLock()
        self._state_changed = threading.Condition(self._lock)
        self._active_forks: dict[object, int] = {}
        self._early_statuses: dict[int, tuple[int, set[object]]] = {}
        self._pending_launches = 0
        self._tracked = {}
        self._stopping = threading.Event()
        popen = self._popen = subprocess.Popen
        original_execute_child = self._original_execute_child = popen._execute_child
        self._try_wait = popen._try_wait
        self._internal_poll = popen._internal_poll
        self._fork_exec = subprocess._fork_exec
        self._use_posix_spawn = subprocess._USE_POSIX_SPAWN
        self._child_watcher_handlers = {
            watcher: watcher.add_child_handler
            for watcher in (unix_events._PidfdChildWatcher, unix_events._ThreadedChildWatcher)
        }
        launch_slot = threading.local()

        def fork_exec(*args):
            launch = getattr(launch_slot, "current", None)
            token, tid = object(), threading.get_native_id()
            with self._lock:
                if self._stopping.is_set():
                    raise RuntimeError(CHILD_CLEANUP_MESSAGE)
                self._active_forks[token] = tid
            pid = None
            try:
                pid = self._fork_exec(*args)
                return pid
            finally:
                with self._lock:
                    try:
                        if pid is not None:
                            if launch is not None:
                                launch.pid = pid
                            if self._stopping.is_set():
                                _kill_child(pid, retry_recoverable=True)
                            elif launch is not None:
                                early = self._early_statuses.get(pid)
                                # A saved status may belong to an orphan that used the same PID.
                                if early is not None and token in early[1] and _child_was_reaped(pid):
                                    launch.early_status, _ = self._early_statuses.pop(pid)
                                else:
                                    self._tracked[pid] = weakref.ref(launch.child)
                    finally:
                        del self._active_forks[token]
                        if self._early_statuses:
                            for early_pid, (_, candidates) in tuple(self._early_statuses.items()):
                                candidates.discard(token)
                                if not candidates:
                                    del self._early_statuses[early_pid]
                        if not self._active_forks:
                            self._state_changed.notify_all()

        def wait_after_exec_failure(pid, options):
            launch = getattr(launch_slot, "current", None)
            if launch is None or pid != launch.pid:
                return os.waitpid(pid, options)
            if launch.early_status is not None:
                return pid, launch.early_status
            # Keep this wait ordered with shutdown taking ownership of tracked children.
            with self._lock:
                owner = self._tracked.get(pid)
                if self._stopping.is_set() or owner is None or owner() is not launch.child:
                    raise ChildProcessError(errno.ECHILD, os.strerror(errno.ECHILD))
                return os.waitpid(pid, options)

        launch_os = ModuleType(os.__name__)
        launch_os.__dict__.update(vars(os), waitpid=wait_after_exec_failure)
        # An in-flight launch must still use the guarded fork after the global hooks are restored.
        self._execute_child = FunctionType(
            original_execute_child.__code__,
            {**original_execute_child.__globals__, "os": launch_os,
             "_fork_exec": fork_exec, "_USE_POSIX_SPAWN": False},
            original_execute_child.__name__, original_execute_child.__defaults__,
            original_execute_child.__closure__,
        )

        def release_wait_owner(child, pid):
            # A completed Popen can still be polled after Linux reuses its PID.
            reference = self._tracked.get(pid)
            if reference is not None and reference() is child:
                del self._tracked[pid]
                return True
            return False

        def execute_child(child, *args, **kwargs):
            launch = _PopenLaunch(child)
            previous = getattr(launch_slot, "current", None)
            with self._lock:
                if self._stopping.is_set():
                    raise RuntimeError(CHILD_CLEANUP_MESSAGE)
                self._pending_launches += 1
            launched = False
            try:
                launch_slot.current = launch
                self._execute_child(child, *args, **kwargs)
                launched = True
            finally:
                launch_slot.current = previous
                with self._lock:
                    stopping = self._stopping.is_set()
                    canceled = launched and stopping
                    try:
                        if not stopping and launch.early_status is not None and child.returncode is None:
                            child._handle_exitstatus(launch.early_status)
                        has_exit_code = child.returncode is not None
                        if canceled or (stopping and not has_exit_code):
                            # Shutdown owns the wait, including when Popen has no exit code.
                            child._child_created = False
                        if stopping or not launched or has_exit_code:
                            # Shutdown owns any child it has already taken out of the map.
                            if release_wait_owner(child, launch.pid) and stopping and not has_exit_code:
                                _kill_child(launch.pid, retry_recoverable=True)
                    finally:
                        self._pending_launches -= 1
                        if self._pending_launches == 0:
                            self._state_changed.notify_all()
                if canceled:
                    raise RuntimeError(CHILD_CLEANUP_MESSAGE)

        def try_wait(child, flags):
            # The orphan sweep leaves tracked children to their Popen waiters.
            pid, status = self._try_wait(child, flags)
            if pid == child.pid:
                with self._lock:
                    release_wait_owner(child, pid)
            return pid, status

        def internal_poll(child, *args, **kwargs):
            # CPython's poll() and destructor can reap without _try_wait().
            status = self._internal_poll(child, *args, **kwargs)
            if status is not None:
                with self._lock:
                    release_wait_owner(child, child.pid)
            return status

        def watch_with_exit_status(add_child_handler):
            def watch(watcher, pid, callback, *args):
                if len(args) == 1 and isinstance(args[0], unix_events._UnixSubprocessTransport):
                    child = args[0].get_extra_info("subprocess")
                    status = child.returncode
                    if status is not None:
                        # A recovered status can outlive the PID that produced it.
                        get_running_loop().call_soon(callback, pid, status, *args)
                        return
                return add_child_handler(watcher, pid, callback, *args)

            return watch

        self._thread = threading.Thread(target=self._reap, name="zero-child-reaper", daemon=True)
        subprocess._USE_POSIX_SPAWN = False
        subprocess._fork_exec = fork_exec
        popen._try_wait = try_wait
        popen._internal_poll = internal_poll
        popen._execute_child = execute_child
        try:
            for watcher, add_child_handler in self._child_watcher_handlers.items():
                watcher.add_child_handler = watch_with_exit_status(add_child_handler)
            self._thread.start()
        except BaseException:
            self._uninstall()
            raise

    def _uninstall(self):
        self._popen._execute_child = self._original_execute_child
        self._popen._try_wait = self._try_wait
        self._popen._internal_poll = self._internal_poll
        subprocess._fork_exec = self._fork_exec
        subprocess._USE_POSIX_SPAWN = self._use_posix_spawn
        for watcher, add_child_handler in self._child_watcher_handlers.items():
            watcher.add_child_handler = add_child_handler

    def _prune_tracked(self):
        # Asyncio's child watcher reaps directly and sets Popen.returncode.
        for pid, reference in tuple(self._tracked.items()):
            owner = reference()
            if owner is None or owner.returncode is not None:
                del self._tracked[pid]
            # Keep the wait owner weakly held between sweeps.
            del owner

    @staticmethod
    def _reap_pidfd(pidfd):
        try:
            return os.waitid(os.P_PIDFD, pidfd, os.WEXITED | os.WNOHANG)
        except ChildProcessError:
            return None

    def _try_reap_untracked(self, zpid):
        # Pin before the ownership snapshot so PID reuse cannot redirect the wait.
        try:
            pidfd = os.pidfd_open(zpid)
        except OSError:
            return False
        try:
            with self._lock:
                self._prune_tracked()
                if zpid in self._tracked:
                    return False
                active_tids = tuple(self._active_forks.values())
                if not active_tids:
                    self._reap_pidfd(pidfd)
                    return True
                active_tokens = set(self._active_forks)
                tracked = set(self._tracked)

            if _could_belong_to_active_fork(zpid, active_tids, tracked):
                return False

            with self._lock:
                self._prune_tracked()
                if zpid in self._tracked:
                    return False
                info = self._reap_pidfd(pidfd)
                still_active = active_tokens & self._active_forks.keys()
                # The kernel's children list can omit a PID when a sibling exits.
                if still_active and info is not None:
                    status = _waitstatus_from_siginfo(info)
                    if status is not None:
                        self._early_statuses[zpid] = (status, still_active)
                return True
        finally:
            os.close(pidfd)

    def _reap_once(self):
        while True:
            # Peek without reaping so idle ticks do zero /proc thread-table scans.
            try:
                ready = os.waitid(os.P_ALL, 0, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            except ChildProcessError:
                with self._lock:
                    self._prune_tracked()
                return
            if ready is None:
                with self._lock:
                    self._prune_tracked()
                return
            zpid = ready.si_pid
            if self._try_reap_untracked(zpid):
                continue
            # The first zombie may have a wait owner. Look for orphans behind it.
            children = direct_children_of(os.getpid())
            with self._lock:
                children.difference_update(self._tracked)
            children.discard(zpid)
            for pid in children:
                if process_state(pid) == "Z":
                    self._try_reap_untracked(pid)
            return

    def _reap(self):
        while not self._stopping.wait(REAP_SECONDS):
            self._reap_once()

    def shutdown_cleanup(self, drained: bool):
        """Take over all waits, including running Popen children if drain timed out."""
        self._stopping.set()
        self._thread.join()
        reaper_pid = os.getpid()
        try:
            with self._lock:
                self._tracked.clear()
                self._early_statuses.clear()
            # An admitted fork can still create a child after shutdown begins.
            while True:
                terminate_adopted_children(reaper_pid)
                with self._lock:
                    if not self._active_forks:
                        break
                    self._state_changed.wait(timeout=REAP_SECONDS)
            # Launches still outside the fork gate cannot create a child.
            deadline = time.monotonic() + LAUNCH_SETTLE_SECONDS
            while True:
                with self._lock:
                    if self._pending_launches == 0:
                        break
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    self._state_changed.wait(timeout=min(REAP_SECONDS, remaining))
                terminate_adopted_children(reaper_pid)
            terminate_adopted_children(reaper_pid)
        finally:
            self._uninstall()


def server_group(pid, **options):
    unit = options.get("unit", os.environ.get(UNIT_ENV))
    mine = process_cgroup(pid) if unit else None
    if not in_server_unit(mine, unit):
        unit, mine = None, None
    parent = os.getppid()
    if (pid != os.getpid() or parent <= 1 or os.environ.get(SUBREAPER_ENV) != str(parent)
            or process_owner(parent) != os.getuid()):
        parent = None
    return mine, unit, parent


def pin(pid):
    result = pin_process(pid, os.getuid(), PROC)
    if result is None:
        raise PeerRefused(UNVERIFIED_PROCESS)
    return result


def running_from(folder, proc=PROC, own=None):
    """The pids of processes running from `folder` (their program, or a path
    among their arguments, inside it), less this one. Only the user's own
    processes can run from the user's folders, and those /proc always
    shows; with no /proc, every folder counts as in use (None)."""
    own = os.getpid() if own is None else own
    inside = os.path.realpath(folder) + os.sep
    if not proc.is_dir():
        return None
    found = []
    for entry in proc.iterdir():
        if not entry.name.isdigit() or int(entry.name) == own:
            continue
        try:
            program = os.readlink(entry / "exe")
        except OSError:
            program = ""
        try:
            arguments = (entry / "cmdline").read_bytes().split(b"\0")
        except OSError:
            arguments = []
        paths = [program] + [os.fsdecode(a) for a in arguments if a]
        if any(os.path.realpath(p).startswith(inside) for p in paths
               if p.startswith(os.sep)):
            found.append(int(entry.name))
    return found
