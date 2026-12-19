"""Fast Git repository state collection for workspaces and settled turns."""

import hashlib
import os
import stat
import subprocess
from pathlib import Path

GIT_TIMEOUT_SECONDS = 5
TURN_END_GIT_TIMEOUT_SECONDS = 15

SAFE_GIT_CONFIG_FLAGS = (
    "-c", "core.hooksPath=/dev/null",
    "-c", "core.fsmonitor=false",
    "-c", "core.untrackedCache=false",
    "-c", "core.sshCommand=/bin/false",
    "-c", "core.attributesFile=/dev/null",
    "-c", "diff.external=",
)

STRIPPED_GIT_ENV = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_COMMON_DIR",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_CONFIG",
    "GIT_CONFIG_SYSTEM",
    "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG_COUNT",
    "GIT_EXEC_PATH",
    "GIT_TEMPLATE_DIR",
)


class GitStateError(RuntimeError):
    """Raised when a genuine Git workspace probe fails or exceeds its time limit."""


def safe_git_env(*, optional_locks=False):
    """Build a sanitized environment for host-side `git` subprocesses."""
    env = dict(os.environ)
    for key in STRIPPED_GIT_ENV:
        env.pop(key, None)
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    if optional_locks:
        # Prevent read-only probes from writing `.git/index.lock`.
        env["GIT_OPTIONAL_LOCKS"] = "0"
    return env


def decode_git_path(raw_bytes):
    """Decode a single raw Git path line, stripping only the trailing LF byte."""
    return Path(os.fsdecode(raw_bytes.removesuffix(b"\n")))


def neutralize_filter_flags(common_dir, *, admin_dir=None, timeout_seconds=GIT_TIMEOUT_SECONDS):
    """Return `-c` flags neutralizing any repo/worktree-configured content filter drivers."""
    config_files = [Path(common_dir) / "config"]
    if admin_dir is not None:
        wt_cfg = Path(admin_dir) / "config.worktree"
        if wt_cfg not in config_files:
            config_files.append(wt_cfg)
    flags = []
    seen = set()
    for config_path in config_files:
        try:
            exists = config_path.is_file()
        except OSError as exc:
            raise GitStateError(f"Could not inspect Git config {config_path}: {exc}") from None
        if not exists:
            continue
        try:
            proc = subprocess.run(
                [
                    "git",
                    *SAFE_GIT_CONFIG_FLAGS,
                    "config",
                    "--file",
                    str(config_path),
                    "--includes",
                    "--null",
                    "--get-regexp",
                    r"^filter\..*\.(smudge|clean|process|required)$",
                ],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=timeout_seconds,
                env=safe_git_env(optional_locks=True),
            )
        except subprocess.TimeoutExpired:
            raise GitStateError(
                f"Git filter config inspection exceeded the time limit ({timeout_seconds}s) for {config_path}."
            ) from None
        except OSError as exc:
            raise GitStateError(f"Could not inspect Git filter config {config_path}: {exc}") from None
        if proc.returncode == 1 and not proc.stderr.strip():
            continue
        if proc.returncode != 0:
            detail = proc.stderr.decode("utf-8", errors="replace").strip() or f"exit {proc.returncode}"
            raise GitStateError(f"Could not inspect Git filter config {config_path}: {detail}")
        if not proc.stdout:
            continue
        for entry in proc.stdout.split(b"\x00"):
            if not entry:
                continue
            key_bytes = entry.split(b"\n", 1)[0]
            key = key_bytes.decode("utf-8", errors="replace")
            if not key or key in seen:
                continue
            seen.add(key)
            if key.lower().endswith(".required"):
                flags.extend(("-c", f"{key}=false"))
            else:
                flags.extend(("-c", f"{key}="))
    return tuple(flags)


def _is_valid_git_marker(dot_git):
    """Accept `.git` only when it is a directory with `HEAD` or a valid `gitdir: ` file."""
    try:
        info = os.lstat(dot_git)
    except (OSError, ValueError):
        return False
    if stat.S_ISDIR(info.st_mode):
        try:
            head_info = os.lstat(dot_git / "HEAD")
        except (OSError, ValueError):
            return False
        return stat.S_ISREG(head_info.st_mode)
    if stat.S_ISREG(info.st_mode):
        try:
            with open(dot_git, "rb") as stream:
                raw = stream.read(4097)
        except (OSError, ValueError):
            return False
        if len(raw) > 4096 or b"\x00" in raw or not raw.startswith(b"gitdir: "):
            return False
        try:
            target = decode_git_path(raw.removeprefix(b"gitdir: "))
            if not target.is_absolute():
                target = dot_git.parent / target
            target_info = os.stat(target)
            head_info = os.stat(target / "HEAD")
        except (OSError, ValueError):
            return False
        return stat.S_ISDIR(target_info.st_mode) and stat.S_ISREG(head_info.st_mode)
    return False


def has_git_ancestor(workspace):
    """Fast filesystem check for a valid `.git` marker at or above `workspace`."""
    if not workspace:
        return False
    try:
        ws_str = os.fspath(workspace)
    except TypeError:
        return False
    if "\x00" in ws_str:
        return False
    folder = Path(ws_str)
    try:
        if not folder.is_dir():
            return False
    except (OSError, ValueError):
        return False
    for candidate in (folder, *folder.parents):
        if _is_valid_git_marker(candidate / ".git"):
            return True
    return False


def _run_git_bytes(workspace, *args, extra_flags=(), timeout_seconds=GIT_TIMEOUT_SECONDS):
    try:
        return subprocess.run(
            ["git", *SAFE_GIT_CONFIG_FLAGS, *extra_flags, "-C", str(workspace), *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout_seconds,
            env=safe_git_env(optional_locks=True),
        )
    except subprocess.TimeoutExpired:
        raise GitStateError(
            f"Git state probe exceeded the time limit ({timeout_seconds}s) in {workspace}."
        ) from None
    except OSError as exc:
        raise GitStateError(f"Could not run git in {workspace}: {exc}") from None


def parse_porcelain_z(raw_bytes):
    """Keep the exact index and worktree records for each destination path."""
    records = {}
    tokens = iter(raw_bytes.split(b"\x00"))
    for token in tokens:
        if len(token) < 4:
            continue
        xy = token[:2]
        name = os.fsdecode(token[3:])
        # Rename and copy records carry a second NUL-terminated source path token.
        if b"R" in xy or b"C" in xy:
            token += b"\0" + next(tokens, b"")
        # A staged deletion can also have an untracked replacement.
        records[name] = records.get(name, b"") + token + b"\0"
    return records


def head_sha(folder, *, timeout_seconds=GIT_TIMEOUT_SECONDS):
    head = _run_git_bytes(
        folder, "rev-parse", "--verify", "HEAD", timeout_seconds=timeout_seconds,
    )
    return head.stdout.decode("utf-8", errors="replace").strip() if head.returncode == 0 else None


def repository(workspace, *, timeout_seconds=GIT_TIMEOUT_SECONDS):
    """Return the applicable root and per-repository filter overrides."""
    if not workspace:
        return None
    folder = Path(workspace)
    if not has_git_ancestor(folder):
        return None
    inside = _run_git_bytes(
        folder, "rev-parse", "--is-inside-work-tree", timeout_seconds=timeout_seconds,
    )
    if inside.returncode != 0:
        err_lower = inside.stderr.lower()
        if inside.returncode == 128 and b"not a git repository" in err_lower:
            return None
        detail = inside.stderr.decode("utf-8", errors="replace").strip() or f"exit {inside.returncode}"
        raise GitStateError(f"Git repository probe failed in {workspace}: {detail}")
    if inside.stdout.removesuffix(b"\n") != b"true":
        return None

    top_proc = _run_git_bytes(
        folder, "rev-parse", "--path-format=absolute", "--show-toplevel",
        timeout_seconds=timeout_seconds,
    )
    if top_proc.returncode != 0:
        detail = top_proc.stderr.decode("utf-8", errors="replace").strip() or f"exit {top_proc.returncode}"
        raise GitStateError(f"Could not determine Git top-level directory in {workspace}: {detail}")
    repo_top = decode_git_path(top_proc.stdout)

    common_proc = _run_git_bytes(
        folder, "rev-parse", "--path-format=absolute", "--git-common-dir",
        timeout_seconds=timeout_seconds,
    )
    if common_proc.returncode != 0 or not common_proc.stdout:
        detail = common_proc.stderr.decode("utf-8", errors="replace").strip() or f"exit {common_proc.returncode}"
        raise GitStateError(f"Could not determine Git common directory in {workspace}: {detail}")
    git_dir_proc = _run_git_bytes(
        folder, "rev-parse", "--path-format=absolute", "--git-dir",
        timeout_seconds=timeout_seconds,
    )
    if git_dir_proc.returncode != 0 or not git_dir_proc.stdout:
        detail = git_dir_proc.stderr.decode("utf-8", errors="replace").strip() or f"exit {git_dir_proc.returncode}"
        raise GitStateError(f"Could not determine Git directory in {workspace}: {detail}")
    filter_flags = neutralize_filter_flags(
        decode_git_path(common_proc.stdout),
        admin_dir=decode_git_path(git_dir_proc.stdout),
        timeout_seconds=timeout_seconds,
    )

    return repo_top, filter_flags


def _status(root, filter_flags, *, name=None, timeout_seconds=GIT_TIMEOUT_SECONDS):
    paths = ("--", name) if name is not None else ()
    result = _run_git_bytes(
        root, "--literal-pathspecs", "status", "--porcelain=v1", "-z", "-uall", *paths,
        extra_flags=filter_flags, timeout_seconds=timeout_seconds,
    )
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", errors="replace").strip() or f"exit {result.returncode}"
        raise GitStateError(f"Git status failed in {root}: {detail}")
    return parse_porcelain_z(result.stdout)


def path_revision(path, status):
    """Combine the Git records with file metadata so staging and edits both count."""
    if status is None:
        return "clean"
    digest = hashlib.blake2s(status, digest_size=16)
    try:
        info = path.lstat()
    except OSError:
        # Deleted paths still have Git status.
        pass
    else:
        stamp = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        digest.update(str(stamp).encode())
    return digest.hexdigest()


def written_revision(workspace, relative_path):
    """Observe one successful write before the next tool can change the index or file."""
    context = repository(workspace)
    if context is None:
        return None
    root, flags = context
    path = Path(workspace).resolve() / relative_path
    name = path.relative_to(root).as_posix()
    status = _status(root, flags, name=name).get(name)
    # A literal pathspec hides the source of a staged rename or copy, so
    # Git can report its destination as added until it sees the full index.
    if status and status.startswith(b"A"):
        status = _status(root, flags).get(name)
    return path_revision(path, status)


def collect_git_state(workspace, *, base_sha=None, timeout_seconds=GIT_TIMEOUT_SECONDS):
    """Collect the workspace's Git state, or None outside a working tree."""
    context = repository(workspace, timeout_seconds=timeout_seconds)
    if context is None:
        return None
    repo_top, filter_flags = context
    folder = Path(workspace)
    head = head_sha(folder, timeout_seconds=timeout_seconds)

    branch_proc = _run_git_bytes(
        folder, "symbolic-ref", "--quiet", "--short", "HEAD", timeout_seconds=timeout_seconds,
    )
    branch = (
        branch_proc.stdout.decode("utf-8", errors="replace").strip()
        if branch_proc.returncode == 0
        else None
    )

    statuses = _status(repo_top, filter_flags, timeout_seconds=timeout_seconds)
    effective_base = base_sha if base_sha is not None else head
    state = {
        "head_sha": head,
        "base_sha": effective_base,
        "branch": branch,
        "dirty": bool(statuses),
        "changed_files": list(statuses),
    }
    if statuses:
        # Git names paths from the repository root, while file tools operate
        # from the session workspace, which may be a subdirectory.
        workspace = folder.resolve()
        revisions = {}
        digest = hashlib.sha256()
        for name, status in statuses.items():
            path = repo_top / name
            key = name if workspace == repo_top else path.relative_to(workspace, walk_up=True).as_posix()
            revisions[key] = path_revision(path, status)
            digest.update(revisions[key].encode())
        state["change_revision"] = digest.hexdigest()
        state["path_revisions"] = revisions
    return state
