"""Linux user data and command paths."""

import os
from pathlib import Path

from operating_system.posix_installation import (
    add_to_path, command, default_bin, interpreter, prepare_engine, remove_from_path, retire,
)


def default_folder():
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share") / "zero"


def server(generation):
    return str(generation / interpreter), "-I", "-B", "-X", "utf8"
