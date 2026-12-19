"""Find ZERO's server, or start one: the server on demand.

`server/hello` with a short timeout says whether a server runs. When none does, the
client takes startup admission, says hello again (another terminal may have just
started one) and only then starts it: as a transient systemd user unit named
after its home (`zero-server` for ~/.zero), where the user's systemd answers,
else as a detached process. It
polls until the server answers. A server that takes the connection but never
answers is reported with its pid, never replaced by a second one. Installed clients share a compatible
server across builds. A development checkout reloads its own changes when
the old server is idle.
"""

import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

from installation import coordinator, install_folder
from operating_system import door, home_lock, installation, server_python, services
from client.connection import NoAnswer, NotRunning, ProtocolError, request
from protocol import messages, version

# One hello's wait; a server still starting gets as long as a start
PROBE_SECONDS = 2
START_SECONDS = services.start_seconds
POLL_SECONDS = 0.05
# The server's own entry, so a client never loads the server's code
SERVER_SCRIPT = Path(__file__).resolve().parents[1] / "server" / "main.py"
# The server's Python: this one, isolated from the machine's Python settings,
# which are the user's (paths.own_python, which a client doesn't import)
SERVER_PYTHON = server_python()


class Hung(Exception):
    """A server holds the socket but doesn't answer."""


def hello(paths, timeout=PROBE_SECONDS):
    """The running server's hello, or None when no server answers the socket.
    Raises NoAnswer for a server that took the connection and said nothing."""
    payload = messages.request("server/hello", protocol=version.PROTOCOL)
    try:
        reply = request(paths.socket, payload, timeout)
    except NoAnswer:
        raise
    except NotRunning:
        return None
    if not reply.get("ok"):
        raise ProtocolError(reply.get("error", "hello refused"))
    return reply


def server_pid(paths):
    """The socket's PID for a hung server, or the PID named by an old server."""
    try:
        pid = door.listener_pid(paths.socket)
        if pid and pid > 1:
            return str(pid)
    except (OSError, AttributeError):
        pass
    try:
        with paths.lock.open("rb") as lock:
            first = lock.readline(256).strip()
        return first.decode("ascii") if first.isdigit() else "?"
    except OSError:
        return "?"


busy_text = messages.busy_text


def probe(paths, seconds=START_SECONDS):
    """hello, giving a server that takes connections but is still starting (its
    boot repair) up to `seconds` to answer."""
    deadline = time.monotonic() + seconds
    while True:
        try:
            return hello(paths)
        except NoAnswer:
            if time.monotonic() >= deadline:
                raise Hung(
                    f"ZERO's server (pid {server_pid(paths)}) doesn't answer; "
                    "stop it with: zero server stop --force"
                ) from None


def server_entry(paths):
    """Resolve only after START and the second probe, once per launch."""
    store = install_folder.installed()
    if store is None:
        return [*SERVER_PYTHON, str(SERVER_SCRIPT)]
    try:
        engine = store.newest(paths.home, protocol=version.PROTOCOL, features=version.REQUIRED_FEATURES)
    except (install_folder.InstallError, OSError) as error:
        raise NotRunning(str(error)) from None
    return [*installation.server(engine), str(engine / "zero/server/main.py")]


def ensure_server(paths, unit=None, command=None, popen=subprocess.Popen,
                  run=subprocess.run, systemd=None, seconds=START_SECONDS,
                  report=None, kept_older=None):
    """Make sure a server of this code answers. `unit`: the systemd unit's name,
    the home's own when None (tests pass a throwaway one). `command`: the
    server's argv (tests: a scripted server). `systemd`: True or False to choose,
    None to ask the user's systemd. `kept_older()`: called when a busy server
    of older code stays until it is idle (the full screen says so)."""
    report = report or (lambda text: print(text, file=sys.stderr))
    unit = unit or paths.unit
    reply = probe(paths, seconds)
    if reply is not None and server_is_current(paths, reply, report, seconds,
                                               kept_older):
        return reply
    with StartLock(paths, seconds):
        # A coordinator may have left an unfinished transaction while we waited.
        try:
            coordinator.ensure_startable(install_folder.installed())
        except (install_folder.Busy, install_folder.InstallError) as error:
            raise NotRunning(str(error)) from None
        # Another terminal may have started one while this one waited
        reply = probe(paths, seconds)
        if reply is not None and server_is_current(paths, reply, report, seconds,
                                                   kept_older):
            return reply
        # START serializes launchers. APP_WRITE keeps maintenance out from
        # the read-only check until the server takes its own admission.
        try:
            admission = home_lock.acquire_app_write_lock(paths.home, wait_seconds=seconds)
        except home_lock.HomeLockBusy as error:
            raise NotRunning(str(error)) from None
        with admission:
            entry = server_entry(paths)
            checked = subprocess.run(
                [*entry, "--check-home", str(paths.home)],
                capture_output=True, text=True,
            )
            if checked.returncode:
                raise NotRunning(checked.stderr.strip())
            argv = command if command is not None else entry
            if systemd is None:
                systemd = services.available(run)
            return start(paths, unit, argv, popen, run, systemd, seconds, report, entry)

def shutdown(paths, timeout=5, protocol=None, **fields):
    """Stop only a server that understands this request."""
    if protocol is not None and protocol < version.OLDEST:
        raise ProtocolError(f"Stop the protocol {protocol} server with its matching ZERO.")
    stop = messages.request("server/stop", **fields)
    stop.update(protocol=version.PROTOCOL, id=str(uuid.uuid4()), version=version.release())
    return request(paths.socket, stop, timeout)


# Said when a server of older code stays, busy, until it is idle
KEPT_OLDER = "ZERO's server runs older code; it is replaced once it is idle."


def server_is_current(paths, reply, report, seconds, kept_older=None):
    """True if the server runs this code, or is busy and stays for now; False
    once an idle server of another build has gone, so a fresh one starts.
    `kept_older()`: called when an older one stays."""
    kept_older = kept_older or (lambda: None)
    if reply["protocol"] < version.OLDEST:
        raise ProtocolError(
            f"Stop the protocol {reply['protocol']} server with its matching ZERO. "
            "To force it to stop, run zero server stop --force."
        )

    if install_folder.release_folder() is not None:
        missing = set(version.REQUIRED_FEATURES).difference(reply.get("features", ()))
        if missing:
            raise ProtocolError("The running server lacks " + ", ".join(sorted(missing))
                                + ". Stop it with zero server stop to start a compatible engine.")
        return True

    def busy():
        report(KEPT_OLDER)
        kept_older()
        return True

    if reply["build"] == version.build_hash() or newer(reply):
        return True
    if reply.get("busy_with"):
        return busy()
    stopping = shutdown(paths, PROBE_SECONDS, protocol=reply["protocol"], reason="restart")
    if not stopping.get("stopping"):
        # It got busy in the meantime
        return busy()
    report("ZERO's server runs older code: restarting it.")
    deadline = time.monotonic() + seconds
    while hello(paths) is not None:
        if time.monotonic() >= deadline:
            raise NotRunning("ZERO's old server did not exit")
        time.sleep(POLL_SECONDS)
    return False


def newer(reply):
    """Whether the server runs a newer release than this client: it answers
    in this client's protocol, and stays."""
    if reply.get("server_protocol", reply["protocol"]) > version.PROTOCOL:
        return True
    theirs = version.release_order(reply.get("version") or "")
    return theirs > version.release_order(version.release())


class StartLock:
    """Startup admission held while a client starts the server."""

    def __init__(self, paths, seconds):
        self.paths = paths
        self.seconds = seconds
        self.lease = None

    def __enter__(self):
        try:
            self.lease = home_lock.acquire_start_lock(self.paths, wait_seconds=self.seconds)
        except home_lock.HomeLockBusy:
            raise NotRunning(
                "another zero has been starting ZERO's server for "
                f"{self.seconds} s; try again"
            ) from None
        return self

    def __exit__(self, *args):
        self.lease.close()


def unit_command(paths, unit, argv):
    return services.unit_command(paths, unit, argv)


def start(paths, unit, argv, popen, run, systemd, seconds, report, entry=None):
    entry = entry or [*SERVER_PYTHON, str(SERVER_SCRIPT)]
    deadline = time.monotonic() + seconds
    if systemd:
        how = services.description(unit)
        # An old unit of that name still stopping: wait and try again
        while True:
            result = run(unit_command(paths, unit, argv), capture_output=True,
                         text=True, timeout=seconds)
            if result.returncode == 0:
                break
            if time.monotonic() >= deadline:
                raise NotRunning(
                    f"ZERO's server could not start as {unit}: "
                    f"{result.stderr.strip()}"
                )
            time.sleep(0.2)
    else:
        how = f"a detached process (log: {paths.server_log})"
        log_args = ["--log-file", str(paths.server_log.absolute())]
        if services.needs_supervisor:
            argv = [*entry, "--subreaper", *log_args, *argv]
        elif argv[:len(entry)] == entry:
            argv = [*argv, *log_args]
        try:
            child_env = dict(os.environ)
            child_env.pop("ZERO_CUSTODY_DIR", None)
            child_env.update(paths.environment())
            popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                  stderr=subprocess.DEVNULL, **services.detached(),
                  env=child_env)
        except (OSError, subprocess.SubprocessError) as error:
            raise NotRunning(f"ZERO's server could not start: {error}") from error
    while time.monotonic() < deadline:
        try:
            reply = hello(paths, timeout=0.5)
        except NoAnswer:
            reply = None
        if reply is not None:
            report(f"Started ZERO's server as {how} (pid {reply['pid']}).")
            return reply
        time.sleep(POLL_SECONDS)
    raise NotRunning(f"ZERO's server did not answer after starting as {how}")
