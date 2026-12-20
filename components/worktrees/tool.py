"""Session-owned managed Git checkouts."""

import json
from typing import Literal

from components.worktrees.prompts import PROMPTS
from core.tools import tool


@tool(
    PROMPTS, injected=("own_worktrees",),
    ready=lambda context: context.get("git_workspace", False),
    read_only=lambda args: args.get("action") in {"list", "diff"},
    summary=lambda args: " ".join((args["action"], "worktree", args.get("path", ""))).strip(),
    metadata={"permissions": {"needs_permission": lambda args: False}},
)
def worktrees(action: Literal["create", "list", "diff", "remove"], branch: str = None,
              path: str = None, file: str = None, force: bool = False, own_worktrees=None):
    if own_worktrees is None:
        raise ValueError("This workspace needs a Git repository and an active server.")
    if (branch is not None and action != "create" or file is not None and action != "diff"
            or force and action != "remove" or path is not None and action not in {"remove", "diff"}):
        raise ValueError("Use branch with create, file with diff, force with remove and path with diff or remove.")
    result = own_worktrees(action, path=path, branch=branch, file=file, force=force)
    return json.dumps(result, ensure_ascii=False)


TOOLS = (worktrees,)
