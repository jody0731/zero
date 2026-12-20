"""Cooperative command confinement and validated mount snapshots.

Confined commands hide this instance's control files after binding the
workspace. Full access keeps the host filesystem view. A write ceiling
still limits writes, independently of that view.
"""

import copy
import hashlib
import os
import shutil
import subprocess
import tempfile
import threading
import weakref
from dataclasses import dataclass
from pathlib import Path

import paths
from components.model.servers import ModelServerError, key_envs
from operating_system.contracts import (
    MountPlan, SandboxError, ShellCommand, SpawnSpec, Worktree, WORKTREE_ADMIN_PROTECTED,
)
import operating_system
from operating_system.display import POINTERS

# The network as the line says it: none, each command in a network of its
# own, so a server a job runs is out of another command's reach
NO_NETWORK = (
    "there is no network, and each command has a loopback of its own, so a "
    "server one command starts can't be reached from another"
)
HOST_NETWORK = "commands share the host network, including localhost and LAN"
# How long the scratch folder lasts, as the line says it: the server keeps it
# while it runs (Scratch)
LASTS = (
    "the scratch folder is kept until ZERO restarts, and a new, empty one "
    "takes its place then"
)
# Facts a model read wrongly without: a `ps` that showed no job read as the
# job gone, a `cat` of SOUL.md that came back empty as the files empty
OWN_PROCESSES = (
    "each command sees only its own processes, so ps there shows neither a "
    "job nor another command (the job tool shows the jobs)"
)
HIDDEN_HOME = (
    f"ZERO's own folder ({{home}}), including SOUL.md, the user's ZERO.md and {paths.SYSTEM_PROMPTS_FOLDER}, "
    "is hidden. Its files read as missing there. The opening includes the active instructions."
)
# Beside HIDDEN_HOME, where ZERO's own skills folder is shown again
SKILLS_SHOWN = (
    "; its skills folder ({skills}) is shown again, read-only, so a skill "
    "there is read and its scripts run as anywhere else"
)
# Beside HIDDEN_HOME, where this session's attachments folder is shown again
ATTACHMENTS_SHOWN = (
    "; this session's attachments folder ({attachments}) is shown again, "
    "read-only"
)
# What the sandbox's walls look like in a command's output
FILESYSTEM_WALL_MARKS = ("Read-only file system",)
NETWORK_WALL_MARKS = (
    "Network is unreachable",
    "Could not resolve host",
    "Temporary failure in name resolution",
)
# The argument a tool takes to run one call outside the sandbox, declared
# here and offered by the shell and the file tools under this name
OUTSIDE_ARGUMENT = "outside_sandbox"
# What a call's result gets when it met a wall, and when it asked to leave
# where nothing can (the shell's and the file tools')
WALL = "(This ran in the sandbox: {walls}.)"
NETWORK_WALL = "(This command ran with no network.)"
NOT_OUTSIDE = (
    f"({OUTSIDE_ARGUMENT} isn't available in this session, so it ran in the "
    "sandbox.)"
)
# The fact shown to the user and the consent check when a call asks to leave.
OUTSIDE = "It runs outside the sandbox, with the user's permissions and the network."


def offline_access():
    caps = operating_system.probe().sandbox
    if problem := caps.unavailable("full", "off"):
        return problem
    limits = " and no sudo or setuid privileges" if caps.engine == "bwrap" else ""
    return f"Commands run in {caps.engine} with no network{limits}."


def outside_crossing(args, context=None):
    """What a call that asks to run outside the sandbox crosses (the
    `outside_sandbox` the shell and the file tools offer), or None: the
    tools' `crossing` (core/tools.py)."""
    if args.get(OUTSIDE_ARGUMENT) is not True:
        return None
    outside = (context or {}).get("outside")
    if outside is None and context is not None:
        fact = "This session does not allow commands to leave its sandbox."
    else:
        fact = OUTSIDE
        if outside is not None and not outside.allow_network:
            fact = "It runs with the user's filesystem permissions. " + offline_access()
    return {"rule": OUTSIDE_ARGUMENT, "fact": fact, "why": args.get("reason")}


def private_folders(control=None):
    """Preserve both the configured names and their bound targets."""
    return list(dict.fromkeys(
        folder for path in control or paths.Paths().control
        for folder in (path, Path(os.path.realpath(path)))
    ))


@dataclass(frozen=True, slots=True)
class AdmittedWorkspace:
    path: Path
    identity: tuple[int, int] | None = None
    root: Path | None = None
    root_identity: tuple[int, int] | None = None


def _is_git_worktree_fd(fd):
    try:
        paths.read_bounded_inside(fd, ".git/HEAD", 0)
        return True
    except (OSError, ValueError):
        pointer = b"gitdir: "
        try:
            prefix, _ = paths.read_bounded_inside(fd, ".git", len(pointer))
            return prefix == pointer
        except (OSError, ValueError):
            return False


def _pin_project_root(workspace, identity):
    if workspace == workspace.parent:
        return None, None
    for folder in (workspace, *workspace.parents):
        if folder == folder.parent:
            break
        try:
            with paths.open_directory_inside(folder.anchor, folder.relative_to(folder.anchor)) as fd:
                if _is_git_worktree_fd(fd):
                    info = operating_system.files.fstat(fd)
                    return folder, (info.st_dev, info.st_ino)
        except (OSError, ValueError):
            continue
    return workspace, identity


def admit_workspace(workspace, *, confinement=None):
    """Verify and pin workspace and project-root identities from opened descriptors."""
    path = Path(workspace)
    if confinement is not None:
        if confinement == "workspace-only" and path == path.parent:
            raise ValueError("The confined workspace is unavailable.")
        try:
            if not path.is_absolute():
                raise ValueError("The confined workspace is unavailable.")
            identity = operating_system.directory_identity(path)
        except (OSError, ValueError):
            raise ValueError("The confined workspace is unavailable.") from None
        root, root_identity = _pin_project_root(path, identity)
        return AdmittedWorkspace(path, identity, root, root_identity)
    try:
        resolved = path.resolve()
    except OSError:
        return AdmittedWorkspace(path)
    try:
        identity = operating_system.directory_identity(resolved)
    except (OSError, ValueError):
        identity = None
    root, root_identity = _pin_project_root(resolved, identity)
    return AdmittedWorkspace(resolved, identity, root, root_identity)


# The start of a scratch folder's name
SCRATCH_PREFIX = "agent-tmp-"


def scratch_prefix(home):
    """The start of the name of each scratch folder a server on `home` makes:
    the home's mark after SCRATCH_PREFIX, so the next server on that home
    finds what one killed before it could remove them left (service.py)."""
    whole = os.path.normpath(os.path.abspath(home))
    return f"{SCRATCH_PREFIX}{hashlib.sha256(whole.encode()).hexdigest()[:8]}-"


def scratch_left(home):
    """The scratch folders with `home`'s mark in the temp folder, none
    followed through a link."""
    top = Path(tempfile.gettempdir())
    return sorted(path for path in top.glob(scratch_prefix(home) + "*")
                  if path.is_dir() and not path.is_symlink())


class Scratch:
    """A session's scratch folder, its $TMPDIR: a real folder, made on first
    use, removed when the last one holding it lets it go. The server keeps
    each session's while it runs, so a session built again (a switch of mode,
    model or workspace) finds its files; its names start with the server's
    home's mark (scratch_prefix)."""

    def __init__(self, prefix=SCRATCH_PREFIX):
        self.prefix = prefix
        self.made = None
        self.lock = threading.Lock()

    def path(self):
        with self.lock:
            if self.made is None:
                self.made = operating_system.make_scratch(self.prefix)
                weakref.finalize(self, shutil.rmtree, self.made, True)
            return self.made


def _validate_managed_worktree(managed_worktree, *, control, private):
    """Verify and pin a managed linked Git worktree via the shared `paths` verifier."""
    if managed_worktree is None:
        return None
    wt_path, wt_identity, admin_dir, admin_identity, common_dir, common_identity = (
        paths.verify_managed_worktree(managed_worktree, worktrees_root=paths.worktrees_folder(control.home))
    )
    custody = control.custody.resolve()
    for target in (wt_path, admin_dir, common_dir):
        if (
            custody == target
            or custody.is_relative_to(target)
            or target.is_relative_to(custody)
        ):
            raise ValueError("Managed worktree cannot overlap ZERO's custody directory.")
    for folder in private:
        real_folder = Path(os.path.realpath(folder))
        for hidden in (folder, real_folder):
            if common_dir == hidden or common_dir.is_relative_to(hidden) or hidden.is_relative_to(common_dir):
                raise ValueError("Managed worktree common Git directory cannot overlap ZERO's private folders.")
    return Worktree(
        path=wt_path,
        identity=wt_identity,
        admin_dir=admin_dir,
        admin_identity=admin_identity,
        common_dir=common_dir,
        common_identity=common_identity,
    )


def _validate_writable_paths(
    writable_paths, *, private, allowed_worktree=None,
):
    """Validate and pin explicit writable directories before sandbox setup."""
    if writable_paths is None:
        return None, {}
    if isinstance(writable_paths, (str, bytes)) or not isinstance(writable_paths, (list, tuple)):
        raise ValueError("writable_paths must be a sequence of absolute directory paths.")
    forbidden_roots = list(private)
    allowed_wt = (
        Path(os.path.normpath(str(allowed_worktree)))
        if allowed_worktree is not None
        else None
    )
    pinned = {}
    ordered = []
    for raw in writable_paths:
        if not isinstance(raw, (str, Path)) or not str(raw).strip():
            raise ValueError("Each writable path must be a non-empty path.")
        candidate = Path(raw)
        if not candidate.is_absolute():
            raise ValueError(f"Writable path must be absolute: {raw!r}.")
        if ".." in candidate.parts:
            raise ValueError(f"Writable path must not contain '..': {raw!r}.")
        clean = Path(os.path.normpath(str(candidate)))
        if clean == clean.parent:
            raise ValueError("Writable path cannot be filesystem root '/'.")
        for forbidden in forbidden_roots:
            if clean == forbidden or clean.is_relative_to(forbidden):
                if (
                    allowed_wt is not None
                    and (clean == allowed_wt or clean.is_relative_to(allowed_wt))
                    and allowed_wt != forbidden
                    and allowed_wt.is_relative_to(forbidden)
                ):
                    continue
                raise ValueError(f"Writable path is inside a protected folder: {raw!r}.")
        try:
            identity = operating_system.directory_identity(clean)
        except (OSError, ValueError):
            raise ValueError(
                f"Writable path must be an existing real directory without symlinks: {raw!r}."
            ) from None
        if clean not in pinned:
            pinned[clean] = identity
            ordered.append(clean)
    return tuple(ordered), pinned


class Sandbox:
    sandboxed = True

    def __init__(self, workspace, read_only=False, private=(),
                 scratch=None, shown=(), own_skills=None,
                 no_changes=False, own_attachments=None, workspace_only=False,
                 file_tools_can_write=False, requires_existing_workspace=False,
                 workspace_identity=None, writable_paths=None,
                 managed_worktree=None, *,
                 allow_network=False, control_paths=None, host_access=False):
        self.requires_existing_workspace = requires_existing_workspace or workspace_only
        self.workspace_identity = workspace_identity
        root = Path(workspace)
        self.workspace = (
            root
            if (self.requires_existing_workspace or workspace_identity is not None)
            else root.resolve()
        )
        self.control_paths = control_paths or paths.Paths().control
        self.host_access = host_access or not self.sandboxed
        self.private = list(dict.fromkeys((*private_folders(self.control_paths), *map(Path, private))))
        self.agent_workspace = None
        self.readable_checkouts = ()
        self.custody = self.control_paths.custody.resolve()
        self.primary_worktree = _validate_managed_worktree(
            managed_worktree, control=self.control_paths, private=self.private,
        )
        self.managed_worktrees = (self.primary_worktree,) if self.primary_worktree else ()
        # Folders inside a hidden one shown again, read-only, at their own
        # path: the session's results folder (a callable each, as a new
        # session's log is named late)
        self.shown = list(shown)
        # ZERO's own skills folder, among those shown, which the environment
        # line names: its skills' scripts run in here (None: none shown)
        self.own_skills = own_skills
        # This session's read-only attachments folder, among those shown
        self.own_attachments = own_attachments
        # Explicit writable directory list (None: workspace default; (): read-only).
        self.writable_paths, self.writable_path_identities = _validate_writable_paths(
            writable_paths,
            private=() if self.host_access else self.private,
            allowed_worktree=(
                self.primary_worktree.path if self.primary_worktree is not None else None
            ),
        )
        if self.primary_worktree is not None and self.writable_paths is not None:
            wt_root = self.primary_worktree.path
            for candidate in self.writable_paths:
                if candidate != wt_root and not candidate.is_relative_to(wt_root):
                    raise ValueError(
                        f"Writable path must stay inside managed worktree ({wt_root}): {candidate}."
                    )
        # readOnly, or a workspace of / (when not overridden by explicit writable_paths)
        self.no_changes = no_changes
        self.workspace_only = workspace_only
        self.allow_network = allow_network and not (no_changes or workspace_only)
        self.file_tools_can_write = file_tools_can_write
        self.read_only = (
            no_changes
            or read_only
            or (self.writable_paths is None and self.workspace == self.workspace.parent)
            or (self.writable_paths is not None and len(self.writable_paths) == 0)
        )
        # The session's scratch folder, or one of this box's own
        self.scratch = scratch or Scratch()
        self.tmp = None

    def verified_checkout(self, item):
        return _validate_managed_worktree(item, control=self.control_paths, private=self.private)

    def own_checkouts(self, metadata):
        """Mount only independently verified checkouts. The session's workspace stays fixed."""
        base = (self.primary_worktree,) if self.primary_worktree else ()
        self.managed_worktrees = base + tuple(self.verified_checkout(item) for item in metadata)

    def check_publication(self, folder, *, project=False):
        """Check a server-side file write against the same pinned roots as command execution."""
        try:
            self.check_identities()
        except SandboxError as error:
            raise ValueError(str(error)) from None
        if self.writable_paths is not None and not any(folder.is_relative_to(p) for p in self.writable_paths):
            raise ValueError("The destination is outside the writable directories.")
        if project:
            if not folder.is_relative_to(self.workspace) or self.workspace == self.workspace.parent:
                raise ValueError("A project save needs a workspace.")
            home, run, custody = (path.resolve() for path in self.control_paths)
            checkout = self.primary_worktree and folder.is_relative_to(self.primary_worktree.path)
            dedicated = self.agent_workspace and Path(self.agent_workspace) == self.workspace
            if (folder.is_relative_to(run) or folder.is_relative_to(custody)
                    or (folder.is_relative_to(home) and not (checkout or dedicated))):
                raise ValueError("The project destination overlaps this instance’s control files.")

    def check_identities(self):
        if self.workspace_identity is not None:
            try:
                current_identity = operating_system.directory_identity(self.workspace)
            except (OSError, ValueError):
                raise SandboxError("The workspace directory changed after admission.") from None
            if current_identity != self.workspace_identity:
                raise SandboxError("The workspace directory changed after admission.")
        for path, expected_identity in self.writable_path_identities.items():
            try:
                current_identity = operating_system.directory_identity(path)
            except (OSError, ValueError):
                raise SandboxError("A writable directory changed after admission.") from None
            if current_identity != expected_identity:
                raise SandboxError("A writable directory changed after admission.")
        for wt in self.managed_worktrees:
            try:
                paths.verify_managed_worktree({
                    "path": str(wt.path),
                    "admin_dir": str(wt.admin_dir),
                    "common_dir": str(wt.common_dir),
                    "path_identity": list(wt.identity),
                    "admin_identity": list(wt.admin_identity),
                    "common_identity": list(wt.common_identity),
                }, worktrees_root=paths.worktrees_folder(self.control_paths.home))
            except (OSError, ValueError):
                raise SandboxError(
                    "The managed worktree directory changed after admission."
                ) from None

    def mount_plan(self, *, mode=None, network=None, work_dir=None, runtime_paths=(), inputs=(),
                   reader_file=None):
        """Freeze all visibility and path decisions before crossing the OS boundary."""
        isolate = not self.host_access or self.no_changes or mode == "readOnly" or work_dir is not None
        if mode is None:
            mode = "readOnly" if self.read_only else "workspace"
            if not self.sandboxed:
                mode = "full"
        network = network or ("on" if self.allow_network else "off")
        if mode not in {"workspace", "readOnly", "full"} or network not in {"on", "off"}:
            raise SandboxError("Unknown command confinement.")
        full = mode == "full"
        read_only = mode == "readOnly"
        self.check_identities()
        if self.requires_existing_workspace:
            if not self.workspace.is_dir() or self.workspace.resolve() != self.workspace:
                raise SandboxError("The confined workspace is unavailable.")
        else:
            self.workspace.mkdir(parents=True, exist_ok=True)
        if full:
            return MountPlan(
                self.workspace, None, None, (), (), (), network,
                workspace_identity=self.workspace_identity, host_reads=True,
            )
        covered_before = tuple(path for path in self.covered_folders() if path.exists())
        roots = self.private_paths() if isolate else ()
        custody_paths = (self.custody,) if isolate else ()
        always_hidden = (self.control_paths.run.resolve(), self.custody) if isolate else ()
        shown = tuple(self._resolved_shown(roots, always_hidden)) if isolate else ()
        if any(
            path.is_relative_to(hidden)
            for wt in self.managed_worktrees
            for path in (wt.path, wt.common_dir, wt.admin_dir)
            for hidden in always_hidden
        ):
            raise SandboxError("A managed worktree overlaps an instance control folder.")

        agent = self.agent_workspace is not None and Path(self.agent_workspace) == self.workspace
        if agent:
            base = self.control_paths.home.resolve() / "workspaces"
            if self.workspace.parent != base or base.is_symlink() or self.workspace_identity is None:
                raise SandboxError("The reserved agent directory changed.")
        checkouts = tuple(_validate_managed_worktree(
            metadata, control=self.control_paths, private=self.private,
        ).path for metadata in self.readable_checkouts)
        if read_only:
            writable = ()
        elif self.writable_paths is not None:
            writable = tuple(self.writable_paths)
        else:
            writable = (self.workspace,) if self.workspace != self.workspace.parent else ()
        primary = self.primary_worktree
        if primary and any(not path.is_relative_to(primary.path) for path in writable):
            raise SandboxError("Workspace must stay inside this session's managed worktree.")
        if writable and self.writable_paths is None:
            writable += tuple(wt.path for wt in self.managed_worktrees if wt != primary)
        protected = tuple(
            path for wt in self.managed_worktrees
            if any(root.is_relative_to(wt.path) for root in writable)
            for path in (wt.path / ".git", *(wt.admin_dir / name for name in WORKTREE_ADMIN_PROTECTED))
        )
        if any(path.is_symlink() for path in protected):
            raise SandboxError("A managed worktree pointer cannot be a symbolic link.")
        readable = tuple(target for _, target in shown) + checkouts
        if agent:
            readable += (self.workspace,)
        readable += tuple(dict.fromkeys(
            path for wt in self.managed_worktrees for path in (wt.path, wt.common_dir, wt.admin_dir)
        ))
        return MountPlan(
            workspace=self.workspace, scratch=Path(self.private_tmp()),
            writable=writable, hidden=roots, readable=readable, protected=protected,
            network=network, workspace_identity=self.workspace_identity,
            worktrees=self.managed_worktrees,
            early_covers=covered_before, custody=custody_paths, shown=shown, checkouts=checkouts,
            runtime=tuple(map(Path, runtime_paths)), inputs=tuple((Path(a), Path(b)) for a, b in inputs),
            reader=Path(work_dir).resolve() if work_dir is not None else None,
            reader_file=reader_file,
            host_reads=not isolate, explicit=self.writable_paths is not None, agent_workspace=agent,
            workspace_only=self.workspace_only, no_changes=self.no_changes,
        )

    def prepare(self, argv, *, env=None, cwd=None, stdin=None, stdout=None, stderr=None,
                plan=None, extra_readable=(), session=True, display_folders=(),
                cpu_seconds=None, memory_bytes=None, file_bytes=None):
        if env is None:
            env = self.env()
        script = None
        if isinstance(argv, ShellCommand):
            argv, script = argv.argv, argv.script
        return SpawnSpec(
            tuple(map(str, argv)), plan or self.mount_plan(), tuple(env.items()),
            stdin, stdout, stderr, Path(cwd or self.workspace).absolute(), tuple(extra_readable), session,
            tuple(display_folders), cpu_seconds, memory_bytes, file_bytes, script,
        )

    def spawn(self, spec):
        return operating_system.Sandbox().spawn(spec)

    def run(self, argv, *, input=None, text=False, timeout=None, **options):
        spec = self.prepare(
            argv, stdin=subprocess.DEVNULL if input is None else subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, **options,
        )
        return self.run_prepared(spec, input=input, text=text, timeout=timeout)

    def run_prepared(self, spec, *, input=None, text=False, timeout=None):
        from operating_system.capture import collect
        proc = self.spawn(spec)
        return collect(proc, spec, input=input, text=text, timeout=timeout)

    def for_command(self, mode=None, network=None):
        """Narrow a single invocation without changing any grant on this session."""
        if mode not in (None, "workspace", "readOnly") or network not in (None, "off"):
            raise SandboxError("A command can narrow filesystem access or turn networking off.")
        if mode == "workspace" and self.read_only:
            raise SandboxError("The session is read-only.")
        box = copy.copy(self)
        if mode:
            box.sandboxed = True
            box.host_access = False
            box.read_only = box.read_only or mode == "readOnly"
            if self.host_access and box.writable_paths is not None:
                box.writable_paths = tuple(
                    path if path.is_relative_to(self.workspace) else self.workspace
                    for path in box.writable_paths
                    if path.is_relative_to(self.workspace) or self.workspace.is_relative_to(path)
                )
                box.read_only |= not box.writable_paths
        if network == "off":
            box.allow_network = False
        effective = "readOnly" if box.read_only else "workspace"
        problem = operating_system.probe().sandbox.unavailable(
            effective if box.sandboxed else "full", "on" if box.allow_network else "off",
        )
        if problem:
            raise SandboxError(problem)
        return box

    def without_changes(self):
        """This box's visibility, with no writable mounts or connections."""
        if type(self).spawn is not Sandbox.spawn or not self.sandboxed:
            return None
        box = copy.copy(self)
        box.no_changes = box.read_only = True
        box.allow_network = False
        box.workspace_only = False
        box.writable_paths = ()
        box.writable_path_identities = {}
        return box

    def covered_folders(self):
        """Folders covered with empty ones before the workspace is mounted,
        so a workspace inside one stays visible: none here; the evals' exam
        room names its own (dev/evalkit/exam.py)."""
        return []

    def private_paths(self):
        return tuple(dict.fromkeys(Path(os.path.realpath(path)) for path in self.private))

    def _resolved_shown(self, roots, always_hidden):
        home = self.control_paths.home
        resolved_home = home.resolve()
        entries = []
        for folder in self.shown:
            path = str(folder() if callable(folder) else folder)
            target = Path(os.path.realpath(path))
            if target in roots or any(target.is_relative_to(root) for root in always_hidden):
                continue
            # The home itself may have a canonical prefix such as /private/var.
            # A link below it must not redirect a share into private state.
            if target.is_relative_to(resolved_home):
                relative = target.relative_to(resolved_home)
                if Path(path) not in (target, home / relative):
                    continue
                path = str(target)
            entries.append((path, target))
        return entries

    def private_tmp(self):
        """This session's scratch folder, its $TMPDIR, at the same path in
        the sandbox and out."""
        if self.tmp is None:
            self.tmp = self.scratch.path()
        return self.tmp

    def env(self):
        """The command's environment, minus pointers to the hidden sockets and
        the harness's own keys."""
        env = harness_free_env()
        for name in POINTERS:
            env.pop(name, None)
        env.update(dict.fromkeys(("TMPDIR", "TEMP", "TMP"), self.private_tmp()))
        return env

    def walls(self):
        """What this sandbox stops, in the words the model reads."""
        if self.no_changes:
            return "nothing is writable, and there is no network or connections"
        if self.workspace_only:
            if self.writable_paths is not None:
                if not self.writable_paths:
                    return "nothing is writable, and there is no network or connections"
                joined = ", ".join(str(p) for p in self.writable_paths)
                verb = "is" if len(self.writable_paths) == 1 else "are"
                return f"only {joined} {verb} writable, and there is no network or connections"
            return "only the workspace is writable, and there is no network or connections"
        if self.read_only:
            writes = "nothing is writable but $TMPDIR"
        elif self.writable_paths is not None:
            joined = ", ".join(str(p) for p in self.writable_paths)
            writes = f"nothing outside {joined} and $TMPDIR is writable"
        else:
            writes = "nothing outside the workspace and $TMPDIR is writable"
        return writes if self.allow_network else f"{writes}, and there is no network"

    def environment_line(self):
        """What the session's environment says of this box (the prompt)."""
        tmp = self.private_tmp()
        caps = operating_system.probe().sandbox
        namespaced = caps.engine == "bwrap"
        system = "The system is read-only" + (", /tmp included" if namespaced else "")
        hidden = []
        if not self.host_access:
            shown = (SKILLS_SHOWN.format(skills=self.own_skills)
                     if self.own_skills is not None else "")
            if self.own_attachments is not None:
                shown += ATTACHMENTS_SHOWN.format(
                    attachments=self.own_attachments,
                )
            folder = (HIDDEN_HOME.format(home=self.private[0]) if namespaced else
                      f"instance files in {self.private[0]} are inaccessible to commands")
            hidden = [folder + shown]
        boundary = OWN_PROCESSES if namespaced else f"commands run under {caps.engine}"
        seen = "; ".join([boundary, *hidden])
        offline = NO_NETWORK if namespaced else "network access is off"
        network = HOST_NETWORK if self.allow_network else offline
        if self.no_changes:
            writes = "File tools can write inside the workspace." if self.file_tools_can_write else ""
            if self.file_tools_can_write and self.writable_paths is not None:
                if self.writable_paths:
                    joined = ", ".join(str(p) for p in self.writable_paths)
                    writes = f"File tools can write inside {joined}."
                else:
                    writes = ""
            return " ".join(part for part in (
                f"sandbox: on. {system}. Shell commands have read-only access to $TMPDIR ({tmp}).",
                writes,
                f"Local tools have no network or socket access. {seen}",
            ) if part)
        if self.workspace_only:
            if self.writable_paths is not None:
                if self.writable_paths:
                    joined = ", ".join(str(p) for p in self.writable_paths)
                    target = f"Writable paths: {joined}."
                else:
                    target = "No path is writable."
                return (
                    f"sandbox: on. {target} The system and $TMPDIR "
                    f"are read-only. Local tools have no network or socket access. {seen}"
                )
            return (
                "sandbox: on. The workspace is writable. The system and $TMPDIR "
                f"are read-only. Local tools have no network or socket access. {seen}"
            )
        if self.read_only:
            return (
                f"sandbox: on, read-only. {system}; "
                f"only this session's scratch folder, $TMPDIR ({tmp}), is "
                f"writable; {LASTS}; {seen}; {network}"
            )
        if self.primary_worktree is not None:
            wt = self.primary_worktree.path
            admin = self.primary_worktree.admin_dir
            if (self.writable_paths is None and self.workspace == wt) or self.writable_paths == (wt,):
                return (
                    f"sandbox: on. {system}; only this "
                    f"session's managed Git worktree ({wt}), its Git worktree admin "
                    f"folder ({admin}), and this session's scratch folder, $TMPDIR "
                    f"({tmp}), are writable; {LASTS}; the worktree index is writable "
                    "while the main checkout, sibling worktrees, and shared Git "
                    "objects, refs, hooks, and config (.git/objects, .git/refs, "
                    f".git/hooks, .git/config) are read-only; {seen}; {network}"
                )
            targets = (
                self.writable_paths
                if self.writable_paths is not None
                else (self.workspace,)
            )
            joined = ", ".join(str(p) for p in targets)
            return (
                f"sandbox: on. {system}; only {joined}, "
                f"its Git worktree admin folder ({admin}), and this session's scratch "
                f"folder, $TMPDIR ({tmp}), are writable; {LASTS}; the worktree index "
                "is writable while the main checkout, sibling worktrees, and shared "
                "Git objects, refs, hooks, and config (.git/objects, .git/refs, "
                f".git/hooks, .git/config) are read-only; {seen}; {network}"
            )
        target = ", ".join(map(str, self.writable_paths)) if self.writable_paths else "the workspace"
        return (
            f"sandbox: on. {system}; only {target} and this session's scratch folder, "
            f"$TMPDIR ({tmp}), are writable; {LASTS}; {seen}; {network}"
        )


class Unsandboxed(Sandbox):
    """Use the host filesystem with independent network isolation."""

    sandboxed = False

    def __init__(self, workspace, *, allow_network=True, **options):
        super().__init__(workspace, allow_network=allow_network, **options)

    def env(self):
        if self.sandboxed:
            return super().env()
        env = harness_free_env()
        env.update(dict.fromkeys(("TMPDIR", "TEMP", "TMP"), self.private_tmp()))
        return env

    def environment_line(self):
        network = HOST_NETWORK.capitalize() + "." if self.allow_network else offline_access()
        return (
            "filesystem sandbox: off. Commands have the user's filesystem permissions. "
            f"{network}"
        )


class Outside(Unsandboxed):
    """One call with the user's filesystem permissions and session scratch."""

    def __init__(self, workspace, sandbox=None, *, allow_network=True):
        super().__init__(
            workspace, allow_network=allow_network,
            control_paths=sandbox.control_paths if sandbox is not None else None,
        )
        self.sandbox = sandbox
        if sandbox is not None:
            self.primary_worktree = sandbox.primary_worktree
            self.managed_worktrees = sandbox.managed_worktrees
            self.shown = sandbox.shown
            self.scratch = sandbox.scratch
            self.private = sandbox.private


def harness_free_env():
    """This process's environment without the harness's API keys: whatever a
    command can print ends up with the model and in the trajectory. Every
    server's key variable, the user's servers' too; when models.toml can't
    be read, no command runs (a variable it names can't be known)."""
    try:
        names = key_envs()
    except ModelServerError as e:
        raise SandboxError(f"no command runs until this is fixed: {e}") from e
    env = dict(os.environ)
    for name in names:
        env.pop(name, None)
    return env
