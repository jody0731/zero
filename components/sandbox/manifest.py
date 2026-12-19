"""Component manifest for sandbox."""

import os
from pathlib import Path

from core.components import ComponentManifest, Diagnostic, ServiceBuild, SessionBuild
from confinement import minimal_directories
from components.sandbox import check as sandbox_check
from components.sandbox.sandbox import (
    Outside,
    Sandbox,
    Scratch,
    Unsandboxed,
    admit_workspace,
    scratch_prefix,
)
from components.sandbox.service import SandboxService

SANDBOX_NEED = "The sandbox runs a command"


def make_scratch(home):
    """Create a session scratch folder marked with the server's home."""
    return Scratch(scratch_prefix(home))


def _intersect_with_workspace(writable_paths, workspace):
    """Clip explicit writable directories to those inside `workspace`."""
    ws = Path(workspace)
    if ws == ws.parent or isinstance(writable_paths, (str, bytes)):
        return ()
    if not isinstance(writable_paths, (list, tuple)):
        return ()
    matched = []
    for raw in writable_paths:
        if not isinstance(raw, (str, Path)) or not str(raw).strip():
            continue
        cand = Path(raw)
        if not cand.is_absolute() or ".." in cand.parts:
            continue
        clean = Path(os.path.normpath(str(cand)))
        if clean == clean.parent:
            continue
        if clean == ws or clean.is_relative_to(ws):
            matched.append(clean)
        elif ws.is_relative_to(clean):
            matched.append(ws)
    return minimal_directories(matched)


def prepare_session(build: SessionBuild):
    spec = build.state.get("runs_as_spec")
    sandbox_kind = spec.sandbox if spec is not None else "workspace"
    allow_network = build.network == "on"
    control = build.options.get("control_paths")
    box = build.options.get("box")
    scratch = build.options.get("scratch")
    workspace_writes = build.options.get("workspace_writes", True)
    shown = list(build.state.get("sandbox_shown", ()))
    own_skills = build.state.get("sandbox_own_skills")
    confinement = build.options.get("confinement")
    writable_paths = build.options.get("writable_paths")
    managed_worktree = build.options.get("managed_worktree")
    wt_root = (
        managed_worktree.get("path")
        if isinstance(managed_worktree, dict) and isinstance(managed_worktree.get("path"), str)
        else None
    )
    if wt_root is not None and writable_paths is not None:
        writable_paths = _intersect_with_workspace(writable_paths, wt_root)
    write_sandbox = None
    admitted = admit_workspace(build.workspace, confinement=confinement)
    if confinement:
        build.settings["confinement"] = confinement
        build.tool_context["offline_tools"] = confinement
    build.tool_context["writable_paths_narrowed"] = writable_paths is not None
    build.state["admitted_workspace"] = admitted

    # A sandbox of its own per session: its scratch folder starts empty, and a
    # session made later can't swap it out.
    if confinement:
        confined_writable = (
            _intersect_with_workspace(writable_paths, admitted.path)
            if confinement == "workspace-only" and writable_paths is not None
            else writable_paths
        )
        can_write = (
            confinement == "workspace-only"
            and (confined_writable is None or len(confined_writable) > 0)
        )
        sandbox = Sandbox(admitted.path, no_changes=True, control_paths=control,
                          scratch=scratch, shown=shown, own_skills=own_skills,
                          requires_existing_workspace=True,
                          workspace_identity=admitted.identity,
                          writable_paths=confined_writable,
                          managed_worktree=managed_worktree,
                          allow_network=allow_network,
                          file_tools_can_write=can_write)
        if confinement == "workspace-only":
            write_sandbox = Sandbox(
                admitted.path, workspace_only=True,
                read_only=confined_writable is not None and not confined_writable,
                control_paths=control,
                scratch=sandbox.scratch, shown=shown, own_skills=own_skills,
                workspace_identity=admitted.identity,
                writable_paths=confined_writable,
                managed_worktree=managed_worktree,
                allow_network=allow_network,
            )
    elif box is not None:
        if sandbox_kind == "read-only" or not workspace_writes:
            raise ValueError("a box of its own has no read-only workspace")
        sandbox = box(admitted.path, control_paths=control, allow_network=allow_network)
        sandbox.shown.extend(shown)
        sandbox.own_skills = own_skills
    elif sandbox_kind is not None or writable_paths is not None:
        read_only = sandbox_kind == "read-only" or not workspace_writes
        # Explicit limits narrow both grants, including a separately approved host call.
        inside = writable_paths
        if sandbox_kind == "workspace" and writable_paths is not None:
            inside = _intersect_with_workspace(writable_paths, admitted.path)
        sandbox = Sandbox(
            admitted.path, read_only=read_only, host_access=sandbox_kind is None,
            control_paths=control, scratch=scratch, shown=shown, own_skills=own_skills,
            workspace_identity=admitted.identity, writable_paths=inside,
            managed_worktree=managed_worktree, allow_network=allow_network,
        )
    else:
        sandbox = Unsandboxed(
            admitted.path, control_paths=control, allow_network=allow_network, shown=shown,
            workspace_identity=admitted.identity, managed_worktree=managed_worktree, scratch=scratch,
        )

    # Where one call runs once its ask to leave the sandbox is approved: only
    # in a mode whose own sandbox has the workspace, never from a box handed in.
    outside = None
    if not confinement and spec is not None and spec.decides == "user" and box is None:
        if writable_paths is not None:
            outside = Sandbox(
                admitted.path,
                read_only=not writable_paths, host_access=True,
                control_paths=control,
                scratch=sandbox.scratch,
                shown=shown,
                own_skills=own_skills,
                workspace_identity=admitted.identity,
                writable_paths=writable_paths,
                managed_worktree=managed_worktree,
                allow_network=allow_network,
            )
        else:
            outside = Outside(admitted.path, sandbox=sandbox, allow_network=allow_network)

    boxes = (sandbox, write_sandbox, outside)
    if reserved := build.options.get("agent_workspace"):
        for target in boxes:
            if target is not None:
                target.agent_workspace = reserved

    def add_shown(item):
        for target in boxes:
            if target is not None and hasattr(target, "shown"):
                if item not in target.shown:
                    target.shown.append(item)

    def set_own_skills(path):
        for target in boxes:
            if target is not None and hasattr(target, "own_skills"):
                target.own_skills = path

    build.state["sandbox"] = sandbox
    build.state["outside"] = outside
    build.state["add_sandbox_shown"] = add_shown
    build.state["set_sandbox_own_skills"] = set_own_skills

    build.settings["sandbox"] = sandbox.sandboxed
    build.settings["workspace"] = str(sandbox.workspace)
    build.settings["out_of_view"] = [
        str(p) for p in getattr(sandbox, "covered_folders", list)()
    ]
    build.settings["kept_sandbox"] = box is not None and sandbox_kind is None
    build.settings["can_leave_sandbox"] = outside is not None

    build.tool_context["sandbox"] = sandbox
    build.tool_context["outside"] = outside
    if write_sandbox is not None:
        build.tool_context["write_sandbox"] = write_sandbox


def service(build: ServiceBuild):
    return SandboxService()


def doctor(workspace=None):
    found = sandbox_check.check_sandbox()
    if found is None:
        return [Diagnostic("sandbox", "ok", SANDBOX_NEED)]
    return [Diagnostic("sandbox", "blocked", f"{SANDBOX_NEED}: no; {found}", "sandbox")]


MANIFEST = ComponentManifest(
    name="sandbox",
    order=30,
    prepare_session=prepare_session,
    service=service,
    doctor=doctor,
)
