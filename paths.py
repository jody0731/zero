"""Where ZERO keeps its files: one home, ~/.zero ($ZERO_HOME moves it), so
the harness stays portable and deleting the home leaves a clean ZERO.

At the home's top are the user's files: config.toml (the settings,
settings.py), custody/ (credentials), models.toml (the model servers they
added, model/), SOUL.md (who ZERO is), ZERO.md (the user, their machines,
their instructions and what ZERO remembers; both written from the templates
on first use), permissions.toml (the permissions they saved from an ask),
mcp_servers.toml (the MCP servers whose tools ZERO uses) and skills/ (ZERO's
own skills); all optional. state/ is the server's and lasts: the database, session logs,
trajectories, locks, jobs' output, the trash. logs/ holds bounded service and crash logs. run/
holds the running server's socket and locks. Confined commands see only explicitly
shared parts of this home. Each home's server runs as a systemd unit of its own: zero-server
for ~/.zero, zero-server-<hash> for any other, so two homes' servers run side by
side; so does its HTTP door (zero-http-door, on 127.0.0.1:4747 for ~/.zero).

Also the version this copy of ZERO is: its CHANGELOG.md, in ZERO's own
folder beside this file, has a section for each release, the newest at its
top. A copy installed from a release archive (7.5.3) sits in that release's
folder: its code in zero/, its own Python in python/, bin/zero running the
one on the other, release.json saying what it is (`release_folder`).

And the one way a file in the home is written (design rule 10): whole or not
at all (`write_whole`), and a change read, made and written back by one writer
at a time across ZERO's processes (`changing`). Each file ZERO reads back
states its format (`FILE_FORMAT_KEY`; the database's user_version, a log's
first record), and its reader takes what it knows of a newer one and says so
(`newer_note`).

Shared by the server and its clients, so neither imports the other. Read when
called, so a test's ZERO_HOME counts; nothing here names a user or a
machine.
"""

import copy
import errno
import hashlib
import json
import os
import re
import secrets
import shlex
import shutil
import socket
import sqlite3
import stat
import sys
import tempfile
import time
import tomllib
from contextlib import ExitStack, contextmanager
from datetime import datetime
from pathlib import Path
from typing import NamedTuple

from operating_system import door, files, locks, python_command

NAME = "zero"
# The variable that moves the home
HOME_ENV = "ZERO_HOME"
CUSTODY_DIR_ENV = "ZERO_CUSTODY_DIR"
APP_NAME_ENV = "ZERO_APP_NAME"
DEVICE_NAME_ENV = "ZERO_DEVICE_NAME"
# The longest path a Unix socket can bind to (sun_path, less its end)
SOCKET_MAX = door.socket_limit
SOCKET = "zero.sock"
# The token file at the home's top: an app's proof of the user
APP_TOKEN = "app-token"
# How much of the zero on the PATH is read to see whether it runs this copy:
# a launcher is two lines
LAUNCHER_READ_BYTES = 4096
UNIT = f"{NAME}-server"
# ZERO's HTTP door (apps/http_door/): its systemd units' name for the usual
# home, and its port on 127.0.0.1 there; another home's port is offset by its
# hash (as its units are named), so a second home's door never answers for
# the first; config.toml's [http_door] port sets either
HTTP_DOOR_UNIT = f"{NAME}-http-door"
HTTP_DOOR_PORT = 4747
HTTP_DOOR_TABLE = "http_door"
# The ports another home's door is offset into, below 5000 (where other
# local servers sit) and the kernel's ephemeral range
HTTP_DOOR_PORTS_OTHER = 250

# A release's folder, unpacked from its archive: what it is (version,
# machine, where releases come from), ZERO's code, its own Python, and the
# command that runs the one on the other
RELEASE_FILE = "release.json"
CODE_FOLDER = "zero"
PYTHON_FOLDER = "python"
# Relative generation pointer, committed together with track ownership.
CURRENT = "current.json"

# A CHANGELOG section's heading: the version it is for
CHANGELOG_SECTION = re.compile(r"(?m)^## (\S+)")
# The line of a TOML file of ZERO's (and the key of a JSON one) that states
# the file's format
FILE_FORMAT_KEY = "file_format"


def directory_identity_no_symlinks(path):
    """Return `(st_dev, st_ino)` for absolute directory `path`, rejecting any symlink component."""
    target = Path(path)
    if not target.is_absolute():
        raise ValueError(f"Expected an absolute directory path: {path!r}")
    from operating_system import directory_identity
    return directory_identity(target)


def _parse_identity_pair(raw, label):
    if (
        not isinstance(raw, (list, tuple))
        or len(raw) != 2
        or any(isinstance(part, bool) or not isinstance(part, int) for part in raw)
    ):
        raise ValueError(f"managed_worktree has invalid {label}.")
    return (raw[0], raw[1])


def _decode_git_pointer_line(raw_bytes):
    """Decode a raw Git path line, stripping only the trailing LF byte."""
    return Path(os.fsdecode(raw_bytes.removesuffix(b"\n")))


def verify_worktree_root_no_symlinks(worktrees_root=None):
    """Verify `ZERO_HOME/worktrees` exists as a real directory with zero symlink components."""
    wt_root = Path(os.path.normpath(str(worktrees_root or worktrees_folder())))
    if not wt_root.is_absolute():
        raise ValueError(f"ZERO worktrees folder must be absolute: {wt_root}.")
    try:
        root_stat = files.lstat(wt_root)
    except OSError:
        raise ValueError(f"ZERO worktrees folder does not exist: {wt_root}.") from None
    if stat.S_ISLNK(root_stat.st_mode) or not stat.S_ISDIR(root_stat.st_mode):
        raise ValueError(
            f"ZERO worktrees folder must be a real directory, not a symlink: {wt_root}."
        )
    try:
        directory_identity_no_symlinks(wt_root)
    except (OSError, ValueError):
        raise ValueError(
            f"ZERO worktrees folder must not traverse symlinks: {wt_root}."
        ) from None
    return wt_root


def verify_worktree_git_linkage(wt_path, admin_dir):
    """Verify `<wt>/.git` points to `admin_dir` and `<admin_dir>/gitdir` points back."""
    dot_git_raw, truncated = read_bounded_inside(wt_path, ".git", 4096)
    if truncated or not dot_git_raw.startswith(b"gitdir: "):
        raise ValueError("Managed worktree .git pointer is invalid.")
    pointed_admin = _decode_git_pointer_line(dot_git_raw.removeprefix(b"gitdir: "))
    if not pointed_admin.is_absolute():
        pointed_admin = wt_path / pointed_admin
    pointed_admin = Path(os.path.normpath(str(pointed_admin)))
    if pointed_admin != admin_dir:
        raise ValueError("Managed worktree .git pointer does not match its admin directory.")
    back_raw, back_truncated = read_bounded_inside(admin_dir, "gitdir", 4096)
    if back_truncated:
        raise ValueError("Managed worktree admin gitdir pointer is invalid.")
    pointed_back = _decode_git_pointer_line(back_raw)
    if not pointed_back.is_absolute():
        pointed_back = admin_dir / pointed_back
    pointed_back = Path(os.path.normpath(str(pointed_back)))
    if pointed_back != wt_path / ".git":
        raise ValueError("Managed worktree admin gitdir does not point back to this worktree.")


def verify_managed_worktree(
    managed_worktree,
    *,
    worktrees_root=None,
    require_worktree_exists=True,
    require_common_exists=True,
):
    """Single shared verifier for managed worktree root, identities, and `.git` linkage."""
    if not isinstance(managed_worktree, dict):
        raise ValueError("managed_worktree must be a mapping.")
    parsed = {}
    for key in ("path", "admin_dir", "common_dir"):
        raw = managed_worktree.get(key)
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError(f"managed_worktree is missing {key!r}.")
        candidate = Path(raw)
        if not candidate.is_absolute() or ".." in candidate.parts:
            raise ValueError(
                f"managed_worktree {key!r} must be a clean absolute path: {raw!r}."
            )
        parsed[key] = Path(os.path.normpath(str(candidate)))
    expected_wt_id = _parse_identity_pair(managed_worktree.get("path_identity"), "path_identity")
    expected_admin_id = _parse_identity_pair(
        managed_worktree.get("admin_identity"), "admin_identity",
    )
    expected_common_id = _parse_identity_pair(
        managed_worktree.get("common_identity"), "common_identity",
    )
    wt_path = parsed["path"]
    admin_dir = parsed["admin_dir"]
    common_dir = parsed["common_dir"]

    wt_root = verify_worktree_root_no_symlinks(worktrees_root)
    if wt_path == wt_root or not wt_path.is_relative_to(wt_root):
        raise ValueError(
            f"Managed worktree path must sit inside ZERO's worktrees folder: {wt_path}."
        )
    admin_root = common_dir / "worktrees"
    if admin_dir == admin_root or not admin_dir.is_relative_to(admin_root):
        raise ValueError(
            f"Managed worktree admin directory must sit inside {admin_root}: {admin_dir}."
        )

    wt_exists = os.path.lexists(wt_path)
    common_exists = os.path.lexists(common_dir)
    admin_exists = os.path.lexists(admin_dir)

    if require_worktree_exists or wt_exists:
        try:
            wt_identity = directory_identity_no_symlinks(wt_path)
        except (OSError, ValueError):
            raise ValueError(
                "Managed worktree directory must be an existing real directory without symlinks."
            ) from None
        if wt_identity != expected_wt_id:
            raise ValueError(
                "Managed worktree directory identity does not match creation record."
            )
    else:
        wt_identity = expected_wt_id

    if require_common_exists or common_exists:
        try:
            common_identity = directory_identity_no_symlinks(common_dir)
        except (OSError, ValueError):
            raise ValueError(
                "Managed worktree common Git directory must be a real directory without symlinks."
            ) from None
        if common_identity != expected_common_id:
            raise ValueError(
                "Managed worktree common Git directory identity does not match creation record."
            )
    else:
        common_identity = expected_common_id

    if require_worktree_exists or (wt_exists and admin_exists):
        try:
            admin_identity = directory_identity_no_symlinks(admin_dir)
        except (OSError, ValueError):
            raise ValueError(
                "Managed worktree admin directory must be an existing real directory without symlinks."
            ) from None
        if admin_identity != expected_admin_id:
            raise ValueError(
                "Managed worktree admin directory identity does not match creation record."
            )
        verify_worktree_git_linkage(wt_path, admin_dir)
    elif admin_exists:
        # Even when checkout is already absent, verify surviving admin_dir identity,
        # symlink-free ancestry, and gitdir back-pointer before destructive cleanup.
        try:
            admin_identity = directory_identity_no_symlinks(admin_dir)
        except (OSError, ValueError):
            raise ValueError(
                "Managed worktree admin directory must be an existing real directory without symlinks."
            ) from None
        if admin_identity != expected_admin_id:
            raise ValueError(
                "Managed worktree admin directory identity does not match creation record."
            )
        try:
            admin_gitdir_raw, admin_truncated = read_bounded_inside(admin_dir, "gitdir", 4096)
        except (OSError, ValueError) as exc:
            raise ValueError(f"Could not verify managed worktree admin gitdir: {exc}") from None
        if admin_truncated or not admin_gitdir_raw:
            raise ValueError(f"Invalid managed worktree admin gitdir: {admin_dir / 'gitdir'}.")
        back_pointer = _decode_git_pointer_line(admin_gitdir_raw)
        if not back_pointer.is_absolute():
            back_pointer = admin_dir / back_pointer
        back_pointer = Path(os.path.normpath(str(back_pointer)))
        if back_pointer != wt_path / ".git":
            raise ValueError(
                f"Managed worktree admin gitdir does not point back to {wt_path / '.git'}: {back_pointer}."
            )
    else:
        admin_identity = expected_admin_id

    return (wt_path, wt_identity, admin_dir, admin_identity, common_dir, common_identity)


def verify_partial_worktree_ownership(target_dir, common_dir, *, worktrees_root=None):
    """Verify an unfinalized creating worktree sits inside `O_NOFOLLOW` worktrees and links to `common_dir`."""
    wt_root = verify_worktree_root_no_symlinks(worktrees_root)
    target = Path(os.path.normpath(str(Path(target_dir))))
    common = Path(os.path.normpath(str(Path(common_dir))))
    if target == wt_root or not target.is_relative_to(wt_root):
        raise ValueError(f"Partial worktree path escapes ZERO worktrees folder: {target}.")
    if not os.path.lexists(target):
        return
    directory_identity_no_symlinks(target)
    dot_git = target / ".git"
    if not os.path.lexists(dot_git):
        # Without a .git pointer, only allow rollback of an empty partially created dir.
        if files.listdir(target):
            raise ValueError(
                f"Refusing to remove unverified non-empty directory without .git pointer: {target}."
            )
        return
    dot_git_raw, truncated = read_bounded_inside(target, ".git", 4096)
    if truncated or not dot_git_raw.startswith(b"gitdir: "):
        raise ValueError(f"Partial worktree .git pointer is invalid: {target}.")
    pointed_admin = _decode_git_pointer_line(dot_git_raw.removeprefix(b"gitdir: "))
    if not pointed_admin.is_absolute():
        pointed_admin = target / pointed_admin
    pointed_admin = Path(os.path.normpath(str(pointed_admin)))
    admin_root = common / "worktrees"
    if pointed_admin == admin_root or not pointed_admin.is_relative_to(admin_root):
        raise ValueError(
            f"Partial worktree .git pointer targets outside {admin_root}: {pointed_admin}."
        )
    if os.path.lexists(pointed_admin):
        directory_identity_no_symlinks(pointed_admin)
        admin_gitdir_raw, admin_truncated = read_bounded_inside(pointed_admin, "gitdir", 4096)
        if admin_truncated or not admin_gitdir_raw:
            raise ValueError(
                f"Partial worktree admin gitdir is invalid: {pointed_admin / 'gitdir'}."
            )
        back_pointer = _decode_git_pointer_line(admin_gitdir_raw)
        if not back_pointer.is_absolute():
            back_pointer = pointed_admin / back_pointer
        back_pointer = Path(os.path.normpath(str(back_pointer)))
        if back_pointer != target / ".git":
            raise ValueError(
                f"Partial worktree admin gitdir does not point back to {target / '.git'}: {back_pointer}."
            )


# What a new file's mode loses, when its writer gives none
UMASK = files.process_umask()


def _write_data(stream, data):
    if isinstance(data, str):
        stream.write(data.encode("utf-8"))
    elif isinstance(data, (bytes, bytearray)):
        stream.write(data)
    else:
        for piece in data:
            stream.write(piece)


def write_whole(path, data, mode=None, *, force_mode=False):
    """Write a file whole or not at all: a draft beside it, synced, moved over
    it in one step, its folder synced; a reader sees the old file or the new,
    and a crash leaves the old. `data`: text, bytes, or pieces of bytes. The
    file keeps its mode unless `force_mode` is true with an explicit `mode`; a
    new one takes `mode`, else the umask's. A link is written through: the
    file it points to is replaced, the link kept."""
    path = Path(os.path.realpath(path))
    make_folders(path.parent)
    if force_mode and mode is not None:
        kept = mode
    else:
        try:
            kept = files.stat(path).st_mode & 0o7777
        except FileNotFoundError:
            kept = mode if mode is not None else 0o666 & ~UMASK
    handle, draft = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".draft",
                                     dir=path.parent)
    try:
        with os.fdopen(handle, "wb") as stream:
            _write_data(stream, data)
            stream.flush()
            files.sync(stream.fileno())
        os.chmod(draft, kept)
        files.replace(draft, path)
    except BaseException:
        try:
            files.unlink(draft)
        except FileNotFoundError:
            pass
        raise
    sync_folder(path.parent)


def _open_inside(path, flags, *, dir_fd=None):
    try:
        return files.open(path, flags | files.O_NOFOLLOW | files.O_CLOEXEC, dir_fd=dir_fd)
    except OSError as error:
        if error.errno in (errno.ELOOP, errno.ENOTDIR, errno.ENXIO):
            raise ValueError(f"unsafe path component {path!r}: expected a file or directory without symlinks") from error
        raise


@contextmanager
def _parent_inside(root, relative, *, create=False):
    parts = os.fsdecode(relative).replace(os.sep, "/").split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"expected a relative path inside the directory: {relative!r}")
    flags = os.O_RDONLY | files.O_DIRECTORY
    parent_fd = files.dup(root) if files.is_directory_handle(root) else _open_inside(root, flags)
    try:
        for part in parts[:-1]:
            try:
                child_fd = _open_inside(part, flags, dir_fd=parent_fd)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    files.mkdir(part, dir_fd=parent_fd)
                except FileExistsError:
                    pass
                files.sync(parent_fd)
                child_fd = _open_inside(part, flags, dir_fd=parent_fd)
            files.close(parent_fd)
            parent_fd = child_fd
        yield parent_fd, parts[-1]
    finally:
        files.close(parent_fd)


@contextmanager
def open_directory_inside(root, relative):
    """Open a directory inside a path or directory descriptor, without symlinks."""
    with _parent_inside(root, relative) as (parent_fd, name):
        fd = _open_inside(name, os.O_RDONLY | files.O_DIRECTORY, dir_fd=parent_fd)
    try:
        yield fd
    finally:
        files.close(fd)


def read_bounded_inside(root, relative, max_bytes):
    """Read at most max_bytes inside a path or directory descriptor, with a truncation flag."""
    if max_bytes < 0:
        raise ValueError("max_bytes must be nonnegative")
    with _parent_inside(root, relative) as (parent_fd, name):
        # A FIFO must not block the open before fstat can reject it.
        fd = _open_inside(name, os.O_RDONLY | files.O_NONBLOCK, dir_fd=parent_fd)
        try:
            if not stat.S_ISREG(files.fstat(fd).st_mode):
                raise ValueError(f"expected a regular file: {relative!r}")
            data = bytearray()
            while len(data) <= max_bytes:
                part = os.read(fd, min(64 * 1024, max_bytes + 1 - len(data)))
                if not part:
                    break
                data.extend(part)
        finally:
            files.close(fd)
    return bytes(data[:max_bytes]), len(data) > max_bytes


def write_whole_inside(root, relative, data, mode=None, *, exclusive=False):
    """Atomically write a regular file inside root without following symlinks."""
    with _parent_inside(root, relative, create=True) as (parent_fd, name):
        try:
            old_mode = files.lstat(name, dir_fd=parent_fd).st_mode
        except FileNotFoundError:
            kept = mode if mode is not None else 0o666 & ~UMASK
        else:
            if exclusive:
                raise FileExistsError(relative)
            if not stat.S_ISREG(old_mode):
                raise ValueError(f"expected a regular file without symlinks: {relative!r}")
            kept = stat.S_IMODE(old_mode)
        draft = f".{secrets.token_hex(16)}.draft"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | files.O_NOFOLLOW | files.O_CLOEXEC
        fd = files.open(draft, flags, 0o600, dir_fd=parent_fd)
        try:
            with os.fdopen(fd, "wb") as stream:
                _write_data(stream, data)
                stream.flush()
                files.fchmod(fd, kept)
                files.sync(fd)
            if exclusive:
                # Linking the complete draft publishes it only if the name is still free.
                files.link(draft, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd, follow_symlinks=False)
                files.unlink(draft, dir_fd=parent_fd)
            else:
                files.replace(draft, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        except BaseException:
            try:
                files.unlink(draft, dir_fd=parent_fd)
            except FileNotFoundError:
                pass
            raise
        files.sync(parent_fd)


def remove_inside(root, relative):
    """Remove an entry inside root without following symlinks."""
    with _parent_inside(root, relative) as (parent_fd, name):
        mode = files.lstat(name, dir_fd=parent_fd).st_mode
        if stat.S_ISLNK(mode):
            raise ValueError(f"cannot remove a symlink: {relative!r}")
        if stat.S_ISDIR(mode):
            files.remove_directory(name, dir_fd=parent_fd)
        else:
            files.unlink(name, dir_fd=parent_fd)
        files.sync(parent_fd)


def sync_folder(folder, *, required=False):
    """Sync a folder, so a file moved into it lasts a power cut."""
    try:
        handle = files.open(folder, os.O_RDONLY | files.O_DIRECTORY)
    except OSError:
        if required:
            raise
        return
    try:
        files.sync(handle)
    except OSError:
        if required:
            raise
    finally:
        files.close(handle)


def make_folders(folder):
    """Create folders and sync the parent of each new directory entry."""
    missing = []
    current = folder
    while not current.exists():
        missing.append(current)
        current = current.parent
    folder.mkdir(parents=True, exist_ok=True)
    for created in reversed(missing):
        sync_folder(created.parent, required=True)


@contextmanager
def changing(path, *others):
    """Hold the files' folders while rewriting them. A link's file is held
    where it is, and a shared folder is locked only once."""
    folders = sorted({Path(os.path.realpath(file)).parent for file in (path, *others)})
    with ExitStack() as opened:
        for folder in folders:
            make_folders(folder)
            handle = files.open(folder, os.O_RDONLY | files.O_DIRECTORY)
            opened.callback(files.close, handle)
            locks.lock(handle)
        yield


def newer_note(where, found, known):
    """What a reader says of a file a newer ZERO wrote."""
    return (f"{where} was written by a newer ZERO (its format {found}; this one "
            f"knows {known}): what this ZERO knows of it is read, the rest left "
            "as it is")


def unknown_note(where, names):
    """What a reader says of lines it doesn't know."""
    listed = ", ".join(f"`{name}`" for name in sorted(names))
    return f"{where}: {listed} not known to this ZERO, left as it is"


def changelog_version(changelog=None):
    """The version a CHANGELOG's newest section is for, by default ZERO's own;
    None without one."""
    if changelog is None:
        changelog = Path(__file__).resolve().parent / "CHANGELOG.md"
    try:
        match = CHANGELOG_SECTION.search(changelog.read_text(encoding="utf-8"))
    except OSError:
        return None
    return match.group(1) if match else None


def release_folder(code=None):
    """The release folder this copy of ZERO runs from (its code's parent,
    with release.json), or None for a clone or a tree. `code`: ZERO's own
    folder, by default this one."""
    code = Path(code) if code else Path(__file__).resolve().parent
    folder = code.parent
    if code.name == CODE_FOLDER and (folder / RELEASE_FILE).is_file():
        return folder
    return None


def release_command(folder):
    """A release folder's own command: its code on its own Python."""
    from operating_system import installation
    return Path(folder) / "bin" / installation.command


def default_workspace():
    """The native volume root when no project or working folder was selected."""
    return os.path.abspath(os.sep)


def own_python():
    """How ZERO starts a Python process of its own (its server, its full
    screen): this Python, isolated from the machine's Python settings
    (PYTHONPATH, PYTHONHOME, the user's site-packages), which are the
    user's, not ZERO's."""
    return list(python_command())


def zero_command(which=shutil.which):
    """How a command runs this copy of ZERO, for a shell: `zero` where the
    zero on the PATH runs it (its launcher names this copy's main.py, or the
    install folder's current release, this one), else a release's own
    command, else this Python and this copy's main.py, quoted. A command
    inherits the server's ZERO_HOME, so either reaches this server."""
    code = Path(__file__).resolve().parent
    main = code / "apps" / "cli" / "main.py"
    release = release_folder(code)
    found = which(NAME)
    if found and release:
        current = release.parent.parent / CURRENT
        try:
            state = json.loads(current.read_text(encoding="utf-8"))
            if (state["owners"]["cli"] and Path(state["command"]).samefile(found)
                    and state["current"] == f"versions/{release.name}"):
                return NAME
        except (OSError, TypeError, KeyError, ValueError):
            pass
    elif found:
        try:
            with open(found, errors="replace") as launcher:
                if str(main) in launcher.read(LAUNCHER_READ_BYTES):
                    return NAME
        except OSError:
            pass
    if release is not None:
        return shlex.quote(str(release_command(release)))
    return " ".join(shlex.quote(part) for part in [*own_python(), str(main)])


_HOME_CACHE = (None, None)
_MODELS_FILE_CACHE = (None, None)


def usual_home():
    """The home when nothing moves it."""
    return Path.home() / f".{NAME}"


def home():
    """The home: ZERO_HOME's folder, made whole (a server started elsewhere,
    as its systemd unit, is led to the same one), else the usual."""
    global _HOME_CACHE
    base = os.environ.get(HOME_ENV)
    if not base:
        user_home = os.environ.get("HOME")
        if user_home and os.path.isabs(user_home):
            key = ("", user_home)
            cached = _HOME_CACHE
            if cached[0] == key:
                return cached[1]
            found = Path(user_home) / f".{NAME}"
            _HOME_CACHE = (key, found)
            return found
        return usual_home()
    if os.path.isabs(base) and "~" not in base:
        cached = _HOME_CACHE
        if cached[0] == base:
            return cached[1]
        found = Path(os.path.normpath(base))
        _HOME_CACHE = (base, found)
        return found
    return Path(os.path.normpath(Path(base).expanduser().absolute()))


def soul_file():
    """Who ZERO is."""
    return home() / "SOUL.md"


def zero_md_file():
    """The user's instructions and what ZERO remembers."""
    return home() / "ZERO.md"


def custody_dir(home=None):
    if home is None and (directory := os.environ.get(CUSTODY_DIR_ENV)):
        return Path(os.path.abspath(Path(directory).expanduser()))
    return _selected_home(home) / "custody"


def custody_locks_dir(custody=None):
    return (custody_dir() if custody is None else Path(custody)) / "locks"


def _display_name(value):
    return "".join(character for character in value if " " <= character <= "~").strip()[:64]


def app_name(home=None):
    return _display_name(os.environ.get(APP_NAME_ENV, "")) or (
        "ZERO-dev" if _selected_home(home).name == ".zero-dev" else "ZERO"
    )


def device_name():
    if name := _display_name(os.environ.get(DEVICE_NAME_ENV, "")):
        return name
    try:
        return _display_name(socket.gethostname().split(".", 1)[0]) or "local"
    except OSError:
        return "local"


def agent_name_hint(app=None, device=None):
    return f"{_display_name(app or '') or app_name()} ({_display_name(device or '') or device_name()})"


def auth_file(home=None):
    return custody_dir(home) / "auth.json"


def auth_sealed_file(home=None):
    return custody_dir(home) / "auth.sealed"


def auth_local_file(home=None):
    return custody_dir(home) / "auth.local.json"


def custody_lock_file(home=None):
    return custody_dir(home) / "custody.lock"


def _selected_home(folder):
    return home() if folder is None else Path(folder)


def models_file():
    """The model servers the user added, and their changes to the ones ZERO
    ships with (model/)."""
    global _MODELS_FILE_CACHE
    h = home()
    cached = _MODELS_FILE_CACHE
    if cached[0] is h:
        return cached[1]
    found = h / "models.toml"
    _MODELS_FILE_CACHE = (h, found)
    return found


def permissions_file():
    """The permissions the user saved from an ask."""
    return home() / "permissions.toml"


def projects_file(root=None):
    """The user's registered projects and project-scoped permission grants."""
    return _selected_home(root) / "projects.json"


def worktrees_folder(root=None):
    """Managed linked Git worktrees created by worktree-isolated sessions."""
    return _selected_home(root) / "worktrees"


def workschemes_folder(root=None):
    """User-installed Python workschemes (`ZERO_HOME/workschemes`)."""
    return _selected_home(root) / "workschemes"


def mcp_servers_file():
    """The MCP servers whose tools ZERO uses, as the user listed them
    (mcp_servers/)."""
    return home() / "mcp_servers.toml"


def mcp_schema_cache_file():
    """The cached MCP server tool schemas, written on probe and refresh."""
    return home() / "state" / "mcp_schema_cache.json"


def skills_folder():
    """ZERO's own skills, a folder each with its SKILL.md (skills/)."""
    return home() / "skills"


def shared_skills_folder():
    """The skills the agents on this machine share: the Agent Skills
    standard's folder in the user's home (skills/)."""
    return Path.home() / ".agents" / "skills"


def config_file():
    return home() / "config.toml"


def run_folder(top):
    return door.run_folder(top)


def home_tag(top):
    """A home's mark in its units' names: none for the usual home."""
    if Path(top).absolute() == usual_home().absolute():
        return None
    return hashlib.sha256(str(top).encode()).hexdigest()[:8]


def unit_name(top, unit=UNIT):
    """The systemd unit a home's server (or `unit`) runs as."""
    tag = home_tag(top)
    return unit if tag is None else f"{unit}-{tag}"


def http_door_port(top):
    """The port a home's HTTP door listens on, on 127.0.0.1: config.toml's
    [http_door] port, else the usual home's, offset by the home's mark for
    another home."""
    try:
        data = tomllib.loads((Path(top) / "config.toml").read_text(encoding="utf-8"))
        port = data.get(HTTP_DOOR_TABLE, {}).get("port")
    except (OSError, ValueError, AttributeError):
        port = None
    if type(port) is int and 0 < port < 65536:
        return port
    tag = home_tag(top)
    if tag is None:
        return HTTP_DOOR_PORT
    return HTTP_DOOR_PORT + 1 + int(tag, 16) % HTTP_DOOR_PORTS_OTHER


def session_results_folder(log_path):
    """The session's saved results beside its log."""
    log_path = Path(log_path)
    return log_path.parent / "results" / log_path.stem


def copy_tree(source, target, *, ignore=None):
    """Give a staged tree its own inodes, retaining links within the tree."""
    copies = {}

    def copy_file(original, destination):
        info = files.stat(original)
        key = info.st_dev, info.st_ino
        if key in copies:
            files.link(copies[key], destination)
            return destination
        copied = shutil.copy2(original, destination)
        if info.st_nlink > 1:
            copies[key] = copied
        return copied

    return shutil.copytree(source, target, ignore=ignore, copy_function=copy_file)


def promote_file(staged_path, final_path):
    """Move a staged file or directory into place and sync both affected folders."""
    staged = Path(staged_path)
    target = Path(final_path)
    files.replace(staged, target)
    sync_folder(target.parent, required=True)
    if staged.parent != target.parent:
        sync_folder(staged.parent, required=True)


HOME_FORMAT = 1
RETIRED_COMMAND_DURATIONS = ("bash_foreground_seconds", "bash_timeout")
RETIRED_COMMAND_OUTPUT = "bash_output_kept_chars"
UTILITY_FIELDS = ("search_service", "web_search_service", "stt_service", "tts_service", "image_service", "video_service")
RETIRED_UTILITY_DEFAULT = "current_server"
RETIRED_MODES = ("ask", "auto+", "auto", "default", "bypassPermissions")
RETIRED_CREDENTIAL_FILES = {
    "keys": (".toml",), "vault": (".enc", ".json", ".key"), "siwc": (".json",),
}
USER_FILES = {
    "config.toml", "models.toml", "SOUL.md", "ZERO.md", "mcp_servers.toml",
    "permissions.toml", "skills", "workschemes",
}


def home_formats():
    return {
        "home_format": HOME_FORMAT, "store_format": 17, "session_log_format": 13,
        "projects_format": 1, "custody_format": 3,
    }


def format_file(top):
    return top / "format.json"


def incompatible(path, reason):
    return ValueError(
        f"ZERO left {path} untouched ({reason}). Choose a fresh ZERO_HOME or run "
        "zero update --home <path> for a supported home."
    )


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate field")
    return fields


def read_document(path):
    try:
        if path.is_symlink():
            raise ValueError("unexpected link")
        data = json.loads(path.read_bytes(), object_pairs_hook=_unique_fields)
        if not isinstance(data, dict):
            raise ValueError("expected object")
        return data
    except (ValueError, OSError, RecursionError):
        raise incompatible(path, "invalid document") from None


def permission_settings(values):
    """Only these maps carry authority. Work arguments and user data are opaque."""
    if isinstance(values, dict):
        yield values
        for name in ("settings", "switches", "from", "to", "_from", "row", "switch",
                     "pins", "ceiling", "environment"):
            if name in values:
                yield from permission_settings(values[name])


def check_modes(path, values):
    for fields in permission_settings(values):
        if any(fields.get(key) == "web" for key in ("network", "max_network")):
            raise incompatible(path, "retired network setting")
        if any(fields.get(key) in RETIRED_MODES for key in ("mode", "runs_as", "max_mode")):
            raise incompatible(path, "retired permissions mode")


def retired_door_fields(values):
    door = values.get(HTTP_DOOR_TABLE)
    if isinstance(door, dict):
        return door.keys() & {"max_network", "max_mode", "scoped_tokens"}
    return set()


def inbox_authority(payload):
    if not isinstance(payload, dict):
        return
    ceiling = payload.get("ceiling")
    if isinstance(ceiling, dict):
        yield ceiling
    overrides = payload.get("continuation_overrides")
    if isinstance(overrides, dict):
        for name in ("fields", "policy_updates"):
            if isinstance(overrides.get(name), dict):
                yield overrides[name]


def check_config(top, *, validate=check_modes):
    for folder in {top, top / "state", top / "custody", live_custody(top)}:
        for stem, suffixes in RETIRED_CREDENTIAL_FILES.items():
            for suffix in suffixes:
                path = folder / (stem + suffix)
                if path.exists() or path.is_symlink():
                    raise incompatible(path, "retired credentials")
    config = top / "config.toml"
    if config.is_file():
        try:
            values = tomllib.loads(config.read_text(encoding="utf-8"))
            if validate is check_modes and any(
                key in values for key in (*RETIRED_COMMAND_DURATIONS, RETIRED_COMMAND_OUTPUT)
            ):
                raise incompatible(config, "retired command setting")
            if validate is check_modes and retired_door_fields(values):
                raise incompatible(config, "retired HTTP door settings")
            if validate is check_modes and any(
                values.get(key) == RETIRED_UTILITY_DEFAULT for key in UTILITY_FIELDS
            ):
                raise incompatible(config, "retired utility service selection")
            validate(config, {key: values.get(key) for key in ("mode", "runs_as", "network")})
        except (tomllib.TOMLDecodeError, UnicodeError):
            raise incompatible(config, "invalid configuration") from None


def database_stamp(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def database_snapshot(path, stack):
    # Opening even a read-only live WAL can create side files. Let SQLite
    # replay only a private copy of a single stable checkpoint generation.
    wal = path.with_name(path.name + "-wal")
    folder = None
    deadline = time.monotonic() + 2
    while True:
        try:
            journal = wal.open("rb", buffering=0)
        except FileNotFoundError:
            return path
        with journal:
            before = files.fstat(journal.fileno())
            if not before.st_size:
                return path
            if folder is None:
                folder = Path(stack.enter_context(tempfile.TemporaryDirectory()))
            copy = folder / path.name
            main = database_stamp(path.stat())
            # A restart can reuse both the inode and the length. The WAL
            # header includes the salts that change on each restart.
            header = journal.read(32)
            journal.seek(0)
            shutil.copyfile(path, copy)
            with (folder / wal.name).open("wb") as output:
                shutil.copyfileobj(journal, output)
                copied = output.tell()
            # Check the live names too. Checkpoint can unlink, truncate or
            # restart the WAL in place while the main file is being copied.
            try:
                # Compare open handles on both sides. On Windows a filesystem
                # query by name can report different metadata for a live WAL.
                with wal.open("rb", buffering=0) as current:
                    if (copied == before.st_size and main == database_stamp(path.stat())
                            and database_stamp(before) == database_stamp(files.fstat(current.fileno()))
                            and header == current.read(32)):
                        return copy
            except FileNotFoundError:
                pass
        if time.monotonic() >= deadline:
            raise incompatible(path, "database changed during inspection, retry")


@contextmanager
def readonly_database(path):
    with ExitStack() as stack:
        snapshot = database_snapshot(path, stack)
        options = "mode=ro&immutable=1" if snapshot == path else "mode=ro"
        db = sqlite3.connect(f"{snapshot.resolve().as_uri()}?{options}", uri=True)
        stack.callback(db.close)
        yield db


# JSON columns that can supply permissions when a session or a parked run resumes.
PERMISSION_COLUMNS = {
    "sessions": ("switch", "pins"),
    "asks": ("turn_pins",),
    "workscheme_runs": ("ceiling_json",),
}


def decode_settings(path, encoded):
    try:
        return json.loads(encoded)
    except (ValueError, TypeError, RecursionError):
        raise incompatible(path, "invalid session settings") from None


def worktree_snapshots(path, document):
    entries = document.get("entries", {})
    if not isinstance(entries, dict):
        raise incompatible(path, "invalid worktree journal")
    for entry in entries.values():
        if isinstance(entry, dict) and isinstance(row := entry.get("session_row"), dict):
            yield row


def worktree_permissions(path, row):
    for name in PERMISSION_COLUMNS["sessions"]:
        value = row.get(name)
        if value is not None:
            yield name, decode_settings(path, value) if isinstance(value, str) else value


def check_worktree_journal(path, *, validate=check_modes):
    if path.exists() or path.is_symlink():
        for row in worktree_snapshots(path, read_document(path)):
            validate(path, {key: row.get(key) for key in ("mode", "network")})
            for _, settings in worktree_permissions(path, row):
                validate(path, settings)


def check_database(path, expected, *, validate=check_modes):
    if path.is_symlink():
        raise incompatible(path, "database link")
    if not path.exists():
        if any(os.path.lexists(str(path) + suffix) for suffix in ("-wal", "-shm", "-journal")):
            raise incompatible(path, "missing database beside SQLite side files")
        return
    try:
        with readonly_database(path) as db:
            found, = db.execute("PRAGMA user_version").fetchone()
            if found != expected:
                raise incompatible(path, f"database format {found}, expected {expected}")
            for mode, in db.execute("SELECT DISTINCT mode FROM sessions"):
                validate(path, {"mode": mode})
            if db.execute("SELECT 1 FROM sessions WHERE network = 'web' LIMIT 1").fetchone():
                validate(path, {"network": "web"})
            tables = {name for name, in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            for table, fields in PERMISSION_COLUMNS.items():
                if table not in tables:
                    continue
                present = " OR ".join(f"{field} IS NOT NULL" for field in fields)
                for row in db.execute(f"SELECT {', '.join(fields)} FROM {table} WHERE {present}"):
                    for encoded in row:
                        if encoded is None:
                            continue
                        validate(path, decode_settings(path, encoded))
            if "inbox" in tables:
                for encoded, in db.execute(
                    "SELECT payload FROM inbox WHERE status IN ('queued','delivered')"
                ):
                    payload = decode_settings(path, encoded)
                    for authority in inbox_authority(payload):
                        validate(path, authority)
    except sqlite3.Error:
        raise incompatible(path, "unreadable database") from None


def live_custody(top):
    return custody_dir() if top == home() else custody_dir(top)


def has_saved_permissions(top):
    path = top / "permissions.toml"
    if not path.is_file():
        return False
    if path.is_symlink():
        raise incompatible(path, "linked permissions file")
    try:
        return bool(tomllib.loads(path.read_text(encoding="utf-8")).get("allow"))
    except (UnicodeError, tomllib.TOMLDecodeError):
        raise incompatible(path, "invalid permissions") from None


def virgin_home(top):
    if has_saved_permissions(top):
        return False
    if top.exists() and any(child.name not in USER_FILES for child in top.iterdir()):
        return False
    directory = live_custody(top)
    if not directory.exists():
        return not directory.is_symlink()
    if directory == top / "custody" or directory.is_symlink() or not directory.is_dir():
        return False
    # Shared custody can predate this home. It has its own format boundary.
    registry = directory / "auth.json"
    if not registry.exists():
        return not any(directory.iterdir())
    version = read_document(registry).get(FILE_FORMAT_KEY)
    return type(version) is int and version == home_formats()["custody_format"]


def session_files(top):
    folder = top / "state" / "sessions"
    yield from sorted(folder.glob("*.jsonl"))
    yield from sorted(folder.glob(".*.fork.tmp"))


def check_session_header(path, header, expected):
    if not isinstance(header, dict) or type(header.get("format")) is not int or header["format"] != expected:
        raise incompatible(path, f"expected session log format {expected}")
    entry = header.get("entry")
    if isinstance(entry, dict) and isinstance(fields := entry.get("fields"), dict):
        if "format" in fields and (type(fields["format"]) is not int or fields["format"] != expected):
            raise incompatible(path, "conflicting session log formats")
        check_modes(path, fields)


def has_session_envelope(record):
    # Only a complete root entry can establish the version. The session
    # reader can skip a damaged opening and verify a later repair header.
    seq, parent, entry = record.get("seq"), record.get("parent"), record["entry"]
    if (type(seq) is not int or seq < 1 or seq != 1 and "format" not in record
            or parent is not None and (type(parent) is not int or not 0 <= parent < seq)
            or not isinstance(entry, dict)
            or entry.get("origin") not in ("user", "system", "model", "tool")
            or not isinstance(entry.get("id"), str) or not entry["id"].strip()
            or not isinstance(entry.get("type"), str) or not re.fullmatch(r"[^/\s]+/[^/\s]+", entry["type"])):
        return False
    created_at = entry.get("created_at")
    try:
        datetime.fromisoformat(created_at)
    except (ValueError, TypeError):
        return False
    return len(created_at) > 10


def check_session_file(path, expected):
    """Check the recorded format and permission changes before opening a home."""
    opening = False
    flat_marker = None
    with path.open("rb") as stream:
        for line in stream:
            # After the header, only changes of authority affect admission.
            # Escaped entry names and non-UTF-8 JSON still take the full parser.
            if (opening and b"switch_note" not in line and b"harness_note" not in line
                    and b"workschemes" not in line and b"\\u" not in line and b"\0" not in line):
                continue
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if not isinstance(record, dict):
                continue
            entry = record.get("entry")
            if opening:
                if isinstance(entry, dict) and isinstance(fields := entry.get("fields"), dict):
                    if (entry.get("type") == "sessions/switch_note"
                            or entry.get("type") == "sessions/harness_note" and fields.get("kind") == "switch"):
                        check_modes(path, fields)
                    elif entry.get("type") == "workschemes/started":
                        check_modes(path, fields.get("ceiling"))
                continue
            version = record.get("format")
            if "entry" in record:
                if not has_session_envelope(record):
                    continue
                # The session reader isolates a newer session in a current home.
                if type(version) is int and version > expected:
                    return
            elif type(version) is int and 8 <= version <= expected:
                # From Format 8 on, a flat line cannot be a native header.
                # Keep its refusal if there is no replacement envelope.
                if version != expected:
                    flat_marker = record
                continue
            elif "format" not in record and record.get("type") != "session":
                continue
            check_session_header(path, record, expected)
            opening = True
    if not opening and flat_marker is not None:
        check_session_header(path, flat_marker, expected)


def check_home(top):
    """Read only. Return False for a home ready for first use."""
    marker = format_file(top)
    if any(top.glob(".update-staging-*/swap.json")):
        raise incompatible(top, "interrupted update")
    check_config(top)
    if not marker.exists() and not marker.is_symlink():
        if virgin_home(top):
            return False
        raise incompatible(top, "missing format.json")
    expected = home_formats()
    found = read_document(marker)
    if found != expected or any(type(value) is not int for value in found.values()):
        raise incompatible(marker, "unexpected home format")
    state = top / "state"
    if state.is_symlink() or (state / "sessions").is_symlink():
        raise incompatible(state, "linked state directory")
    check_database(state / "state.sqlite", expected["store_format"])
    check_worktree_journal(state / "worktrees-journal.json")
    for path in (state / "store.db", top / "store.db"):
        if path.exists():
            raise incompatible(path, "unexpected database location")
    for path, key in ((projects_file(top), "projects_format"),
                      (live_custody(top) / "auth.json", "custody_format")):
        if path.exists() or path.is_symlink():
            try:
                version = read_document(path).get(FILE_FORMAT_KEY)
            except ValueError:
                # The projects service preserves explicit bindings while its
                # registry is unavailable. Offline verification remains strict.
                if key == "projects_format" and not path.is_symlink():
                    continue
                raise
            if type(version) is not int or version != expected[key]:
                raise incompatible(path, "unexpected file format")
    for path in session_files(top):
        try:
            check_session_file(path, expected["session_log_format"])
        except (PermissionError, FileNotFoundError):
            # A current home isolates missing or inaccessible sessions individually.
            continue
    return True


def stamp_home(top):
    write_whole(format_file(top), json.dumps(home_formats()) + "\n", mode=0o600)


def prepare_home(top):
    if not check_home(top):
        make_folders(top)
        top.chmod(0o700)
        stamp_home(top)


class ControlPaths(NamedTuple):
    """One instance's state, local door and credential store."""

    home: Path
    run: Path
    custody: Path


class PreparedHome(NamedTuple):
    """A completed home check for opening this store under the same startup lock."""

    db: Path


class Paths:
    def __init__(self, top=None):
        self.home = Path(top) if top else home()
        self.state = self.home / "state"
        self.db = self.state / "state.sqlite"
        self.sessions = self.state / "sessions"
        self.trajectories = self.state / "trajectories"
        self.locks = self.state / "locks"
        # Deleted sessions (server/trash.py)
        self.trash = self.state / "trash"
        # A detached server's output, and the CLI's crashes
        self.logs = self.home / "logs"
        self.server_log = self.logs / "server.log"
        self.crash_log = self.logs / "crashes.log"
        self.run = run_folder(self.home)
        self._bound_control = None
        self.socket = self.run / SOCKET
        # The lock older servers held beside the socket.
        self.lock = self.run / "server.lock"
        # What proves the user where the socket can't tell who connects
        # (server/peers.py): made by the server on first use, kept across
        # restarts, readable by the user only
        self.app_token = self.home / APP_TOKEN
        self.projects = projects_file(self.home)
        self.worktrees = worktrees_folder(self.home)
        self.workschemes = workschemes_folder(self.home)
        self.worktrees_journal = self.state / "worktrees-journal.json"
        self.unit = unit_name(self.home)
        # ZERO's HTTP door's systemd units (.socket, .service): systemd holds
        # its port and starts it at the first knock
        self.http_door_unit = unit_name(self.home, HTTP_DOOR_UNIT)

    @property
    def control(self):
        return self._bound_control or ControlPaths(self.home, self.run, live_custody(self.home))

    @property
    def custody(self):
        return self.control.custody

    def for_server(self, *, custody=None):
        """Freeze the launcher's final overrides before the server changes directory."""
        if self._bound_control is not None and custody is None:
            return self
        bound = copy.copy(self)
        bound._bound_control = self.control if custody is None else self.control._replace(custody=custody)
        return bound

    @property
    def http_door_port(self):
        """The HTTP door's port, read from config.toml when asked."""
        return http_door_port(self.home)

    def environment(self):
        """The variables that lead a server or door to this home and custody store."""
        env = {HOME_ENV: str(self.home)}
        # Services started by a user manager inherit its environment.
        if mirror := os.environ.get("ZERO_RELEASES_URL"):
            env["ZERO_RELEASES_URL"] = mirror
        if self._bound_control is not None or self.home == home() and os.environ.get(CUSTODY_DIR_ENV):
            env[CUSTODY_DIR_ENV] = str(self.custody)
        if name := _display_name(os.environ.get(APP_NAME_ENV, "")):
            env[APP_NAME_ENV] = name
        if name := _display_name(os.environ.get(DEVICE_NAME_ENV, "")):
            env[DEVICE_NAME_ENV] = name
        return env

    def make(self):
        """Create the folders, readable by the user only."""
        prepare_home(self.home)
        for folder in (
            self.home, self.state, self.sessions, self.trajectories,
            self.locks, self.run,
        ):
            make_folders(folder)
            folder.chmod(0o700)
        return PreparedHome(self.db)
