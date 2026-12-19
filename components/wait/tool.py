"""Observe committed events without holding a model or command open."""

from typing import Literal

from core import attribution
from core.tools import tool
from components.wait.prompts import PROMPTS


NOT_HERE = "Waiting for events requires a server session."


def held_text(seconds):
    if seconds < 60:
        return f"{round(seconds)} s"
    if seconds < 600:
        return f"{seconds / 60:.1f} min"
    return f"{round(seconds / 60)} min"


def counted(count, one):
    return f"1 {one}" if count == 1 else f"{count} {one}s"


def came_text(steers):
    notices = sum(attribution.is_notice(steer) for steer in steers)
    messages = len(steers) - notices
    parts = []
    if notices:
        parts.append(counted(notices, "notice"))
    if messages:
        parts.append(counted(messages, "message"))
    return " and ".join(parts)


def check(args):
    seconds = args.get("wait_seconds", 50)
    if type(seconds) not in (float, int) or not 0 <= seconds <= 3600:
        return "wait_seconds must be between 0 and 3600."
    if args.get("until") in ("quiet", "any_settled", "all_settled") and not args.get("agent_ids"):
        return "This wait needs agent_ids."
    if not args.get("board_id"):
        if args.get("mentions"):
            return "Mentions need a board_id."
        if args.get("since_seq") and (
            args.get("until") != "any_event" or len(args.get("agent_ids") or ()) != 1
        ):
            return "since_seq needs a board_id or one any_event target."


@tool(
    PROMPTS,
    injected=("session_wait",),
    summary=lambda args: f"wait: up to {held_text(args.get('wait_seconds', 50))}",
    ready=lambda context: bool(context.get("on_a_server")),
    validate=check,
    traits=("changing",),
    metadata={"permissions": {"needs_permission": lambda args: False}},
)
def wait(until: Literal["any_settled", "all_settled", "quiet", "any_event", "message"] = "message",
         agent_ids: list = None, wait_seconds: float = 50, board_id: str = None,
         since_seq: int = 0, mentions: list = None, session_wait=None):
    if session_wait is None:
        return NOT_HERE
    return session_wait(until, agent_ids, wait_seconds, board_id, since_seq, mentions)


TOOLS = (wait,)
