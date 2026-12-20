"""Managed linked Git worktree creation, verification, cleanup, and rollback."""

import os
import re
import secrets
import shutil
import stat
import subprocess
import threading
import weakref
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

import paths
from operating_system import files
from components.worktrees.git_state import (
    SAFE_GIT_CONFIG_FLAGS,
    GitStateError,
    collect_git_state,
    decode_git_path,
    neutralize_filter_flags,
    safe_git_env,
)

GIT_COMMAND_TIMEOUT_SECONDS = 15
SLUG_MAX_CHARS = 40
SHORT_ID_TRIES = 8
SLUG_SANITIZE = re.compile(r"[^A-Za-z0-9._-]+")

_BRANCH_LOCKS_GUARD = threading.Lock()
_BRANCH_LOCKS = weakref.WeakValueDictionary()


class WorktreeError(ValueError):
    """Fail-closed error when creating, validating, or cleaning up a managed worktree."""


def _branch_lock(common_dir, branch):
    key = (str(common_dir), str(branch))
    with _BRANCH_LOCKS_GUARD:
        lock = _BRANCH_LOCKS.get(key)
        if lock is None:
            lock = _BRANCH_LOCKS[key] = threading.Lock()
        return lock


def _parse_identity(raw, label):
    if (
        not isinstance(raw, (list, tuple))
        or len(raw) != 2
        or any(isinstance(part, bool) or not isinstance(part, int) for part in raw)
    ):
        raise WorktreeError(f"Managed worktree metadata has invalid {label}.")
    return (raw[0], raw[1])


@dataclass(frozen=True, slots=True)
class ManagedWorktree:
    path: str
    admin_dir: str
    repo_root: str
    common_dir: str
    branch: str
    base_sha: str
    created_branch: bool
    path_identity: tuple[int, int]
    admin_identity: tuple[int, int]
    common_identity: tuple[int, int]

    def to_dict(self):
        return {
            "path": self.path,
            "admin_dir": self.admin_dir,
            "repo_root": self.repo_root,
            "common_dir": self.common_dir,
            "branch": self.branch,
            "base_sha": self.base_sha,
            "created_branch": self.created_branch,
            "path_identity": [self.path_identity[0], self.path_identity[1]],
            "admin_identity": [self.admin_identity[0], self.admin_identity[1]],
            "common_identity": [self.common_identity[0], self.common_identity[1]],
        }

    @classmethod
    def from_dict(cls, raw):
        if not isinstance(raw, Mapping):
            raise WorktreeError("Managed worktree metadata must be a mapping.")
        required_strings = ("path", "admin_dir", "repo_root", "common_dir", "branch", "base_sha")
        values = {}
        for key in required_strings:
            val = raw.get(key)
            if not isinstance(val, str) or not val:
                raise WorktreeError(f"Managed worktree metadata is missing {key!r}.")
            values[key] = val
        created_branch = bool(raw.get("created_branch", True))
        path_identity = _parse_identity(raw.get("path_identity"), "path_identity")
        admin_identity = _parse_identity(raw.get("admin_identity"), "admin_identity")
        common_identity = _parse_identity(raw.get("common_identity"), "common_identity")
        return cls(
            **values,
            created_branch=created_branch,
            path_identity=path_identity,
            admin_identity=admin_identity,
            common_identity=common_identity,
        )


def _run_git_bytes(
    cwd, *args, extra_flags=(), timeout_seconds=GIT_COMMAND_TIMEOUT_SECONDS, optional_locks=False,
):
    try:
        return subprocess.run(
            ["git", *SAFE_GIT_CONFIG_FLAGS, *extra_flags, "-C", str(cwd), *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout_seconds,
            env=safe_git_env(optional_locks=optional_locks),
        )
    except OSError as exc:
        raise WorktreeError(f"Could not run git: {exc}") from None
    except subprocess.TimeoutExpired:
        raise WorktreeError("Git command exceeded the time limit.") from None


def _run_git_common(
    common_dir, *args, extra_flags=(), timeout_seconds=GIT_COMMAND_TIMEOUT_SECONDS, optional_locks=False,
):
    """Run a host Git command directly against a verified `--git-dir=<common_dir>`."""
    try:
        return subprocess.run(
            [
                "git",
                *SAFE_GIT_CONFIG_FLAGS,
                *extra_flags,
                f"--git-dir={common_dir}",
                *args,
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout_seconds,
            env=safe_git_env(optional_locks=optional_locks),
        )
    except OSError as exc:
        raise WorktreeError(f"Could not run git: {exc}") from None
    except subprocess.TimeoutExpired:
        raise WorktreeError("Git command exceeded the time limit.") from None


def _is_git_dir(path):
    try:
        return (Path(path) / "HEAD").is_file()
    except OSError:
        return False


def _run_git_target(
    target, *args, extra_flags=(), timeout_seconds=GIT_COMMAND_TIMEOUT_SECONDS, optional_locks=False,
):
    if _is_git_dir(target):
        return _run_git_common(
            target,
            *args,
            extra_flags=extra_flags,
            timeout_seconds=timeout_seconds,
            optional_locks=optional_locks,
        )
    return _run_git_bytes(
        target,
        *args,
        extra_flags=extra_flags,
        timeout_seconds=timeout_seconds,
        optional_locks=optional_locks,
    )


def _safe_filter_flags(common_dir, *, admin_dir=None):
    try:
        return neutralize_filter_flags(common_dir, admin_dir=admin_dir)
    except GitStateError as exc:
        raise WorktreeError(str(exc)) from None


def _stderr_text(proc):
    return proc.stderr.decode("utf-8", errors="replace").strip()


def _stdout_line(proc):
    return proc.stdout.decode("utf-8", errors="replace").removesuffix("\n")


def _prepare_worktrees_root(worktrees_root):
    """Ensure `ZERO_HOME/worktrees` is a real 0700 directory without following symlinks."""
    wt_root = Path(os.path.normpath(str(Path(worktrees_root))))
    if not wt_root.is_absolute():
        raise WorktreeError(f"Worktrees root must be absolute: {worktrees_root}")
    parent = wt_root.parent
    paths.make_folders(parent)
    try:
        paths.directory_identity_no_symlinks(parent)
    except (OSError, ValueError) as exc:
        raise WorktreeError(
            f"Worktrees parent directory cannot contain symlinks: {exc}"
        ) from None
    if os.path.lexists(wt_root):
        st = os.lstat(wt_root)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise WorktreeError(
                f"Worktrees folder must be a real directory, not a symlink: {wt_root}"
            )
    else:
        try:
            files.mkdir(wt_root, 0o700)
        except FileExistsError:
            st = os.lstat(wt_root)
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                raise WorktreeError(
                    f"Worktrees folder must be a real directory, not a symlink: {wt_root}"
                ) from None
        else:
            paths.sync_folder(parent, required=True)
    try:
        with paths.open_directory_inside(wt_root.anchor, wt_root.relative_to(wt_root.anchor)) as fd:
            files.fchmod(fd, 0o700)
    except (OSError, ValueError) as exc:
        raise WorktreeError(
            f"Worktrees folder must be a real directory without symlinks: {exc}"
        ) from None
    return wt_root


def _repo_slug(repo_root):
    cleaned = SLUG_SANITIZE.sub("-", repo_root.name).strip(".-")
    if not cleaned:
        cleaned = "repo"
    return cleaned[:SLUG_MAX_CHARS]


def _validate_branch_name(repo_root, branch):
    if not isinstance(branch, str) or not branch:
        raise WorktreeError("Worktree branch name must be a non-empty string.")
    if branch != branch.strip() or "\x00" in branch or "\n" in branch or "\r" in branch:
        raise WorktreeError(f"Invalid Git branch name: {branch!r}.")
    if branch.startswith("-") or ".." in branch or branch == "@" or "@{" in branch:
        raise WorktreeError(f"Invalid Git branch name: {branch!r}.")
    checked_branch = _run_git_bytes(
        repo_root, "check-ref-format", "--branch", branch, optional_locks=True,
    )
    if checked_branch.returncode != 0:
        raise WorktreeError(f"Invalid Git branch name: {branch!r}.")
    canonical = _stdout_line(checked_branch)
    if canonical != branch:
        raise WorktreeError(f"Branch name must be a literal Git branch name: {branch!r}.")
    checked_ref = _run_git_bytes(
        repo_root, "check-ref-format", f"refs/heads/{branch}", optional_locks=True,
    )
    if checked_ref.returncode != 0:
        raise WorktreeError(f"Invalid Git branch name: {branch!r}.")
    return branch


def _checked_out_branches(git_target):
    listed = _run_git_target(git_target, "worktree", "list", "--porcelain", optional_locks=True)
    if listed.returncode != 0:
        detail = _stderr_text(listed) or "failed to list Git worktrees"
        raise WorktreeError(f"Could not inspect existing worktrees: {detail}")
    checked_out = set()
    for line in listed.stdout.split(b"\n"):
        if line.startswith(b"branch refs/heads/"):
            checked_out.add(os.fsdecode(line.removeprefix(b"branch refs/heads/")))
    return checked_out


def branch_exists(git_target, branch):
    """True if `refs/heads/<branch>` exists in `git_target` (`repo_root` or `common_dir`)."""
    check = _run_git_target(
        git_target, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}",
        optional_locks=True,
    )
    return check.returncode == 0


def _verified_admin_entries_for(common_dir, target_dir):
    """Return `<common_dir>/worktrees/<entry>` paths whose `gitdir` points to `target_dir/.git`."""
    wt_admin_root = Path(common_dir) / "worktrees"
    if not wt_admin_root.is_dir():
        return []
    expected_gitdir = Path(os.path.normpath(str(Path(target_dir) / ".git")))
    found = []
    try:
        candidates = list(os.scandir(wt_admin_root))
    except OSError as exc:
        raise WorktreeError(f"Could not inspect {wt_admin_root}: {exc}") from None
    for entry in candidates:
        if not entry.is_dir(follow_symlinks=False):
            continue
        admin_entry = Path(entry.path)
        try:
            raw, truncated = paths.read_bounded_inside(admin_entry, "gitdir", 4096)
        except (OSError, ValueError):
            continue
        if truncated:
            continue
        pointed = decode_git_path(raw)
        if not pointed.is_absolute():
            pointed = admin_entry / pointed
        pointed = Path(os.path.normpath(str(pointed)))
        if pointed == expected_gitdir:
            found.append(admin_entry)
    return found


def _remove_verified_admin_entries(common_dir, target_dir):
    """Remove only symlink-free `<common_dir>/worktrees/<entry>` dirs whose `gitdir` targets `target_dir`."""
    for admin_entry in _verified_admin_entries_for(common_dir, target_dir):
        try:
            paths.directory_identity_no_symlinks(admin_entry)
        except (OSError, ValueError) as exc:
            raise WorktreeError(f"Refusing to remove unverified admin dir {admin_entry}: {exc}") from None
        shutil.rmtree(admin_entry)


def artifacts_absent(repo_root, common_dir, target_dir, branch, *, created_branch):
    """True only when checkout dir, verified admin entry, and owned branch ref are all absent."""
    if os.path.lexists(target_dir):
        return False
    try:
        if _verified_admin_entries_for(common_dir, target_dir):
            return False
    except WorktreeError:
        return False
    git_target = common_dir if Path(common_dir).is_dir() else repo_root
    if created_branch and branch and Path(git_target).is_dir():
        try:
            if branch_exists(git_target, branch):
                return False
        except WorktreeError:
            return False
    return True


def rollback_single_worktree(
    repo_root,
    common_dir,
    target_dir,
    branch,
    *,
    created_branch,
    expected_path_identity=None,
    expected_tip_sha=None,
    worktrees_root=None,
    meta=None,
):
    """Surgically roll back one worktree checkout, its admin entry, and newly created branch."""
    repo_root = Path(repo_root)
    common_dir = Path(common_dir)
    target = Path(target_dir)
    errors = []

    if meta is not None:
        try:
            paths.verify_managed_worktree(
                meta.to_dict() if isinstance(meta, ManagedWorktree) else meta,
                worktrees_root=worktrees_root,
                require_worktree_exists=os.path.lexists(target),
                require_common_exists=False,
            )
        except ValueError as exc:
            raise WorktreeError(str(exc)) from None
    elif os.path.lexists(target):
        if expected_path_identity is not None:
            try:
                live_id = paths.directory_identity_no_symlinks(target)
            except (OSError, ValueError) as exc:
                raise WorktreeError(f"Refusing to remove worktree {target}: {exc}") from None
            if live_id != tuple(expected_path_identity):
                raise WorktreeError(
                    f"Refusing to remove worktree {target}: directory identity changed."
                )
        else:
            try:
                paths.verify_partial_worktree_ownership(
                    target, common_dir, worktrees_root=worktrees_root,
                )
            except (OSError, ValueError) as exc:
                raise WorktreeError(str(exc)) from None

    if os.path.lexists(target):
        if common_dir.is_dir():
            admin_for_filters = (
                meta.admin_dir
                if isinstance(meta, ManagedWorktree)
                else (meta.get("admin_dir") if isinstance(meta, Mapping) else None)
            )
            filter_flags = _safe_filter_flags(common_dir, admin_dir=admin_for_filters)
            removed = _run_git_common(
                common_dir,
                "worktree",
                "remove",
                "--force",
                "--",
                str(target),
                extra_flags=filter_flags,
            )
            if removed.returncode != 0 and os.path.lexists(target):
                try:
                    if os.path.islink(target):
                        raise WorktreeError(f"Refusing to remove symlinked worktree: {target}")
                    shutil.rmtree(target)
                except OSError as exc:
                    errors.append(f"remove checkout: {exc}")
        else:
            try:
                if os.path.islink(target):
                    raise WorktreeError(f"Refusing to remove symlinked worktree: {target}")
                shutil.rmtree(target)
            except OSError as exc:
                errors.append(f"remove checkout: {exc}")

    try:
        if meta is not None:
            admin_dir = Path(meta.admin_dir if isinstance(meta, ManagedWorktree) else meta["admin_dir"])
            if os.path.lexists(admin_dir):
                shutil.rmtree(admin_dir)
        else:
            _remove_verified_admin_entries(common_dir, target)
    except (OSError, WorktreeError) as exc:
        errors.append(f"remove admin entry: {exc}")

    if created_branch and branch and common_dir.is_dir() and branch_exists(common_dir, branch):
        if branch in _checked_out_branches(common_dir):
            errors.append(f"branch {branch!r} is checked out in another worktree")
        else:
            ref = f"refs/heads/{branch}"
            if expected_tip_sha:
                deleted = _run_git_common(
                    common_dir, "update-ref", "-d", ref, expected_tip_sha,
                )
                if deleted.returncode != 0 and branch_exists(common_dir, branch):
                    errors.append(
                        f"delete branch {branch!r}: {_stderr_text(deleted) or 'ref moved'}"
                    )
            else:
                deleted = _run_git_common(common_dir, "branch", "-D", "--", branch)
                if deleted.returncode != 0 and branch_exists(common_dir, branch):
                    errors.append(
                        f"delete branch {branch!r}: {_stderr_text(deleted) or 'branch delete failed'}"
                    )

    if errors:
        raise WorktreeError("; ".join(errors))


def create_worktree(
    source_workspace,
    worktrees_root,
    *,
    worktree_spec,
    short_id=None,
    on_intent=None,
):
    """Create a linked Git worktree under `worktrees_root` and verify its canonical paths."""
    if isinstance(worktree_spec, bool):
        if not worktree_spec:
            raise WorktreeError("worktree must be true or a branch name string.")
        requested_branch = None
    elif isinstance(worktree_spec, str):
        requested_branch = worktree_spec
    else:
        raise WorktreeError("worktree must be a boolean, branch name string, or null.")

    source = Path(source_workspace)
    if not source.is_dir():
        raise WorktreeError(f"Source workspace does not exist: {source_workspace}")

    inside = _run_git_bytes(source, "rev-parse", "--is-inside-work-tree", optional_locks=True)
    if inside.returncode != 0 or _stdout_line(inside) != "true":
        raise WorktreeError("Worktree mode requires a Git repository workspace.")

    top = _run_git_bytes(
        source, "rev-parse", "--path-format=absolute", "--show-toplevel", optional_locks=True,
    )
    if top.returncode != 0 or not top.stdout:
        raise WorktreeError("Could not determine Git repository root.")
    repo_root = Path(os.path.realpath(decode_git_path(top.stdout)))

    common = _run_git_bytes(
        source, "rev-parse", "--path-format=absolute", "--git-common-dir", optional_locks=True,
    )
    if common.returncode != 0 or not common.stdout:
        raise WorktreeError("Could not determine Git common directory.")
    common_dir = Path(os.path.realpath(decode_git_path(common.stdout)))
    try:
        common_identity = paths.directory_identity_no_symlinks(common_dir)
    except (OSError, ValueError) as exc:
        raise WorktreeError(
            f"Git common directory must be a real directory without symlinks: {exc}"
        ) from None

    head = _run_git_bytes(repo_root, "rev-parse", "--verify", "HEAD", optional_locks=True)
    if head.returncode != 0 or not head.stdout:
        raise WorktreeError(
            "Cannot create a worktree from an unborn Git repository (no commits yet)."
        )
    source_head_sha = _stdout_line(head)

    wt_root = _prepare_worktrees_root(worktrees_root)
    slug = _repo_slug(repo_root)
    explicit_short_id = short_id is not None

    if requested_branch is not None:
        branch = _validate_branch_name(repo_root, requested_branch)
        lock = _branch_lock(common_dir, branch)
    else:
        checked_out = _checked_out_branches(repo_root)
        branch = None
        for _ in range(SHORT_ID_TRIES):
            candidate_id = short_id if explicit_short_id else secrets.token_hex(4)
            candidate_branch = f"zero/{candidate_id}"
            candidate_dir = wt_root / f"{slug}-{candidate_id}"
            if (
                not os.path.lexists(candidate_dir)
                and candidate_branch not in checked_out
                and not branch_exists(repo_root, candidate_branch)
            ):
                branch = candidate_branch
                short_id = candidate_id
                explicit_short_id = True
                break
            if explicit_short_id:
                raise WorktreeError(
                    f"Worktree branch or directory for {candidate_id!r} already exists."
                )
        if branch is None:
            raise WorktreeError("Could not allocate a unique worktree directory and branch.")
        lock = _branch_lock(common_dir, branch)

    with lock:
        checked_out = _checked_out_branches(repo_root)
        if branch in checked_out:
            raise WorktreeError(
                f"Branch {branch!r} is already checked out in another worktree."
            )
        preexisting_branch = branch_exists(repo_root, branch)
        target_dir = None
        for _ in range(SHORT_ID_TRIES):
            candidate_id = short_id if explicit_short_id else secrets.token_hex(4)
            candidate_dir = wt_root / f"{slug}-{candidate_id}"
            if not os.path.lexists(candidate_dir):
                target_dir = candidate_dir
                break
            if explicit_short_id:
                raise WorktreeError(f"Worktree directory already exists: {candidate_dir}")
        if target_dir is None:
            raise WorktreeError("Could not allocate a unique worktree directory.")

        created_branch = not preexisting_branch
        filter_flags = _safe_filter_flags(common_dir)
        intent_payload = {
            "target_dir": str(target_dir),
            "repo_root": str(repo_root),
            "common_dir": str(common_dir),
            "branch": branch,
            "created_branch": created_branch,
            "branch_created_confirmed": False,
            "source_head_sha": source_head_sha,
        }
        if on_intent is not None:
            on_intent(intent_payload)

        add_attempted = False
        branch_created_confirmed = False
        try:
            add_attempted = True
            if created_branch:
                added = _run_git_bytes(
                    repo_root,
                    "worktree",
                    "add",
                    "-b",
                    branch,
                    "--",
                    str(target_dir),
                    source_head_sha,
                    extra_flags=filter_flags,
                )
            else:
                added = _run_git_bytes(
                    repo_root,
                    "worktree",
                    "add",
                    "--",
                    str(target_dir),
                    branch,
                    extra_flags=filter_flags,
                )
            if added.returncode != 0:
                detail = _stderr_text(added) or _stdout_line(added) or "git worktree add failed"
                raise WorktreeError(f"Could not create Git worktree: {detail}")
            if created_branch:
                branch_created_confirmed = True
                if on_intent is not None:
                    on_intent({**intent_payload, "branch_created_confirmed": True})

            target_real = Path(os.path.realpath(target_dir))
            if target_real != target_dir:
                raise WorktreeError(
                    f"Managed worktree path resolved through a symlink: {target_dir} -> {target_real}"
                )
            path_identity = paths.directory_identity_no_symlinks(target_real)

            admin_proc = _run_git_bytes(
                target_real,
                "rev-parse",
                "--path-format=absolute",
                "--git-dir",
                optional_locks=True,
            )
            if admin_proc.returncode != 0 or not admin_proc.stdout:
                raise WorktreeError("Could not resolve managed worktree admin directory.")
            admin_path = decode_git_path(admin_proc.stdout)
            admin_real = Path(os.path.realpath(admin_path))
            if admin_real != admin_path:
                raise WorktreeError(
                    f"Managed worktree admin directory resolved through a symlink: {admin_path}"
                )
            admin_identity = paths.directory_identity_no_symlinks(admin_real)

            wt_head = _run_git_bytes(
                target_real, "rev-parse", "--verify", "HEAD", optional_locks=True,
            )
            if wt_head.returncode != 0 or not wt_head.stdout:
                raise WorktreeError("Could not resolve managed worktree HEAD.")
            base_sha = _stdout_line(wt_head)

            candidate_meta = ManagedWorktree(
                path=str(target_real),
                admin_dir=str(admin_real),
                repo_root=str(repo_root),
                common_dir=str(common_dir),
                branch=branch,
                base_sha=base_sha,
                created_branch=created_branch,
                path_identity=path_identity,
                admin_identity=admin_identity,
                common_identity=common_identity,
            )
            try:
                paths.verify_managed_worktree(
                    candidate_meta.to_dict(), worktrees_root=wt_root,
                )
            except ValueError as exc:
                raise WorktreeError(str(exc)) from None
        except BaseException as exc:
            has_wt_evidence = os.path.lexists(target_dir) or bool(
                _verified_admin_entries_for(common_dir, target_dir)
            )
            allow_branch_delete = (
                created_branch and add_attempted and (branch_created_confirmed or has_wt_evidence)
            )
            try:
                rollback_single_worktree(
                    repo_root,
                    common_dir,
                    target_dir,
                    branch,
                    created_branch=allow_branch_delete,
                    expected_tip_sha=source_head_sha if allow_branch_delete else None,
                    worktrees_root=wt_root,
                )
            except Exception:
                # Preserve original failure while keeping journal entry intact for boot retry.
                pass
            raise exc

        return candidate_meta


def measure_branch_progress(meta):
    """Return `(commits_ahead, tip_sha)` measured on `refs/heads/<meta.branch>` via `common_dir`."""
    if not isinstance(meta, ManagedWorktree):
        meta = ManagedWorktree.from_dict(meta)
    common_dir = Path(meta.common_dir)
    if not common_dir.is_dir() or not meta.branch:
        return 0, None
    if not branch_exists(common_dir, meta.branch):
        return 0, None
    ref = f"refs/heads/{meta.branch}"
    tip_proc = _run_git_common(common_dir, "rev-parse", "--verify", ref, optional_locks=True)
    if tip_proc.returncode != 0 or not tip_proc.stdout:
        detail = _stderr_text(tip_proc) or f"exit {tip_proc.returncode}"
        raise WorktreeError(f"Could not inspect branch {meta.branch!r}: {detail}")
    tip_sha = _stdout_line(tip_proc)
    rev = _run_git_common(
        common_dir, "rev-list", "--count", f"{meta.base_sha}..{ref}", optional_locks=True,
    )
    if rev.returncode != 0:
        detail = _stderr_text(rev) or f"exit {rev.returncode}"
        raise WorktreeError(
            f"Could not count commits ahead on branch {meta.branch!r}: {detail}"
        )
    try:
        commits_ahead = int(_stdout_line(rev))
    except ValueError as exc:
        raise WorktreeError(
            f"Unexpected commit count for branch {meta.branch!r}: {exc}"
        ) from None
    return commits_ahead, tip_sha


def check_cleanup_preconditions(meta, *, keep_branch=None, force=False, worktrees_root=None):
    """Validate identity, `.git` linkage, dirty state, and branch progress before cleanup."""
    if not isinstance(meta, ManagedWorktree):
        meta = ManagedWorktree.from_dict(meta)
    wt_path = Path(meta.path)
    common_dir = Path(meta.common_dir)
    wt_exists = os.path.lexists(wt_path)
    try:
        paths.verify_managed_worktree(
            meta.to_dict(),
            worktrees_root=worktrees_root,
            require_worktree_exists=wt_exists,
            require_common_exists=common_dir.is_dir(),
        )
    except ValueError as exc:
        raise WorktreeError(str(exc)) from None
    if wt_exists:
        try:
            state = collect_git_state(wt_path, base_sha=meta.base_sha)
        except GitStateError as exc:
            if not force:
                raise WorktreeError(str(exc)) from None
            state = None
        if state is not None and state["dirty"] and not force:
            raise WorktreeError(
                f"Worktree {meta.path} has uncommitted changes; "
                "commit or discard them, or pass force=true."
            )
    commits_ahead, tip_sha = measure_branch_progress(meta)
    effective_keep_branch = (
        bool(keep_branch) if keep_branch is not None else (not meta.created_branch or commits_ahead > 0)
    )
    return commits_ahead, tip_sha, effective_keep_branch


def cleanup_worktree(
    meta, *, keep_branch=None, force=False, expected_tip_sha=None, worktrees_root=None,
):
    """Remove a managed worktree checkout and atomically delete its branch ref when requested."""
    if not isinstance(meta, ManagedWorktree):
        meta = ManagedWorktree.from_dict(meta)
    commits_ahead, live_tip_sha, effective_keep_branch = check_cleanup_preconditions(
        meta, keep_branch=keep_branch, force=force, worktrees_root=worktrees_root,
    )
    tip_to_delete = expected_tip_sha if expected_tip_sha is not None else live_tip_sha

    wt_path = Path(meta.path)
    admin_dir = Path(meta.admin_dir)
    common_dir = Path(meta.common_dir)

    if os.path.lexists(wt_path):
        if common_dir.is_dir():
            filter_flags = _safe_filter_flags(common_dir, admin_dir=admin_dir)
            remove_args = ["worktree", "remove"]
            if force:
                remove_args.append("--force")
            remove_args.extend(["--", str(wt_path)])
            removed = _run_git_common(common_dir, *remove_args, extra_flags=filter_flags)
            if removed.returncode != 0:
                detail = _stderr_text(removed) or _stdout_line(removed) or "git worktree remove failed"
                raise WorktreeError(f"Could not remove worktree: {detail}")
        elif force:
            # Shared verifier confirmed path_identity & O_NOFOLLOW root in check_cleanup_preconditions.
            shutil.rmtree(wt_path)
        else:
            raise WorktreeError(
                f"Source repository Git directory {meta.common_dir} is missing; "
                f"pass force=true to remove {meta.path}."
            )
    elif os.path.lexists(admin_dir):
        # Shared verifier confirmed recorded admin_identity, symlink-free ancestry, and gitdir back-pointer.
        shutil.rmtree(admin_dir)

    if os.path.lexists(wt_path):
        raise WorktreeError(f"Worktree checkout still exists after removal: {wt_path}")
    if common_dir.is_dir() and (
        os.path.lexists(admin_dir) or _verified_admin_entries_for(common_dir, wt_path)
    ):
        raise WorktreeError(f"Worktree admin registration still exists after removal: {admin_dir}")

    if not effective_keep_branch and meta.branch and common_dir.is_dir():
        if branch_exists(common_dir, meta.branch):
            if meta.branch in _checked_out_branches(common_dir):
                raise WorktreeError(
                    f"Branch {meta.branch!r} is checked out in another worktree; refusing to delete."
                )
            ref = f"refs/heads/{meta.branch}"
            if tip_to_delete is None:
                raise WorktreeError(
                    f"Cannot atomically delete branch {meta.branch!r}: missing tip SHA."
                )
            deleted = _run_git_common(common_dir, "update-ref", "-d", ref, tip_to_delete)
            if deleted.returncode != 0 or branch_exists(common_dir, meta.branch):
                detail = _stderr_text(deleted) or "branch moved concurrently"
                raise WorktreeError(
                    f"Removed worktree but could not delete branch {meta.branch!r}: {detail}"
                )

    return {
        "cleaned": True,
        "path": meta.path,
        "branch": meta.branch,
        "branch_kept": effective_keep_branch,
        "commits_ahead": commits_ahead,
    }


def rollback_worktree(meta, *, worktrees_root=None):
    """Surgically roll back an uncommitted newly created worktree; raises on failure."""
    if not isinstance(meta, ManagedWorktree):
        meta = ManagedWorktree.from_dict(meta)
    rollback_single_worktree(
        meta.repo_root,
        meta.common_dir,
        meta.path,
        meta.branch,
        created_branch=meta.created_branch,
        expected_path_identity=meta.path_identity,
        expected_tip_sha=meta.base_sha if meta.created_branch else None,
        worktrees_root=worktrees_root,
        meta=meta,
    )
