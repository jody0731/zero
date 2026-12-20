"""Unix socket peers authenticated by kernel credentials."""

import os

from operating_system import unix_door
from operating_system.unix_door import connect, listen, remove


socket_limit = 107
owner = os.getuid


def runtime_base():
    return os.environ.get("XDG_RUNTIME_DIR")


def socket_path(home):
    return os.path.join(unix_door.run_path(home, socket_limit, runtime_base), "zero.sock")


def run_folder(home):
    return unix_door.run_folder(home, socket_limit, runtime_base)


def peer(connection):
    from operating_system.linux import process_identity
    return process_identity.unix_peer(connection)


def listener_pid(path):
    with connect(path, 0.2) as conn:
        pid, uid = peer(conn)
        if pid and uid == owner():
            return pid
    return None
