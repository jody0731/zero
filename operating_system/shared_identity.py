"""Lifetime checks shared by native peers which provide a process start time."""

from dataclasses import dataclass
import os


UNIT_ENV = "ZERO_SERVER_UNIT"
SUBREAPER_ENV = "ZERO_SERVER_SUBREAPER_PID"
UNVERIFIED_PROCESS = "the peer's process could not be verified"
COMMAND_REFUSED = "Control access is reserved for the user's own clients, outside ZERO's commands."


class PeerRefused(PermissionError):
    """The identified process cannot use the control door."""


class CommandRefused(PeerRefused):
    """The process belongs to ZERO's own commands."""


@dataclass(frozen=True)
class StopResolution:
    status: str
    target: object = None
    detail: str = ""


def resolve_live_server_target(paths):
    from operating_system import door, process_identity

    try:
        pid = door.listener_pid(paths.socket)
        if pid is None:
            return StopResolution("not_running")
        target = process_identity.ProcessTarget(pid)
        try:
            if target.identity.owner != door.owner() or door.listener_pid(paths.socket) != pid:
                raise PeerRefused(UNVERIFIED_PROCESS)
            return StopResolution("verified", target)
        except BaseException:
            target.close()
            raise
    except (FileNotFoundError, ConnectionRefusedError):
        return StopResolution("not_running")
    except OSError as error:
        return StopResolution("ambiguous", detail=str(error))


def verify_peer_outside_server(pid, *, live_server_pid=None, **options):
    from operating_system import door, process_identity

    try:
        target = process_identity.identity(pid)
        if target.owner != door.owner():
            raise PeerRefused(UNVERIFIED_PROCESS)
        if process_identity.in_command_tree(pid, live_server_pid or os.getpid()):
            raise CommandRefused(COMMAND_REFUSED)
        if process_identity.identity(pid) != target:
            raise PeerRefused(UNVERIFIED_PROCESS)
    except PeerRefused:
        raise
    except (ValueError, OSError, OverflowError):
        raise PeerRefused(UNVERIFIED_PROCESS) from None
