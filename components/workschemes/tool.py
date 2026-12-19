"""Expose executable programs only to agents configured for delegation."""

from typing import Literal

from core.tools import tool
from components.workschemes.prompts import PROMPTS


def enabled(context):
    agents = context.get("session_subagents")
    return agents is not None and agents.can_start() and "session_workschemes" in context


@tool(PROMPTS, injected=("session_workschemes", "idempotency_key"), ready=enabled, traits=("changing",))
def run_workscheme(name: str = None, source: str = None, args: dict = None,
                   scope: Literal["user", "project", "builtin"] = None,
                   session_workschemes=None, idempotency_key=None):
    return session_workschemes.call(
        "run", name=name, script=source, args=args, scope=scope, id=idempotency_key,
    )


def crossing(args, context, notes):
    if args.get("action") == "save" and (context or {}).get("mode") == "workspace":
        if library := context.get("session_workschemes"):
            return library.review(args, notes)


def summary(args):
    return f"{args.get('action', '')} orchestration {args.get('name', '')}".strip()


@tool(
    PROMPTS, injected=("session_workschemes", "notes"), ready=enabled, traits=("changing",),
    summary=summary, metadata={"permissions": {"crossing": crossing, "crossing_uses_notes": True}},
)
def workschemes(action: Literal["api", "list", "read", "save"], name: str = None, source: str = None,
                scope: Literal["user", "project", "builtin"] = None, session_workschemes=None, notes=None):
    return session_workschemes.call(action, name=name, script=source, scope=scope,
                                    review=(notes or {}).get("workscheme_save"))


TOOLS = (run_workscheme, workschemes)
