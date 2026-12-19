"""The question tool's declaration; its hook parks the turn."""

from components.questions.prompts import PROMPTS
from core.tools import tool

NAME = "ask_user"


def problems(args):
    if not args.get("question", "").strip():
        return "question must contain text"
    options = args.get("options", [])
    if any(not item.strip() for item in options):
        return "each option must contain text"
    if len(set(options)) != len(options):
        return "options must be distinct"


@tool(
    PROMPTS,
    validate=problems,
    summary=lambda args: args["question"],
    traits=("asks_user",),
    metadata={"permissions": {"needs_permission": lambda args: False}},
)
def ask_user(question: str, options: list = None):
    return "The question waits for an answer."


TOOLS = (ask_user,)
