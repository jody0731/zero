"""Install one persistent command and remove just our own shell entries."""

import os
from pathlib import Path
import shlex
import shutil


command = "zero"
interpreter = Path("python/bin/python3")


def default_bin():
    return Path.home() / ".local/bin"


def profiles():
    home = Path.home()
    shell = Path(os.environ.get("SHELL", "")).name
    if shell == "zsh":
        return [home / ".zprofile", home / ".zshrc"]
    if shell == "fish":
        return [home / ".config/fish/conf.d/zero.fish"]
    login = next((home / name for name in (".bash_profile", ".bash_login")
                  if (home / name).is_file()), home / ".profile")
    return [login, home / ".bashrc"]


def path_block(directory, path):
    word = shlex.quote(str(directory))
    if path.suffix == ".fish":
        return f"\n# ZERO command\nfish_add_path -P {word}\n"
    return (f'\n# ZERO command\ncase ":$PATH:" in\n'
            f'  *:{word}:*) ;;\n  *) export PATH={word}:"$PATH" ;;\nesac\n')


def add_to_path(directory, write_whole):
    if str(directory) in os.get_exec_path():
        return []
    changes = []
    try:
        for path in profiles():
            block = path_block(directory, path)
            if path.is_symlink():
                raise OSError(f"Choose --bin for a custom PATH managed by {path}.")
            contents = path.read_bytes() if path.exists() else b""
            if block.encode() in contents:
                continue
            write_whole(path, contents + block.encode(), 0o600)
            changes.append(str(path))
    except OSError:
        remove_from_path(directory, changes, write_whole)
        raise
    return changes


def remove_from_path(directory, changes, write_whole):
    for file in changes:
        path = Path(file)
        if not path.is_file() or path.is_symlink() or not path.is_relative_to(Path.home()):
            continue
        block = path_block(directory, path).encode()
        original = path.read_bytes()
        if block in original:
            write_whole(path, original.replace(block, b"", 1))


def retire(paths, *, lock, pointer, moves=None):
    for path in paths:
        if moves and path != moves[path]:
            path = path.rename(moves[path])
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink(missing_ok=True)


def prepare_engine(folder):
    """POSIX children already inherit the user's read access to their interpreter."""
