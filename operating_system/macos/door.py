"""Kernel-authenticated local sockets on Darwin."""

import os
import struct

from operating_system import unix_door
from operating_system.unix_door import connect, listen, remove


socket_limit = 103
owner = os.getuid
SOL_LOCAL, LOCAL_PEERCRED, LOCAL_PEERPID = 0, 1, 2


def runtime_base():
    from operating_system import home_lock
    return home_lock.runtime_dir()


def socket_path(home):
    return os.path.join(unix_door.run_path(home, socket_limit, runtime_base), "zero.sock")


def run_folder(home):
    return unix_door.run_folder(home, socket_limit, runtime_base)


def peer(connection):
    from operating_system.macos import process_identity

    pid = connection.getsockopt(SOL_LOCAL, LOCAL_PEERPID)
    credentials = connection.getsockopt(SOL_LOCAL, LOCAL_PEERCRED, 128)
    version, uid = struct.unpack_from("=II", credentials)
    if version != 0 or process_identity.identity(pid).owner != uid:
        raise process_identity.PeerRefused(process_identity.UNVERIFIED_PROCESS)
    return pid, uid


def listener_pid(path):
    with connect(path, 0.2) as conn:
        pid, uid = peer(conn)
        if uid != owner():
            raise PermissionError("The listener belongs to another user.")
        return pid
