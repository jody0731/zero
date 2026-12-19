"""Current turn and session use, including descendant usage."""

from components.usage.prompts import PROMPTS
from core.tools import tool
from components.usage.spend import describe, tokens_text

NOT_HERE = "Usage isn't available in this session."
# The context's size as the last call's server counted it, and what a step
# counts for reading it again: the numbers of the context's own note
# (context/size_note.py), here to look at again
CONTEXT = "The context now: {tokens:,} tokens; a step reads it again for {step}."


def subagent_line(entry):
    """One subagent as `usage` lists it."""
    line = (f"- {entry['id']} \"{entry['title']}\" ({entry['state']}): "
            f"{describe(entry['use'])}")
    return line


@tool(
    PROMPTS,
    injected=('session_use',),
    summary=lambda args: "usage: this session's",
    traits=("changing",),
    metadata={"permissions": {"needs_permission": lambda args: False}},
)
def usage(session_use=None):
    """`session_use`: the session's (spend.SessionUse), from the assembly."""
    if session_use is None:
        return NOT_HERE
    own = session_use.own()
    lines = [f"This turn: {describe(session_use.turn())}."]
    found = session_use.subagents() if session_use.subagents else []
    total = own
    for entry in found:
        total = total + entry["use"]
    if found:
        lines.append(
            f"This session in all, its subagents' included: {describe(total)} "
            f"(its own: {describe(own)})."
        )
    else:
        lines.append(f"This session in all: {describe(own)}.")
    context = session_use.context()
    if context is not None:
        tokens, step = context
        lines.append(CONTEXT.format(tokens=tokens, step=tokens_text(step)))
    if found:
        lines.append("Its subagents:")
        lines += [subagent_line(entry) for entry in found]
    return "\n".join(lines)


# What this component offers the model, in the order it reads them; the
# assembly adds them to core's registry (core/tools.py, add)
TOOLS = (usage,)
