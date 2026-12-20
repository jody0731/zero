"""An ordinary result and attachment from a newly registered fixture tool."""

from core.prompts import load_prompts
from core.tools import Result, tool


@tool(load_prompts(__file__), injected=("session_attachments",))
def fixture_report(text: str, path: str, session_attachments):
    _, attachment = session_attachments.add_file(path, name=f"{text}.txt")
    return Result(text, entries=(attachment,))
