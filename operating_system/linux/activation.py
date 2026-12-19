"""Socket activation of the local browser service through the user's service manager."""

import os
import pwd
import shlex
import socket
import subprocess
from pathlib import Path

from operating_system.linux.services import available

CUSTODY_DIR_ENV = "ZERO_CUSTODY_DIR"
LISTEN_FDS_START = 3
DESCRIPTION = "ZERO's HTTP door"

SOCKET_TEXT = """\
# Written by ZERO (zero http-door install): ZERO's HTTP door's port, held
# by systemd from login; the first connection starts the door
[Unit]
Description={description}: its port, for {home}

[Socket]
ListenStream=127.0.0.1:{port}
Accept=no

[Install]
WantedBy=sockets.target
"""

SERVICE_TEXT = """\
# Written by ZERO (zero http-door install): started by {unit}.socket at the
# first connection; it leaves when idle and the socket starts it again
[Unit]
Description={description}, for {home}
Requires={unit}.socket
After={unit}.socket

[Service]
ExecStart={command}
{environment}"""


def config_folder(environ=os.environ):
    """The user's systemd unit folder, where the HTTP door's units go."""
    base = environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "systemd" / "user"


def handed_socket(environ=os.environ):
    """The listening socket systemd handed over (LISTEN_FDS), or None."""
    if environ.get("LISTEN_PID") != str(os.getpid()):
        return None
    try:
        count = int(environ.get("LISTEN_FDS", "0"))
    except ValueError:
        return None
    if count < 1:
        return None
    for name in ("LISTEN_PID", "LISTEN_FDS", "LISTEN_FDNAMES"):
        os.environ.pop(name, None)
    return socket.socket(fileno=LISTEN_FDS_START)


def reenter(listener, command):
    """Preserve systemd's socket and PID through a generation change."""
    listener.set_inheritable(True)
    os.environ.update(LISTEN_PID=str(os.getpid()), LISTEN_FDS="1")
    os.execv(command[0], command)


def unit_escaped(text):
    """A value as a unit file takes it: % starts systemd's specifiers."""
    return text.replace("%", "%%")


def _environment_line(name, value):
    if "\n" in value or "\r" in value:
        raise ValueError(f"systemd unit environment value for {name} cannot contain newlines")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError(f"systemd unit environment value for {name} cannot contain control characters")
    # Per systemd.syntax(7), double-quoted values interpret C-style escapes and specifiers.
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'Environment="{name}={unit_escaped(escaped)}"\n'


def _environment_lines(paths):
    env = paths.environment()
    lines = [_environment_line(name, value) for name, value in env.items()]
    if CUSTODY_DIR_ENV not in env:
        lines.append(f"UnsetEnvironment={CUSTODY_DIR_ENV}\n")
    return "".join(lines)


def texts(paths, command):
    """{file name: text} of the two units for this home."""
    unit = paths.http_door_unit
    home = unit_escaped(str(paths.home))
    environment = _environment_lines(paths)
    command = unit_escaped(shlex.join(command))
    return {
        f"{unit}.socket": SOCKET_TEXT.format(
            description=DESCRIPTION, home=home, port=paths.http_door_port),
        f"{unit}.service": SERVICE_TEXT.format(
            description=DESCRIPTION, home=home, unit=unit,
            command=command, environment=environment),
    }


def systemctl(*args, run=subprocess.run):
    """systemctl --user ARGS: (ok, what it said)."""
    try:
        result = run(["systemctl", "--user", *args], capture_output=True,
                     text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as error:
        return False, str(error)
    said = (result.stderr or result.stdout or "").strip()
    return result.returncode == 0, said


def install(paths, command, write_whole, folder=None, run=subprocess.run):
    """The units written (when missing or changed) and the socket enabled
    and listening: (ok, a line saying what happened)."""
    if not available(run):
        return False, ("no user systemd here: zero web starts the door, and "
                       "agents use zero mcp serve")
    folder = Path(folder) if folder else config_folder()
    unit = paths.http_door_unit
    changed = False
    for name, text in texts(paths, command).items():
        path = folder / name
        try:
            same = path.read_text() == text
        except OSError:
            same = False
        if not same:
            write_whole(path, text)
            changed = True
    if changed:
        ok, said = systemctl("daemon-reload", run=run)
        if not ok:
            return False, f"systemctl daemon-reload: {said}"
    ok, said = systemctl("enable", "--now", f"{unit}.socket", run=run)
    if not ok:
        return False, f"systemd couldn't hold 127.0.0.1:{paths.http_door_port}: {said}"
    # The engine pointer can change while the unit text stays identical.
    # Replace a running door; an idle one stays stopped until the next request.
    ok, said = systemctl("try-restart", f"{unit}.service", run=run)
    if not ok:
        return False, f"systemctl try-restart {unit}.service: {said}"
    return True, (f"systemd holds 127.0.0.1:{paths.http_door_port} for ZERO's "
                  f"HTTP door ({unit}.socket in {folder})")


def uninstall(paths, folder=None, run=subprocess.run):
    """The socket stopped and disabled, the door stopped, the units removed:
    (ok, a line)."""
    folder = Path(folder) if folder else config_folder()
    unit = paths.http_door_unit
    files = [folder / f"{unit}.socket", folder / f"{unit}.service"]
    if not any(path.exists() for path in files):
        return True, f"no units of ZERO's HTTP door in {folder}"
    for path in files:
        if path.is_symlink() or (path.exists() and not path.read_bytes().startswith(b"# Written by ZERO ")):
            return False, f"Unrecognized activation file at {path}. Left it in place."
    active = available(run)
    if active:
        for path, action in zip(files, (("disable", "--now"), ("stop",)), strict=True):
            if path.exists():
                ok, said = systemctl(*action, path.name, run=run)
                if not ok:
                    return False, f"Could not deactivate {path.name}: {said}"
    for path in files:
        path.unlink(missing_ok=True)
    if active:
        ok, said = systemctl("daemon-reload", run=run)
        if not ok:
            return False, f"systemctl daemon-reload: {said}"
    return True, f"removed {unit}.socket and {unit}.service from {folder}"


def held(paths, run=subprocess.run):
    """Whether systemd holds the door's port now (its socket listening)."""
    if not available(run):
        return False
    ok, said = systemctl("is-active", f"{paths.http_door_unit}.socket", run=run)
    return ok and said == "active"


CLEAN_ADDRESS_UNIT = "zero-web"


def clean_address_texts(paths, command):
    """System units: root holds port 80; the door runs as its home owner.

    These are generated for review, never installed by ZERO. An administrator
    installs them and enables only the socket. The original web port stays available.
    """
    user = pwd.getpwuid(os.getuid())
    unit = CLEAN_ADDRESS_UNIT
    command = unit_escaped(shlex.join(command))
    environment = _environment_lines(paths)
    environment += f"Environment=XDG_RUNTIME_DIR=/run/user/{user.pw_uid}\n"
    environment += f"Environment=HOME={unit_escaped(user.pw_dir)}\n"
    service = SERVICE_TEXT.format(
        description=DESCRIPTION, home=unit_escaped(str(paths.home)),
        unit=unit, command=command, environment=environment)
    service = service.replace("[Service]\n", f"[Service]\nUser={user.pw_uid}\n")
    return {
        f"{unit}.socket": SOCKET_TEXT.format(
            description=DESCRIPTION, home=unit_escaped(str(paths.home)), port=80),
        f"{unit}.service": service,
    }


def clean_address_installed(paths, command, folder=Path("/etc/systemd/system"),
                            run=subprocess.run):
    """Only our administrator-installed units select the clean address."""
    for name, expected in clean_address_texts(paths, command).items():
        path = folder / name
        try:
            metadata = path.stat()
            if metadata.st_uid != 0 or metadata.st_mode & 0o022:
                return False
            if path.read_text() != expected:
                return False
        except OSError:
            return False
    try:
        result = run(["systemctl", "is-active", f"{CLEAN_ADDRESS_UNIT}.socket"],
                     capture_output=True, text=True, timeout=5)
        return result.returncode == 0 and result.stdout.strip() == "active"
    except (OSError, subprocess.SubprocessError):
        return False


def export_clean_address(paths, command, write_whole, folder):
    """Write reviewable units; print explicit install and rollback commands."""
    folder = Path(folder).resolve()
    folder.mkdir(parents=True, exist_ok=True)
    for name, text in clean_address_texts(paths, command).items():
        destination = folder / name
        if destination.exists() and destination.read_text() != text:
            raise ValueError(f"refusing to replace {destination}")
        write_whole(destination, text)
    sources = " ".join(shlex.quote(str(folder / name))
                       for name in clean_address_texts(paths, command))
    return [
        "Review the two units first. The door runs as you, never as root.",
        f"sudo install -m 644 {sources} /etc/systemd/system/",
        "sudo systemctl daemon-reload",
        f"sudo systemctl enable --now {CLEAN_ADDRESS_UNIT}.socket",
        "Rollback (the original web port stays available):",
        f"sudo systemctl disable --now {CLEAN_ADDRESS_UNIT}.socket",
        f"sudo systemctl stop {CLEAN_ADDRESS_UNIT}.service",
        f"sudo rm /etc/systemd/system/{CLEAN_ADDRESS_UNIT}.socket "
        f"/etc/systemd/system/{CLEAN_ADDRESS_UNIT}.service",
        "sudo systemctl daemon-reload",
    ]
