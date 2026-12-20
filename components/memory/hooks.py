"""Show the session's instructions and reserve user-level memory edits for direct review."""

import os
from pathlib import Path

from core import tools
from components.memory.prompts import PROMPTS
from components.memory.tool import memory, refusal
from core.hooks import Deny, Hook

REFUSED = (
    "Not changed: {path} is one of your own files; the memory tool changes it."
)


def resolved_path(path, workspace):
    """Where a path a call names is, links followed: relative to the
    workspace, as the file tools take it."""
    path = Path(os.path.expanduser(str(path)))
    if not path.is_absolute():
        path = Path(workspace) / path
    return Path(os.path.realpath(path))


class ZeroFilesGuard(Hook):
    """`own`: the session's {target: path} (the memory tool's own_files);
    `others`: the other agents' files on the walk."""

    def __init__(self, own, others, workspace, *, guarded):
        self.own = own
        self.others = list(others)
        self.workspace = Path(workspace)
        self.guarded = {
            resolved_path(guarded[t], workspace) for t in ("soul", "user") if guarded.get(t)
        }

    def system_prompt(self, session):
        if not tools.allowed_in_context(tools.entry_of(memory.__name__), session.tool_context):
            return None
        lines = []
        for target, path in self.own.items():
            if path is not None:
                seeded = session.tool_context.get("preview") and target in ("soul", "user")
                missing = "" if seeded or Path(path).exists() else " (none yet)"
                lines.append(f"- {target}: {path}{missing}")
        if self.others:
            lines.append(PROMPTS.text("other_files", files=", ".join(map(str, self.others))))
        return "\n\n" + PROMPTS.text("instruction_files", files="\n".join(lines))

    def before_tool(self, call):
        if call.name == memory.__name__:
            context = call.turn.session.tool_context
            why = refusal(context.get("mode"), call.args["target"], self.own)
            if why or call.notes.get("memory_error"):
                return Deny(f"Not changed: {why or call.notes['memory_error']}")
        meta = tools.metadata_of(call.name, "files") or {}
        finder = meta.get("written_files")
        written_list = list(finder(call.args) or []) if finder is not None else []
        for written in written_list:
            path = resolved_path(written, self.workspace)
            if path in self.guarded:
                return Deny(REFUSED.format(path=path))
        return None
