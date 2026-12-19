"""Pinned directory operations shared by Linux and Darwin."""

import os
from os import (
    close, dup, fchmod, fstat, link, listdir, lstat, mkdir, open, stat, unlink,
    O_CLOEXEC, O_DIRECTORY, O_NOFOLLOW, O_NONBLOCK,
)
from pathlib import Path
import pwd
import shutil
import stat as modes


def account_home():
    return Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()


def private(fd, info, mode=None):
    if info.st_uid != os.getuid():
        return False
    if mode is None:
        return not info.st_mode & 0o022
    return modes.S_IMODE(info.st_mode) == mode


def replace(source, destination, **options):
    os.replace(source, destination, **options)


def is_directory_handle(value):
    return isinstance(value, int)


def remove_link(path):
    Path(path).unlink(missing_ok=True)


def remove_directory(name, *, dir_fd):
    shutil.rmtree(name, dir_fd=dir_fd)
