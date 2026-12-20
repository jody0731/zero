"""`compact`: ZERO's own way to ask for a compaction, between one step and the
next (hooks.py does it before the next model call)."""

from typing import Literal

from components.context.prompts import PROMPTS
from core.tools import tool

# The words ZERO may give: what the handoff keeps, beside its fixed parts
# (compaction.py's INSTRUCTIONS)
DONE = "A compaction comes before your next step."


def summary(args):
    """The call in a line: what it keeps, where ZERO said."""
    if args.get("mode") == "clear_outputs":
        return "save older tool outputs to files"
    words = (args.get("instructions") or "").strip()
    if not words:
        return "compact this session's context"
    return f"compact this session's context, keeping: {words}"


@tool(
    PROMPTS,
    injected=('notes',),
    summary=summary,
    metadata={"permissions": {"needs_permission": lambda args: False}},
)
def compact(instructions: str = None, mode: Literal["handoff", "clear_outputs"] = "handoff",
            notes=None):
    """`notes`: the call's own, where the hook finds the request and its
    words."""
    if mode == "clear_outputs" and (instructions or "").strip():
        raise ValueError("instructions apply to the handoff mode.")
    if notes is not None:
        notes["compact"] = True
        if mode == "clear_outputs":
            notes["clear_outputs"] = True
        if (instructions or "").strip():
            notes["compact_instructions"] = instructions.strip()
    return DONE


# What this component offers the model, in the order it reads them; the
# assembly adds them to core's registry (core/tools.py, add)
TOOLS = (compact,)
