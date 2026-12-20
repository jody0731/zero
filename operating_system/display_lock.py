"""Coordinate private sign-in and live input across homes on one display."""

import hashlib
import os
import re
import socket
import stat
import time
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path

from operating_system import SYSTEM, files, locks

PAUSED = "Capture and computer control are paused for private human sign-in."
DISPLAY_RESERVED = "Another session already has a private sign-in window open."
SIGN_IN_ATTEMPTS = 3
SIGN_IN_RETRY_SECONDS = 0.005
FALLBACK_LOCK_ROOT = Path(os.environ["LOCALAPPDATA"]) if SYSTEM == "windows" else Path("/tmp")


def is_wayland_env(env):
    return bool(env.get("WAYLAND_DISPLAY") or env.get("XDG_SESSION_TYPE") == "wayland")


def physical_display_key(env):
    display = re.fullmatch(r"([^:]*):([0-9]+)(?:\.[0-9]+)?", env.get("DISPLAY") or "")
    if is_wayland_env(env) or display is None:
        return "local-display"
    host, number = display.groups()
    host = host.lower()
    if host in ("", "unix", "unix/", "localhost", "127.0.0.1", socket.gethostname().lower()):
        return "local-display"
    return hashlib.sha256(f"remote-x11:{host}:{number}".encode()).hexdigest()


def display_lock_directory(uid):
    return FALLBACK_LOCK_ROOT / f"zero-display-{uid}"


class DisplayReserved(ValueError):
    def __init__(self):
        super().__init__(DISPLAY_RESERVED)


@dataclass(frozen=True, slots=True)
class SignInLease:
    signin_fd: int
    live_fd: int


class DisplayLock:
    def __init__(self, env=None, *, lock_dir=None):
        env = os.environ if env is None else env
        self.uid = files.user_sid() if SYSTEM == "windows" else os.getuid()
        self.directory = Path(lock_dir) if lock_dir is not None else display_lock_directory(self.uid)
        key = physical_display_key(env)
        self.signin_name = f"{key}.signin.lock"
        self.live_name = f"{key}.live.lock"
        self.cleanup_name = f"{key}.cleanup.lock"

    @contextmanager
    def open_directory(self, *, create=False):
        if create:
            # Never follow a pre-existing symlink or alter a foreign entry in sticky /tmp.
            try:
                files.mkdir(self.directory, 0o700)
            except FileExistsError:
                pass
        info = self.directory.lstat()
        if not stat.S_ISDIR(info.st_mode):
            raise OSError("The display lock directory must be a private 0700 directory owned by this user.")
        fd = files.open(self.directory, os.O_RDONLY | files.O_DIRECTORY | files.O_NOFOLLOW | files.O_CLOEXEC)
        try:
            opened = files.fstat(fd)
            if (not stat.S_ISDIR(opened.st_mode) or not files.private(fd, opened, 0o700)
                    or (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino)):
                raise OSError("The display lock directory must be a private 0700 directory owned by this user.")
            yield fd
        finally:
            files.close(fd)

    def open_lock(self, directory_fd, name, *, create=False):
        fd = files.open(name, os.O_RDWR | files.O_NOFOLLOW | files.O_CLOEXEC | (os.O_CREAT if create else 0),
                     0o600, dir_fd=directory_fd)
        try:
            info = files.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or not files.private(fd, info):
                raise OSError("The display lock must be a regular file owned by this user.")
        except BaseException:
            files.close(fd)
            raise
        return fd

    def acquire_sign_in(self):
        with self.open_directory(create=True) as directory_fd, ExitStack() as cleanup:
            signin_fd = self.open_lock(directory_fd, self.signin_name, create=True)
            cleanup.callback(os.close, signin_fd)
            for attempt in range(SIGN_IN_ATTEMPTS):
                try:
                    locks.lock(signin_fd, blocking=False)
                    break
                except BlockingIOError:
                    if attempt + 1 == SIGN_IN_ATTEMPTS:
                        raise DisplayReserved() from None
                    time.sleep(SIGN_IN_RETRY_SECONDS)
            if self.is_cleanup_blocked(directory_fd):
                raise DisplayReserved()
            # Publish before draining live operations so no new live operations join them.
            cleanup.callback(os.ftruncate, signin_fd, 0)
            os.ftruncate(signin_fd, 0)
            os.write(signin_fd, f"{os.getpid()}\n".encode())
            live_fd = self.open_lock(directory_fd, self.live_name, create=True)
            cleanup.callback(os.close, live_fd)
            locks.lock(live_fd)
            cleanup.pop_all()
            return SignInLease(signin_fd, live_fd)

    def release_sign_in(self, lease):
        try:
            os.ftruncate(lease.signin_fd, 0)
        finally:
            try:
                os.close(lease.live_fd)
            finally:
                os.close(lease.signin_fd)

    def acquire_cleanup_block(self):
        with self.open_directory(create=True) as directory_fd:
            # Never unlink the lockfile so every process flocks the same inode.
            cleanup_fd = self.open_lock(directory_fd, self.cleanup_name, create=True)
        try:
            locks.lock(cleanup_fd, shared=True)
        except BaseException:
            os.close(cleanup_fd)
            raise
        return cleanup_fd

    def release_cleanup_block(self, cleanup_fd):
        os.close(cleanup_fd)

    def is_cleanup_blocked(self, directory_fd):
        try:
            cleanup_fd = self.open_lock(directory_fd, self.cleanup_name)
        except FileNotFoundError:
            return False
        try:
            locks.lock(cleanup_fd, blocking=False)
        except BlockingIOError:
            return True
        finally:
            os.close(cleanup_fd)
        return False

    @contextmanager
    def live_operation(self):
        with self.open_directory(create=True) as directory_fd:
            live_fd = self.open_lock(directory_fd, self.live_name, create=True)
        try:
            try:
                locks.lock(live_fd, shared=True, blocking=False)
            except BlockingIOError:
                raise ValueError(PAUSED) from None
            if self.is_reserved():
                raise ValueError(PAUSED)
            yield
        finally:
            os.close(live_fd)

    def is_reserved(self):
        try:
            with self.open_directory() as directory_fd:
                if self.is_cleanup_blocked(directory_fd):
                    return True
                info = files.lstat(self.signin_name, dir_fd=directory_fd)
                if info.st_size == 0:
                    return False
                signin_fd = self.open_lock(directory_fd, self.signin_name)
        except FileNotFoundError:
            return False
        try:
            locks.lock(signin_fd, shared=True, blocking=False)
        except BlockingIOError:
            return True
        finally:
            os.close(signin_fd)
        return False
