"""Safe zero-execution FD-anchored discovery for user and project Python workschemes."""

import ast
import errno
import hashlib
import json
import os
import re
import stat
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path

from operating_system import files
from paths import write_whole_inside

ARMORY = Path(__file__).resolve().parents[2] / "armory"
WORKSCHEME_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
MAX_WORKSCHEME_BYTES = 2 * 1024 * 1024


class WorkschemeDiscoveryError(ValueError):
    """Raised when a workscheme name, workspace, or file fails safety checks."""


class WorkschemeNotFoundError(FileNotFoundError):
    """Raised when a requested workscheme name does not exist in any scope."""


@dataclass(frozen=True, slots=True)
class DiscoveredWorkscheme:
    """Metadata and exact source bytes for one validated workscheme file."""

    name: str
    scope: str
    path: str
    description: str
    sha256: str
    source_bytes: bytes
    args_schema: dict
    shadows: tuple[str, ...] = ()

    @classmethod
    def read(cls, name, scope, path, source):
        description, schema = metadata(source)
        return cls(name, scope, str(path), description, compute_sha256(source), source, schema)


def validate_workscheme_name(name):
    """Validate a safe workscheme identifier with no path separators or escapes."""
    if not isinstance(name, str) or not WORKSCHEME_NAME_RE.fullmatch(name):
        raise WorkschemeDiscoveryError(
            f"Invalid workscheme name {name!r}: expected 1 to 64 letters, digits, "
            "hyphens, or underscores starting with a letter or digit."
        )
    return name


def _fd_canonical_path(dir_fd, fallback_path):
    """Resolve the canonical display path of an already-opened directory FD without re-opening."""
    try:
        resolved = files.path_of(dir_fd)
        if resolved and Path(resolved).is_absolute():
            return Path(resolved)
    except OSError:
        pass
    return Path(os.path.realpath(fallback_path))


@contextmanager
def open_validated_workspace(workspace):
    """Validate optional `workspace` and yield `(open_dir_fd, canonical_path)` or `(None, None)`.

    Opens the workspace directory ONCE with `O_RDONLY | O_DIRECTORY | O_CLOEXEC` and closes
    the descriptor cleanly on exit, avoiding repeated path resolution before traversal.
    """
    if workspace is None:
        yield None, None
        return
    if not isinstance(workspace, str) or not workspace.strip():
        raise WorkschemeDiscoveryError("workspace must be an absolute directory path.")
    candidate = Path(workspace)
    if not candidate.is_absolute():
        raise WorkschemeDiscoveryError(
            f"workspace must be an absolute directory path, not {workspace!r}."
        )
    try:
        anchor_fd = files.open(
            str(candidate),
            os.O_RDONLY | files.O_DIRECTORY | files.O_CLOEXEC,
        )
    except FileNotFoundError:
        raise WorkschemeDiscoveryError(
            f"Workspace directory does not exist: {workspace}."
        ) from None
    except NotADirectoryError:
        raise WorkschemeDiscoveryError(
            f"Workspace path is not a directory: {workspace}."
        ) from None
    except OSError as exc:
        raise WorkschemeDiscoveryError(
            f"Cannot open workspace directory {workspace}: {exc}"
        ) from None
    try:
        yield anchor_fd, _fd_canonical_path(anchor_fd, candidate)
    finally:
        files.close(anchor_fd)


def validate_workspace_dir(workspace):
    """Validate an optional workspace directory and return its canonical Path, or None."""
    with open_validated_workspace(workspace) as (_, canonical):
        return canonical


def normalize_workspace_key(workspace):
    """Return a purely lexical normalized workspace key with zero disk I/O for pre-discovery lookup."""
    if workspace is None:
        return None
    if not isinstance(workspace, str) or not workspace.strip():
        raise WorkschemeDiscoveryError("workspace must be an absolute directory path.")
    candidate = Path(workspace)
    if not candidate.is_absolute():
        raise WorkschemeDiscoveryError(
            f"workspace must be an absolute directory path, not {workspace!r}."
        )
    return os.path.abspath(os.path.normpath(workspace))


def compute_sha256(source_bytes):
    """Return the lowercase SHA-256 hex digest of raw workscheme source bytes."""
    return hashlib.sha256(source_bytes).hexdigest()


def validate_program(source):
    if len(source) > MAX_WORKSCHEME_BYTES:
        raise WorkschemeDiscoveryError("Workscheme source exceeds the 2 MiB limit.")
    try:
        tree = ast.parse(source.decode("utf-8"))
    except (UnicodeDecodeError, SyntaxError, ValueError, RecursionError) as exc:
        raise WorkschemeDiscoveryError(f"Cannot parse workscheme: {exc}") from None
    if not any(isinstance(node, ast.AsyncFunctionDef) and node.name == "run" for node in tree.body):
        raise WorkschemeDiscoveryError("Define async def run(work, args).")


def metadata(source):
    """Read declarative information without importing the file or evaluating expressions."""
    try:
        tree = ast.parse(source.decode("utf-8"))
    except (UnicodeDecodeError, SyntaxError, ValueError, RecursionError):
        return "", {}
    description = next(iter((ast.get_docstring(tree) or "").splitlines()), "").strip()
    for node in tree.body:
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        if any(isinstance(t, ast.Name) and t.id == "ARGS_SCHEMA" for t in targets):
            try:
                schema = ast.literal_eval(node.value)
                if isinstance(schema, dict) and schema == json.loads(json.dumps(schema, allow_nan=False)):
                    return description, schema
            except (ValueError, SyntaxError, TypeError, RecursionError, OverflowError):
                break
    return description, {}


@contextmanager
def _open_anchored_root_fd(
    anchor_dir,
    relative_parts,
    *,
    strict,
    anchor_fd=None,
    anchor_logical_path=None,
    create=False,
):
    """Traverse `relative_parts` from an open anchor FD with `dir_fd` + `O_NOFOLLOW`.

    When `anchor_fd` is supplied, borrows it without re-opening or re-resolving by pathname
    (and never closes the caller's `anchor_fd`). Yields `(dir_fd, logical_root_path)` or
    `(None, None)` when missing and not `strict`.
    """
    borrowed_anchor = anchor_fd is not None
    if borrowed_anchor:
        current_fd = anchor_fd
        logical_path = Path(anchor_logical_path)
    else:
        anchor = Path(anchor_dir)
        try:
            current_fd = files.open(str(anchor), os.O_RDONLY | files.O_DIRECTORY | files.O_CLOEXEC)
        except FileNotFoundError:
            yield None, None
            return
        except OSError as exc:
            if strict:
                raise WorkschemeDiscoveryError(
                    f"Cannot open workschemes anchor folder {anchor}: {exc}"
                ) from None
            yield None, None
            return
        logical_path = _fd_canonical_path(current_fd, anchor)

    owns_current = not borrowed_anchor
    try:
        for part in relative_parts:
            logical_path = logical_path / part
            if create:
                try:
                    files.mkdir(part, 0o700, dir_fd=current_fd)
                except FileExistsError:
                    pass
                else:
                    files.sync(current_fd)
            try:
                next_fd = files.open(
                    part,
                    os.O_RDONLY | files.O_DIRECTORY | files.O_NOFOLLOW | files.O_CLOEXEC,
                    dir_fd=current_fd,
                )
            except FileNotFoundError:
                if owns_current:
                    files.close(current_fd)
                current_fd = None
                owns_current = False
                yield None, None
                return
            except OSError as exc:
                is_symlink = exc.errno == errno.ELOOP
                if not is_symlink and exc.errno == errno.ENOTDIR:
                    try:
                        is_symlink = stat.S_ISLNK(
                            files.lstat(part, dir_fd=current_fd).st_mode
                        )
                    except OSError:
                        is_symlink = False
                if owns_current:
                    files.close(current_fd)
                current_fd = None
                owns_current = False
                if is_symlink:
                    if strict:
                        raise WorkschemeDiscoveryError(
                            f"Workschemes folder must not be a symlink: {logical_path}."
                        ) from None
                    yield None, None
                    return
                if exc.errno == errno.ENOTDIR:
                    if strict:
                        raise WorkschemeDiscoveryError(
                            f"Workschemes path is not a directory: {logical_path}."
                        ) from None
                    yield None, None
                    return
                if strict:
                    raise WorkschemeDiscoveryError(
                        f"Cannot open workschemes folder {logical_path}: {exc}"
                    ) from None
                yield None, None
                return
            if owns_current:
                files.close(current_fd)
            current_fd = next_fd
            owns_current = True
        yield current_fd, logical_path
    finally:
        if current_fd is not None and owns_current:
            files.close(current_fd)


def _read_regular_file_from_dir_fd(dir_fd, filename, logical_dir):
    """Open `filename` inside `dir_fd` with `O_NOFOLLOW`, verify regular file, and read bounded."""
    if "/" in filename or filename in ("", ".", ".."):
        raise WorkschemeDiscoveryError(f"Unsafe workscheme filename: {filename!r}.")
    logical_file = logical_dir / filename
    try:
        fd = files.open(
            filename,
            os.O_RDONLY | files.O_NONBLOCK | files.O_NOFOLLOW | files.O_CLOEXEC,
            dir_fd=dir_fd,
        )
    except FileNotFoundError:
        raise
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise WorkschemeDiscoveryError(
                f"Workscheme file must not be a symlink: {logical_file}."
            ) from None
        if exc.errno in (errno.ENOTDIR, errno.EISDIR, errno.ENXIO):
            raise WorkschemeDiscoveryError(
                f"Workscheme path must be a regular file: {logical_file}."
            ) from None
        raise WorkschemeDiscoveryError(
            f"Cannot open workscheme {logical_file}: {exc}"
        ) from None

    try:
        info = files.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise WorkschemeDiscoveryError(
                f"Workscheme path must be a regular file: {logical_file}."
            )
        chunks = bytearray()
        while len(chunks) <= MAX_WORKSCHEME_BYTES:
            part = os.read(fd, MAX_WORKSCHEME_BYTES + 1 - len(chunks))
            if not part:
                break
            chunks.extend(part)
    finally:
        files.close(fd)

    if len(chunks) > MAX_WORKSCHEME_BYTES:
        raise WorkschemeDiscoveryError(
            f"Workscheme file exceeds the {MAX_WORKSCHEME_BYTES}-byte size limit: {logical_file}."
        )
    return logical_file, bytes(chunks)


def _roots(user_root, scope, workspace_fd, workspace_path, control):
    if scope not in (None, "builtin", "user", "project"):
        raise WorkschemeDiscoveryError(f"Unknown workscheme scope {scope!r}.")
    if scope in (None, "builtin"):
        yield "builtin", ARMORY.parent, (ARMORY.name,), None
    if scope in (None, "user"):
        root = Path(user_root)
        yield "user", root.parent, (root.name,), None
    if scope in (None, "project") and workspace_fd is not None:
        folder = workspace_path / ".zero" / "workschemes"
        # A workspace containing ZERO_HOME must never publish project code into the trusted library.
        blocked = folder == Path(user_root).resolve()
        if control:
            home, run, custody = (path.resolve() for path in control)
            checkout = any(workspace_path.is_relative_to(home / name) and workspace_path != home / name
                           for name in ("workspaces", "worktrees"))
            blocked |= (folder.is_relative_to(run) or folder.is_relative_to(custody)
                        or (folder.is_relative_to(home) and not checkout))
        if not blocked:
            yield "project", workspace_path, (".zero", "workschemes"), workspace_fd
        elif scope == "project":
            raise WorkschemeDiscoveryError("Project library overlaps this instance’s control files.")
    elif scope == "project":
        raise WorkschemeDiscoveryError("Project workschemes need a workspace.")


def discover_workschemes(user_root, *, workspace=None, workspace_fd=None, workspace_path=None,
                         scope=None, name=None, control=None):
    """Resolve project over user over built-in, retaining paths for the trust card."""
    if name is not None:
        validate_workscheme_name(name)
    if workspace_fd is None and workspace is not None:
        with open_validated_workspace(workspace) as (fd, path):
            return discover_workschemes(user_root, scope=scope, name=name,
                                        workspace_fd=fd, workspace_path=path, control=control)
    found = {}
    for kind, anchor, parts, fd in _roots(user_root, scope, workspace_fd, workspace_path, control):
        with _open_anchored_root_fd(
            anchor, parts, strict=name is not None, anchor_fd=fd, anchor_logical_path=anchor,
        ) as (root, folder):
            if root is None:
                continue
            for filename in ([f"{name}.py"] if name else sorted(files.listdir(root))):
                if not filename.endswith(".py") or not WORKSCHEME_NAME_RE.fullmatch(filename[:-3]):
                    continue
                stem = filename[:-3]
                try:
                    file, data = _read_regular_file_from_dir_fd(root, filename, folder)
                except FileNotFoundError:
                    continue
                except WorkschemeDiscoveryError:
                    if name is not None:
                        raise
                    found.pop(stem, None)
                    continue
                item = DiscoveredWorkscheme.read(stem, kind, file, data)
                if previous := found.get(stem):
                    item = replace(item, shadows=(previous.path, *previous.shadows))
                found[stem] = item
    return [found[key] for key in sorted(found)]


def resolve_workscheme(name, user_root, **options):
    found = discover_workschemes(user_root, name=validate_workscheme_name(name), **options)
    if not found:
        raise WorkschemeNotFoundError(f"No workscheme named {name!r} was found.")
    return found[0]


def save_workscheme(name, source, user_root, *, workspace=None, scope="user",
                    control=None, sandbox=None):
    """Publish a new file once. Concurrent saves cannot overwrite the winner."""
    validate_workscheme_name(name)
    if scope not in ("user", "project"):
        raise WorkschemeDiscoveryError("Save to the user or project scope.")
    if not isinstance(source, str):
        raise WorkschemeDiscoveryError("A workscheme needs UTF-8 source.")
    data = source.encode("utf-8")
    validate_program(data)
    with open_validated_workspace(workspace) as (fd, real):
        (_, anchor, parts, root), = _roots(user_root, scope, fd, real, control)
        expected = Path(anchor).resolve() if root is None else real
        expected = expected.joinpath(*parts)
        if sandbox is not None:
            sandbox.check_publication(expected, project=scope == "project")
        with _open_anchored_root_fd(
            anchor, parts, strict=True, anchor_fd=root, anchor_logical_path=anchor, create=True,
        ) as (directory, folder):
            if directory is None:
                raise WorkschemeDiscoveryError("The workscheme directory is unavailable.")
            if folder != expected or _fd_canonical_path(directory, folder) != expected:
                raise WorkschemeDiscoveryError("The workscheme directory changed.")
            if sandbox is not None:
                sandbox.check_publication(folder, project=scope == "project")
            target = f"{name}.py"
            try:
                write_whole_inside(directory, target, data, mode=0o600, exclusive=True)
            except FileExistsError:
                _, current = _read_regular_file_from_dir_fd(directory, target, folder)
                if current != data:
                    raise WorkschemeDiscoveryError(f"{folder / target} already exists.") from None
            return DiscoveredWorkscheme.read(name, scope, folder / target, data)
