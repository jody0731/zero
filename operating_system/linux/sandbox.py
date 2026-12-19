"""Compile a validated mount snapshot and launch bubblewrap in its own session."""

from functools import lru_cache
import os
from pathlib import Path
import shutil
import subprocess
import sys

from operating_system.contracts import SandboxError, SpawnSpec
from operating_system.linux import no_changes, profile, worktree_config
from operating_system.posix_limits import worker_command


NO_CHANGES_RUNNER = Path(no_changes.__file__).resolve()
# Its own user, process, IPC and host-name namespaces and no capabilities.
# The offline form also has its own network namespace.
UNSHARE_NET = "--unshare-net"
ISOLATION = [
    "--unshare-user", "--unshare-pid", "--unshare-ipc", "--unshare-uts",
    UNSHARE_NET, "--cap-drop", "ALL", "--new-session", "--die-with-parent",
]
# Authorized host commands keep host PIDs and the server's subreaper ancestry.
FULL_ISOLATION = ("--unshare-user", "--die-with-parent")
FULL_MOUNTS = ("--dev-bind", "/", "/")
START_TIMEOUT_SECONDS = 5


def require_bwrap():
    bwrap = shutil.which("bwrap")
    if not bwrap:
        raise SandboxError("bwrap is not installed, so nothing can run")
    return bwrap


@lru_cache(maxsize=1)
def check_full_wrapper(bwrap, allow_network):
    """Check the wrapper before any command can be handed off to a job."""
    try:
        result = subprocess.run(
            [bwrap, *FULL_ISOLATION, *([] if allow_network else [UNSHARE_NET]),
             *FULL_MOUNTS,
             "--chdir", "/", "--", "/bin/true"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True,
            timeout=START_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise SandboxError(f"bwrap could not start: {error}") from None
    if result.returncode:
        message = result.stderr.strip() or f"exit code {result.returncode}"
        raise SandboxError(f"The command wrapper could not start: {message}")


def existing_covers(roots):
    """Keep only outermost existing covers at this mount level."""
    return [
        (path, "folder" if path.is_dir() else "file")
        for path in roots
        if os.path.lexists(path) and not any(parent in roots for parent in path.parents)
    ]


def restored_covers(directory, roots, custody_paths, *, writable):
    """Reapply covers beneath a directory brought back by a later bind."""
    nested = {path for path in roots if directory in path.parents}
    args = missing_custody_covers(
        (path, writable, None) for path in custody_paths
        if directory in path.parents and not os.path.lexists(path)
        and not any(parent in nested for parent in path.parents)
    )
    for path, kind in existing_covers(sorted(nested)):
        args += cover_mount(path, kind)
    return args


def cover_mount(path, kind):
    if kind == "folder":
        return ["--tmpfs", str(path)]
    return ["--ro-bind", "/dev/null", str(path)]


def _path_is_covered(path, args):
    """Whether prior bwrap mounts leave `path` behind an empty tmpfs cover."""
    target = Path(path)
    covered = False
    index = 0
    total = len(args)
    while index < total:
        flag = args[index]
        if flag == "--tmpfs" and index + 1 < total:
            if target.is_relative_to(Path(args[index + 1])):
                covered = True
            index += 2
        elif flag in ("--bind", "--ro-bind", "--ro-bind-try") and index + 2 < total:
            source, dest = args[index + 1], Path(args[index + 2])
            if source != "/dev/null" and dest != Path("/") and target.is_relative_to(dest):
                covered = False
            index += 3
        elif flag == "--tmp-overlay" and index + 1 < total:
            if target.is_relative_to(Path(args[index + 1])):
                covered = False
            index += 2
        else:
            index += 1
    return covered


def _existing_ancestor(path):
    """Deepest existing directory above a path that does not exist yet."""
    for parent in path.parents:
        if parent.is_dir():
            return parent
    return None


def missing_custody_covers(missing):
    """Group missing children on each read-only parent so a later overlay
    cannot restore a sibling. Apply outer overlays before their children.
    """
    overlays = {}
    writable_targets = []
    for target, writable, planned_folder in missing:
        if writable:
            writable_targets.append(target)
            continue
        existing = _existing_ancestor(target)
        if planned_folder is not None and (existing is None or not existing.is_relative_to(planned_folder)):
            existing = planned_folder
        if existing is None or existing == Path("/"):
            raise SandboxError("Cannot cover a missing custody directory at the filesystem root.")
        overlays.setdefault(existing, []).append(target)
    if overlays:
        profile.require_overlay(require_bwrap())
    args = []
    for parent in sorted(overlays, key=lambda path: len(path.parts)):
        args += ["--overlay-src", str(parent), "--tmp-overlay", str(parent)]
        for target in overlays[parent]:
            args += ["--tmpfs", str(target)]
        args += ["--remount-ro", str(parent)]
    for target in writable_targets:
        args += ["--perms", "0700", "--dir", str(target), "--tmpfs", str(target)]
    return args


def shown_again(entries, roots, custody_paths, *, prior_args):
    """Restore session files read-only and cover any nested harness data."""
    args = []
    for path, target in entries:
        nested = restored_covers(target, roots, custody_paths, writable=False)
        if not nested:
            args += ["--ro-bind-try", path, path]
            continue
        if not target.is_dir():
            continue
        actual = str(target)
        args += ["--ro-bind-try", actual, actual, *nested]
        if Path(path) != target and _path_is_covered(path, [*prior_args, *args]):
            args += ["--symlink", actual, path]
    return args


def display_mounts(spec):
    """A virtual launch selects its own sockets independently of filesystem mode."""
    args = []
    for folder in spec.display_folders:
        args += ["--tmpfs", str(folder)]
    for path in spec.extra_readable:
        args += ["--ro-bind", str(path), str(path)]
    return args


def command(spec: SpawnSpec):
    plan = spec.plan
    bwrap = require_bwrap()
    allow_network = plan.network == "on"
    if plan.writable is None:
        check_full_wrapper(bwrap, allow_network)
        return [bwrap, *FULL_ISOLATION, *([] if allow_network else [UNSHARE_NET]),
                *FULL_MOUNTS, *display_mounts(spec), "--chdir", str(plan.workspace),
                "--", *worker_command(spec)]
    work_dir, inputs = plan.reader, plan.inputs
    isolated_reader = work_dir is not None
    runtime_paths = plan.runtime
    read_only = not plan.writable
    strict = plan.strict
    tmp = str(plan.scratch) if plan.scratch else None
    ws = str(plan.workspace)
    mounts = ("--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc")
    args = [bwrap, *mounts]
    covered_before = plan.early_covers
    roots = plan.hidden
    covers = existing_covers(roots)
    custody_paths = plan.custody
    shown_entries = plan.shown
    hidden_folders = (
        [path for path in covered_before if path.is_dir()]
        + [path for path, kind in covers if kind == "folder"]
    )
    wt = plan.worktree

    def _in_managed_worktree(candidate):
        return wt is not None and (
            candidate == wt.path or candidate.is_relative_to(wt.path)
        )

    ws_is_bound = plan.workspace != plan.workspace.parent
    ws_in_wt = _in_managed_worktree(plan.workspace)
    writable_roots = plan.writable
    bound_roots = tuple(dict.fromkeys((
        *((plan.workspace,) if ws_is_bound else ()),
        *((wt.path, wt.common_dir, wt.admin_dir) if wt is not None else ()),
        *writable_roots,
    )))
    # A missing custody directory needs an empty mount before a later
    # credential save. Place it on the last bind that can expose it.
    restored = [target for _, target in shown_entries if target.is_dir()]
    if tmp:
        restored.append(Path(tmp).resolve())
    if wt:
        restored.append(wt.path)
        restored.extend((wt.common_dir, wt.admin_dir))
    missing_in_bounds = []
    missing_before = []
    for custody in custody_paths:
        if os.path.lexists(custody) or any(custody.is_relative_to(path) for path in restored):
            continue
        matching = [root for root in bound_roots if custody.is_relative_to(root)]
        if matching:
            missing_in_bounds.append((custody, max(matching, key=lambda path: len(path.parts))))
        elif not any(custody.is_relative_to(folder) for folder in hidden_folders):
            missing_before.append((custody, False, None))
    args += missing_custody_covers(missing_before)
    for path in covered_before:
        args += ["--tmpfs", str(path)]
    for path in runtime_paths:
        args += ["--ro-bind-try", str(path), str(path)]
    non_wt_writable = tuple(r for r in writable_roots if not _in_managed_worktree(r))
    if ws_is_bound and not ws_in_wt and not any(
        plan.workspace.is_relative_to(root) for root in non_wt_writable
    ):
        args += ["--ro-bind", ws, ws]

    # Finish each read-only overlay before mounting writable children. An
    # overlay installed later would hide their binds.
    missing_on_workspace = []
    missing_on_children = []
    for custody, deepest_root in missing_in_bounds:
        if any(folder.is_relative_to(deepest_root) and custody.is_relative_to(folder)
               for folder in hidden_folders):
            continue
        if not any(deepest_root.is_relative_to(root) for root in writable_roots):
            missing_on_workspace.append((custody, False, None))
            continue
        missing_on_children.append((custody, True, None))
    args += missing_custody_covers(missing_on_workspace)
    for root in non_wt_writable:
        args += ["--bind", str(root), str(root)]
    args += missing_custody_covers(missing_on_children)
    # Broad workspace binds precede all covers. Restore only the verified worktree.
    for path, kind in covers:
        args += cover_mount(path, kind)
    if plan.agent_workspace and any(plan.workspace.is_relative_to(folder) for folder in hidden_folders):
        writable = not read_only and not plan.explicit
        args += ["--bind" if writable else "--ro-bind", ws, ws]
        args += restored_covers(plan.workspace, roots, custody_paths, writable=writable)
    for checkout in plan.checkouts:
        args += ["--ro-bind", str(checkout), str(checkout)]
        args += restored_covers(checkout, roots, custody_paths, writable=False)
    if wt is not None:
        args += ["--ro-bind", str(wt.common_dir), str(wt.common_dir)]
        if read_only:
            args += ["--ro-bind", str(wt.path), str(wt.path)]
            args += ["--ro-bind", str(wt.admin_dir), str(wt.admin_dir)]
        else:
            if not plan.explicit:
                if not _in_managed_worktree(plan.workspace):
                    raise SandboxError(
                        "Workspace must stay inside this session's managed worktree."
                    )
                if plan.workspace == wt.path:
                    wt_writable_roots = (wt.path,)
                    args += ["--bind", str(wt.path), str(wt.path)]
                else:
                    wt_writable_roots = (plan.workspace,)
                    args += ["--ro-bind", str(wt.path), str(wt.path)]
                    args += ["--bind", str(plan.workspace), str(plan.workspace)]
            else:
                wt_writable_roots = tuple(
                    r for r in plan.writable if _in_managed_worktree(r)
                )
                if wt.path in wt_writable_roots:
                    args += ["--bind", str(wt.path), str(wt.path)]
                else:
                    args += ["--ro-bind", str(wt.path), str(wt.path)]
                    for sub in wt_writable_roots:
                        args += ["--bind", str(sub), str(sub)]
            if wt_writable_roots:
                args += ["--bind", str(wt.admin_dir), str(wt.admin_dir)]
                for path in plan.protected:
                    args += ["--ro-bind", str(path), str(path)]
        for root in (wt.path, wt.common_dir):
            args += restored_covers(root, roots, custody_paths, writable=not read_only and root == wt.path)
    if tmp:
        writable = not (strict or isolated_reader)
        args += ["--bind" if writable else "--ro-bind", tmp, tmp]
        args += restored_covers(Path(tmp).resolve(), roots, custody_paths, writable=writable)
    args += shown_again(shown_entries, roots, custody_paths, prior_args=args)
    if isolated_reader:
        args += ["--bind", str(work_dir), str(work_dir)]
        args += restored_covers(Path(work_dir).resolve(), roots, custody_paths, writable=True)
        for source, destination in inputs:
            args += ["--ro-bind", str(source), str(destination)]
    if not strict:
        for path in dict.fromkeys(args[i + 1] for i, flag in enumerate(args) if flag == "--tmpfs"):
            if _path_is_covered(path, args):
                args += ["--remount-ro", path]
    if strict:
        # Empty covers and the private /dev are mounts too; a read-only
        # root alone does not make them read-only.
        mounts = [args[i + 1] for i, value in enumerate(args)
                  if value == "--tmpfs"]
        for path in [*mounts, "/dev/shm", "/dev/pts", "/dev", "/proc"]:
            args += ["--remount-ro", path]
        args += ["--disable-userns"]
    if isolated_reader:
        args += ["--disable-userns"]
    args += [flag for flag in ISOLATION if flag != UNSHARE_NET or not allow_network]
    args += display_mounts(spec)
    args += ["--chdir", ws, "--"]
    if strict:
        profile = ["--workspace-only"] if plan.workspace_only else []
        args = [sys.executable, "-I", "-B", str(NO_CHANGES_RUNNER), *profile, *args]
    if wt and not read_only:
        args = [sys.executable, "-I", "-B", str(worktree_config.__file__),
                str(wt.admin_dir), *map(str, wt.admin_identity), *args]
    return [*args, *worker_command(spec)]


class Sandbox:
    def spawn(self, spec: SpawnSpec):
        from operating_system import probe

        problem = probe().sandbox.unavailable(network=spec.plan.network)
        if problem:
            raise SandboxError(problem)
        return subprocess.Popen(
            command(spec), cwd=spec.cwd or spec.plan.workspace, env=dict(spec.environment),
            stdin=spec.stdin, stdout=spec.stdout, stderr=spec.stderr, close_fds=True,
            start_new_session=spec.session,
        )


# What bwrap prints before its own errors, as against the command's
BWRAP_SAYS = "bwrap: "
# The causes known from what bwrap says: words in its message → the cause
USER_NAMESPACES = (
    "user namespaces, which bwrap needs, are restricted on this machine "
    "(on Ubuntu 24.04 and later check the AppArmor profile for bwrap)"
)
CAUSES = (
    (("uid map", "new namespace", "namespace failed", "RTM_NEWADDR"),
     USER_NAMESPACES),
    (("Can't mount proc",),
     "the system won't let bwrap mount /proc, as in a container without the "
     "rights to"),
)


def namespace_failure(message):
    return any(word in message for words, cause in CAUSES if cause == USER_NAMESPACES
               for word in words)


def cause_of(message):
    """bwrap's message, with its known cause after it."""
    message = message.removeprefix(BWRAP_SAYS).strip()
    for words, cause in CAUSES:
        if any(word in message for word in words):
            return f"bwrap says {message!r}: {cause}"
    return f"bwrap says {message!r}"


def failed_to_start(exit_code, output_head):
    """Whether a wrapped command's result is bwrap's own failure to start
    it, not the command's: bwrap's exit code 1 and its message first."""
    return exit_code == 1 and output_head.startswith(BWRAP_SAYS)
