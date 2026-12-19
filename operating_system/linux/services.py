"""Transient user services with a detached supervisor when the manager is absent."""

from contextlib import ExitStack
import os
import shutil
import subprocess
import signal

from operating_system.linux import home_lock, process_identity


start_seconds = 10
needs_supervisor = True


def description(unit):
    return f"a systemd user unit, {unit} (log: journalctl --user -u {unit})"


def detached():
    return {"start_new_session": True, "cwd": "/"}


def available(run=subprocess.run):
    """Whether the user's systemd can start a unit."""
    if not shutil.which("systemd-run") or not shutil.which("systemctl"):
        return False
    try:
        result = run(["systemctl", "--user", "show", "--property=Version"],
                     capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def browser_command(paths, unit, argv):
    return unit_command(paths, unit, argv, server=False)


def unit_command(paths, unit, argv, *, server=True):
    """systemd-run's argv: a cgroup of its own, so a dead server's jobs die with
    it; the client's folders passed on, since the user manager's environment,
    not the terminal's, is what the server gets."""
    env = paths.environment()
    setenv = [f"--setenv={k}={v}" for k, v in env.items()]
    # The server tells its own commands from the user's clients by its unit
    # (server/peers.py)
    if server:
        setenv.append(f"--setenv=ZERO_SERVER_UNIT={unit}")
    service = "server" if server else f"HTTP door, for {paths.home}"
    unset = ["-p", "UnsetEnvironment=ZERO_CUSTODY_DIR"] if "ZERO_CUSTODY_DIR" not in env else []
    return [
        "systemd-run", "--user", f"--unit={unit}", "--collect", "--quiet",
        f"--description=ZERO's {service}", "-p", "KillMode=mixed", *unset,
        "--working-directory=/", *setenv, "--", *argv,
    ]


def separate_update(paths, argv, operation):
    """A coordinator outlives even a systemd-managed HTTP host's cgroup."""
    if not available():
        return False
    name = "zero-update-" + operation
    result = subprocess.run(unit_command(paths, name, argv, server=False),
                            stdin=subprocess.DEVNULL, capture_output=True, timeout=15)
    if result.returncode:
        raise OSError("Could not start an independent update service.")
    return True


def supervise(paths, lease, command, log_file):
    reaper_pid = os.getpid()
    with lease, process_identity.bind_role(paths.home, "supervisor"), ExitStack() as held:
        paths.make()
        # Resolve relative custody overrides against the caller's cwd before chdir(state).
        server_env = paths.environment()
        os.chdir(paths.state)
        if log_file is not None:
            from operating_system import logs
            held.enter_context(logs.redirect(log_file))
        child = None
        pending = []

        def forward(signum, _frame):
            if child is None:
                pending.append(signum)
                return
            try:
                os.kill(child, signum)
            except ProcessLookupError:
                pass

        signals = (signal.SIGTERM, signal.SIGINT)
        for signum in signals:
            signal.signal(signum, forward)
        try:
            lock_fd = lease.inheritable_fd
            env = {
                **os.environ,
                **server_env,
                process_identity.SUBREAPER_ENV: str(reaper_pid),
                home_lock.LOCK_FD_ENV: str(lock_fd),
            }
            os.set_inheritable(lock_fd, True)
            try:
                child = os.posix_spawnp(command[0], command, env, setsigdef=signals)
            finally:
                os.set_inheritable(lock_fd, False)
            for signum in pending:
                forward(signum, None)
            # The server owns its own waits. This process also receives any
            # orphans left behind if the server is killed.
            while True:
                pid, status = os.waitpid(-1, 0)
                if pid == child:
                    child = None
                    code = os.waitstatus_to_exitcode(status)
                    return code if code >= 0 else 128 - code
        finally:
            try:
                if child is not None:
                    try:
                        os.kill(child, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
            finally:
                process_identity.terminate_adopted_children(reaper_pid)
