"""Component manifest for memory."""

from pathlib import Path

from core.components import ComponentManifest, SessionBuild
from components.memory.hooks import ZeroFilesGuard


def prepare_session(build: SessionBuild):
    instructions = build.state.get("instructions")
    found = build.state.get("found_instructions")
    sandbox = build.tool_context.get("sandbox")
    workspace = sandbox.workspace if sandbox is not None else build.workspace
    own_files = None
    own = None
    if instructions is not None and instructions.memory and found is not None:
        files = {
            "soul": instructions.soul,
            "user": instructions.user,
            "project": Path(workspace) / found.project_file.name if found.project_file is not None else None,
        }
        # Bind the directory once, leaving the leaf to the no-follow open at edit time.
        own_files = {}
        for target, path in files.items():
            if path is None:
                own_files[target] = None
                continue
            destination = path.parent.resolve() / path.name
            try:
                if target == "project" and destination in own_files.values():
                    raise ValueError("The workspace instructions are the user's own file.")
                if sandbox is not None:
                    sandbox.check_publication(destination.parent, project=target == "project")
            except (OSError, ValueError):
                destination = None
            own_files[target] = destination
        own = ZeroFilesGuard(own_files, found.others, workspace, guarded=files)
    build.tool_context["own_files"] = own_files
    build.state["own_files_guard"] = own


def session_hooks(build: SessionBuild):
    own = build.state.get("own_files_guard")
    return [own] if own is not None else []


MANIFEST = ComponentManifest(
    name="memory",
    order=45,
    prepare_session=prepare_session,
    session_hooks=session_hooks,
)
