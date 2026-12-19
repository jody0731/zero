"""Who is on the other end of the socket: the user's own client, or one
of ZERO's own commands.

The control socket serves the user's own clients. Each identified peer
needs a live process owned by the user and traceable to PID 1. Commands
started by ZERO are identified by their ancestry or by membership in the
server's own systemd unit. The unit or a detached server's dedicated
subreaper also identifies reparented commands.

Where the socket can't tell who connects (no peer credentials on a
system without it, a connection that isn't a Unix socket's), the request
proves the user with the app token, the text of a file only the user reads
(paths.app_token), made on first use and kept across restarts (Jupyter's
and Tailscale's way). A wrong token is refused wherever it comes; a right
one never lifts a ZERO command's limits, which the process tree decides.

For the HTTP door, the server checks both the relay and the process it
sends for. A relay calling on behalf of the server's own process has no
control authority.
"""

import hmac
import os
import secrets
import threading

import paths as home_paths
from operating_system import door, process_identity

UNSET = object()

peer_of = door.peer
Refused = process_identity.PeerRefused
UNVERIFIED_PROCESS = process_identity.UNVERIFIED_PROCESS
COMMAND_REFUSED = process_identity.COMMAND_REFUSED

# The no for a request whose sender isn't proven
UNPROVEN = ("the socket can't tell who connects here, so a request proves the "
            "user with `token`, the text of the token file ({path})")
WRONG_TOKEN = "wrong token: it isn't the text of the token file ({path})"
OTHER_USER = "this server is another user's"
TOKEN_BYTES = 32


class AppToken:
    """The token file: made on first use (whole, the user's alone), read
    again when it changes, so removing it and starting the server again
    makes a new one."""

    # All instances for a server share the first-start publication lock.
    _lock = threading.Lock()

    def __init__(self, path):
        self.path = path
        self.seen = None
        self.text = None

    def make(self):
        """The file, made now if missing."""
        with self._lock:
            return self._make()

    def _make(self):
        if not self.path.exists():
            home_paths.write_whole(self.path, secrets.token_urlsafe(TOKEN_BYTES)
                                   + "\n", mode=0o600)
        return self.path

    def current(self):
        with self._lock:
            return self._current()

    def _current(self):
        try:
            stat = self.path.stat()
        except FileNotFoundError:
            self._make()
            stat = self.path.stat()
        if (stat.st_mtime_ns, stat.st_ino) != self.seen:
            self.text = self.path.read_text(encoding="utf-8").strip()
            self.seen = (stat.st_mtime_ns, stat.st_ino)
        return self.text

    def matches(self, given):
        """Whether `given` is the token, compared in constant time."""
        if not isinstance(given, str) or not given:
            return False
        with self._lock:
            return hmac.compare_digest(given.encode(), self._current().encode())


def proven(conn, token, app_token):
    """The peer's pid where the socket proves it (a Unix socket's process of
    this user), or None where the token does; PermissionError, with why,
    for a peer neither proves or a wrong token."""
    pid, uid = peer_of(conn)
    if token is not None and not app_token.matches(token):
        raise Refused(WRONG_TOKEN.format(path=app_token.path))
    if pid is not None:
        if uid != door.owner():
            raise Refused(OTHER_USER)
        return pid
    if token is None:
        raise Refused(UNPROVEN.format(path=app_token.path))
    return None


class Peers:
    def __init__(self, pid=None, unit=UNSET, *, paths=None):
        self.pid = pid or os.getpid()
        self.paths = paths
        self.cgroup, self.unit, self.subreaper_pid = None, None, None
        if process_identity.uses_cgroups:
            self.cgroup, self.unit, self.subreaper_pid = process_identity.server_group(
                self.pid, **({} if unit is UNSET else {"unit": unit}),
            )

    def is_zero_command(self, pid):
        """Whether the verified process belongs to ZERO."""
        if pid is None or (type(pid) is int and (pid <= 1 or pid == self.pid)):
            return False
        try:
            self.require_user(pid)
        except process_identity.CommandRefused:
            return True
        except process_identity.PeerRefused:
            # Unverified peers are refused by require_user but not identified commands.
            return False
        return False

    def require_user(self, pid, *, relayed=False):
        """Require a live user process for every resolved non-self peer."""
        if pid is None:
            return
        if type(pid) is int and pid == self.pid:
            if relayed:
                raise process_identity.CommandRefused(COMMAND_REFUSED)
            return
        process_identity.verify_peer_outside_server(
            pid, paths=self.paths, server_unit=self.unit,
            live_cgroup=self.cgroup, live_server_pid=self.pid,
            live_subreaper_pid=self.subreaper_pid,
        )
