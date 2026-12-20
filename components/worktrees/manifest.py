"""Worktrees component manifest: timeline entries and server service."""

from pathlib import Path

from core.components import ComponentManifest
from core.entries import Entry
from core.hooks import Hook
from components.worktrees import SETTINGS
from components.worktrees.entries import ENTRY_SPECS, FILE_REVISION_TYPE
from components.worktrees.git_state import GitStateError, has_git_ancestor, written_revision
from components.worktrees.service import WorktreesService


class TurnComparison(Hook):
    def turn_start(self, turn):
        start = turn.session.tool_context.get("start_comparison")
        if start and not turn.number and turn.unpark is None and turn.resume_steers is None:
            start(turn.inbox, turn.session.settings.get("workspace"))

    def tool_result(self, result, call):
        # Capture the successful write before a later command can edit the
        # same file. Only the workspace-relative path and opaque stamp go out.
        change = call.notes.get("file")
        if not change or "after" not in change or not change.get("real"):
            return
        path = Path(change["real"])
        workspace = call.turn.session.settings.get("workspace")
        if not workspace or not path.is_relative_to(workspace):
            return
        name = path.relative_to(workspace).as_posix()
        try:
            revision = written_revision(workspace, name)
        except GitStateError:
            # An unavailable observation cannot acknowledge a later Git change.
            return
        if revision is not None:
            call.entries += (Entry(FILE_REVISION_TYPE, fields={
                "path": name, "revision": revision,
            }),)


def _prepare(build):
    build.tool_context["git_workspace"] = (
        bool(build.options.get("on_a_server")) and has_git_ancestor(build.workspace)
    )


def _service(build):
    return WorktreesService()


MANIFEST = ComponentManifest(
    name="worktrees",
    order=25,
    prepare_session=_prepare,
    entries=ENTRY_SPECS,
    settings=SETTINGS,
    session_hooks=lambda build: [TurnComparison()],
    service=_service,
)
