"""Discover deferred tool schemas and route calls through the tool's own checks."""

import json

from components.found_tools import direct
from core import tools
from components.found_tools.prompts import PROMPTS
from core.tools import ERROR, Result, tool


READ_PERMISSIONS = {"permissions": {"needs_permission": lambda args: False}}


def left_out(context):
    """(name, entry) of each tool the session can call but doesn't send."""
    found = context.get("deferred_tools")
    return found() if found is not None else []


@tool(
    PROMPTS,
    injected=('deferred_tools',),
    ready=lambda context: bool(left_out(context)),
    traits=("side_by_side",),
    metadata=READ_PERMISSIONS,
)
def search_tools(pattern: str = None, name: str = None, limit: int = direct.GREP_DEFAULT_LIMIT,
                 deferred_tools=None):
    found = deferred_tools() if deferred_tools else ()
    try:
        if name is not None:
            names, text = direct.schema(found, name)
        else:
            names, text = direct.search(found, "." if pattern is None else pattern, limit)
    except direct.DiscoveryError as error:
        return Result(ERROR + str(error), failed=True)
    return Result(text, fields={"tools": names})


def check_named_call(args):
    """What is wrong with a call by name, or None."""
    _, problem = tools.named_call(json.dumps(args), ("name", "arguments"))
    return problem


@tool(
    PROMPTS,
    summary=lambda args: f"call_tool {args.get('name', '')}",
    ready=lambda context: bool(left_out(context)),
    validate=check_named_call,
    metadata={"found_tools": {"calls_by_name": ("name", "arguments")}},
)
def call_tool(name: str, arguments: dict):
    return Result(ERROR + f"{name} wasn't called", failed=True)


TOOLS = (search_tools, call_tool)
