"""`propose_plan`: a plan and the calls it will make, put to the session's
approver as one ask.

The user can approve the listed calls together on an interactive turn.
Grants for those exact calls last until the user's next message.
"""

import json

from core import tools
from components.permissions.prompts import PROMPTS
from core.tools import Result, tool

NAME = "propose_plan"
APPROVED = (
    "Approved for these exact calls until the user's next message. "
    "Calls requiring direct approval still ask separately.\n{calls}"
)


def listed(calls, whole=False):
    """The calls, numbered, one summary each (core/tools.py's summary)."""
    lines = []
    for n, call in enumerate(calls, 1):
        if not isinstance(call, dict) or not isinstance(call.get("arguments"),
                                                         dict):
            # Not a call: as the plan wrote it
            lines.append(f"{n}. {call}")
            continue
        arguments = json.dumps(call["arguments"], ensure_ascii=False)
        text = tools.summary(call["tool"], call["arguments"], arguments, whole)
        lines.append(f"{n}. {call['tool']}: {text}")
    return "\n".join(lines)


def plan_summary(args, whole=False):
    """The plan and summaries of its calls as an ask shows them."""
    plan = str(args.get("plan", "")).strip()
    return f"plan: {plan}\ncalls:\n{listed(args.get('calls') or [], whole)}"


def problems(args):
    """What is wrong with a plan's calls, before anyone is asked."""
    calls = args.get("calls")
    if not isinstance(calls, list) or not calls:
        return "calls must list the calls the plan will make"
    if not str(args.get("plan", "")).strip():
        return "the plan is empty"
    for n, call in enumerate(calls, 1):
        if not isinstance(call, dict) or not isinstance(call.get("tool"), str):
            return f"call {n} needs a tool's name"
        if not isinstance(call.get("arguments"), dict):
            return f"call {n}'s arguments must be an object"
        if call["tool"] == NAME:
            return f"call {n} is a plan; a plan lists other tools' calls"
        _, problem = tools.check_problem(call["tool"],
                                         json.dumps(call["arguments"]))
        if problem is not None:
            return f"call {n}: {problem}"
    return None


@tool(
    PROMPTS,
    injected=('mode',),
    summary=plan_summary,
    validate=problems,
)
def propose_plan(plan: str, calls: list, mode='workspace'):
    if mode != "workspace":
        return Result("Plan approval is available on interactive workspace turns.", failed=True)
    return APPROVED.format(calls=listed(calls))


# What this component offers the model, in the order it reads them; the
# assembly adds them to core's registry (core/tools.py, add)
TOOLS = (propose_plan,)
