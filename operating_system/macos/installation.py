"""Keep the native identity at a stable path outside each engine generation."""

from pathlib import Path

from operating_system.posix_installation import (
    add_to_path, command, default_bin, interpreter, prepare_engine, remove_from_path, retire,
)


def default_folder():
    return Path.home() / "Library/Application Support/zero"


def server(generation):
    return str(generation.parents[1] / "launcher" / command), "--server-entry"
