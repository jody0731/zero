"""The model's browser and desktop tools and their permission crossings."""

import subprocess
from typing import Literal

from components.attachments.store import AttachmentError
from components.computer_use.browser import browser_key
from components.computer_use.controller import LIVE_SIGN_IN_REQUIRED, PAUSED
from components.computer_use.network import NetworkError, url_host
from components.sandbox.sandbox import SandboxError, outside_crossing
from components.computer_use.prompts import PROMPTS
from core.tools import Result, tool

Detail = Literal["standard", "high", "low"]
SNAPSHOT_OPTIONS = {"selector", "snapshot_limit"}
CAPTURE_OPTIONS = {"scope", "detail", "region", "fresh"}
SIGN_IN_OPTIONS = {"reason", "instructions"}
BROWSER_ARGUMENTS = {
    "open": {"url"} | SNAPSHOT_OPTIONS,
    "snapshot": SNAPSHOT_OPTIONS,
    "screenshot": CAPTURE_OPTIONS | {"ref", "snapshot_id", "selector"},
    "click": {"ref", "snapshot_id", "coordinate"} | SNAPSHOT_OPTIONS,
    "type": {"ref", "snapshot_id", "text", "submit"} | SNAPSHOT_OPTIONS,
    "press": {"key"} | SNAPSHOT_OPTIONS,
    "scroll": {"direction", "amount"} | SNAPSHOT_OPTIONS,
    "back": SNAPSHOT_OPTIONS,
    "tabs": {"tab_action", "tab_index"} | SNAPSHOT_OPTIONS,
    "pause_for_sign_in": {"url"} | SIGN_IN_OPTIONS,
    "close": set(),
}
DESKTOP_ARGUMENTS = {
    "capture": CAPTURE_OPTIONS | {"window_id"},
    "launch": {"command", "outside_sandbox"},
    "list_windows": set(),
    "focus_window": {"window_id", "title", "app"},
    "click": {"coordinate"},
    "double_click": {"coordinate"},
    "right_click": {"coordinate"},
    "drag": {"from_coordinate", "to_coordinate"},
    "scroll": {"direction", "amount", "coordinate"},
    "type": {"text"},
    "press": {"key"},
    "pause_for_sign_in": SIGN_IN_OPTIONS,
    "close": set(),
}
REQUIRED = {
    "open": ("url",), "launch": ("command",), "drag": ("from_coordinate", "to_coordinate"),
    "double_click": ("coordinate",), "right_click": ("coordinate",),
    "type": ("text",), "press": ("key",),
}
COMPUTER_ERRORS = (OSError, ValueError, AttachmentError, SandboxError,
                   subprocess.SubprocessError)


def ready(context):
    return context.get("computer_use") is not None or context.get("on_a_server") is True


def validate_shape(args, declaration, actions, *, common=()):
    action = args.get("action")
    if not isinstance(action, str) or action not in actions:
        return f"action must be one of {', '.join(actions)}"
    expected = declaration.declared["schema"]["function"]["parameters"]["properties"]
    allowed = actions[action] | {"action", *common}
    extra = args.keys() - allowed
    if extra:
        return f"{action} does not take {', '.join(sorted(extra))}"
    for name, value in args.items():
        spec = expected[name]
        kind = spec["type"]
        if kind == "array":
            size = spec["minItems"]
            if (not isinstance(value, list) or len(value) != size
                    or any(type(item) is not int for item in value)):
                return f"{name} must contain {size} integers"
        elif kind == "integer" and (type(value) is not int or value < 1):
            return f"{name} must be a positive integer"
        elif kind == "boolean" and type(value) is not bool:
            return f"{name} must be true or false"
        elif kind == "string" and (not isinstance(value, str) or (name != "text" and not value.strip())):
            return f"{name} must be a nonblank string"
        if "enum" in spec and value not in spec["enum"]:
            return f"{name} must be one of {', '.join(spec['enum'])}"
    missing = [name for name in REQUIRED.get(action, ()) if name not in args]
    if missing:
        return f"{action} needs {', '.join(missing)}"
    if args.get("scope") == "region" and "region" not in args:
        return "region capture needs [x, y, width, height]"
    if "region" in args and (args.get("scope") != "region" or min(args["region"][2:]) <= 0):
        return "region needs scope=region and positive width and height"
    return None


def validate_browser(args):
    if problem := validate_shape(args, browser, BROWSER_ARGUMENTS):
        return problem
    action = args["action"]
    if "url" in args:
        try:
            url_host(args["url"])
        except NetworkError as error:
            return str(error).rstrip(".")
    if "key" in args:
        try:
            browser_key(args["key"])
        except ValueError as error:
            return str(error).rstrip(".")
    if "snapshot_id" in args and "ref" not in args:
        return "snapshot_id needs a ref"
    if action == "click" and ("ref" in args) == ("coordinate" in args):
        return "click needs either a ref or a coordinate"
    if action == "screenshot":
        if args.get("scope") == "element":
            if ("ref" in args) == ("selector" in args):
                return "element capture needs either a ref or a selector"
        elif "ref" in args or "selector" in args:
            return "a screenshot ref or selector needs scope=element"
    if action == "tabs":
        needs_index = args.get("tab_action") in ("switch", "close")
        if needs_index != ("tab_index" in args):
            return "tab_index is required for switch or close"
    return None


def validate_desktop(args):
    if problem := validate_shape(args, desktop, DESKTOP_ARGUMENTS, common=("surface", "reason")):
        return problem
    action = args["action"]
    if action == "focus_window":
        if not any(name in args for name in ("window_id", "title", "app")):
            return "focus_window needs a window_id, title, or app"
        if "window_id" in args and ("title" in args or "app" in args):
            return "use window_id alone or match by title or app"
    if action == "click" and "coordinate" not in args:
        return "click needs a coordinate"
    if action == "launch" and args.get("surface") == "live":
        return "GUI apps launch on the virtual desktop"
    if action == "pause_for_sign_in" and args.get("surface", "virtual") != "live":
        return LIVE_SIGN_IN_REQUIRED
    if action == "capture" and "window_id" in args and args.get("scope", "window") != "window":
        return "window_id needs scope=window"
    return None


def live_surfaces(args):
    if args.get("surface") == "live" and args["action"] != "pause_for_sign_in":
        return ["live"]
    return None


def desktop_crossing(args, context):
    if live_surfaces(args):
        return {"rule": "live_desktop", "requires_user": True,
                "fact": "control or capture windows on the user's live desktop",
                "why": args.get("reason", "")}
    if args["action"] == "launch":
        return outside_crossing(args, context)
    return None


def run_computer(pool, sid, action, handle, args, **options):
    if pool is None or sid is None:
        return Result("Computer use is unavailable in this session.", failed=True)
    if action == "pause_for_sign_in":
        return Result(PAUSED if pool.is_paused(sid) else "Private sign-in needs the session's sign-in prompt.",
                      failed=True)
    try:
        return handle(sid, {"action": action, **{name: value for name, value in args.items()
                                                if value is not None}}, **options)
    except COMPUTER_ERRORS as error:
        return Result(str(error), failed=True)


@tool(
    PROMPTS,
    injected=('computer_use', 'computer_session', 'limits', 'network', 'mode', 'session_attachments', 'sandbox'),
    validate=validate_browser,
    ready=ready,
)
def browser(
    action: Literal[*BROWSER_ARGUMENTS], url: str = None, ref: int = None, snapshot_id: int = None,
    selector: str = None, snapshot_limit: int = None,
    scope: Literal["viewport", "element", "region", "full_page"] = None, detail: Detail = None,
    region: list = None, fresh: bool = None, coordinate: list = None, text: str = None,
    submit: bool = None, key: str = None, direction: Literal["up", "down"] = None, amount: int = None,
    tab_action: Literal["list", "switch", "new", "close"] = None, tab_index: int = None,
    reason: str = None, instructions: str = None,
    computer_use=None, computer_session=None, limits=None, network=None, mode=None,
    session_attachments=None, sandbox=None,
):
    arguments = {
        "url": url, "ref": ref, "snapshot_id": snapshot_id, "selector": selector,
        "snapshot_limit": snapshot_limit, "scope": scope, "detail": detail, "region": region,
        "fresh": fresh, "coordinate": coordinate, "text": text, "submit": submit, "key": key,
        "direction": direction, "amount": amount, "tab_action": tab_action, "tab_index":
        tab_index, "reason": reason, "instructions": instructions,
    }
    return run_computer(
        computer_use, computer_session, action, computer_use.browser_action if computer_use else None,
        arguments, limits=limits, network=network, mode=mode, attachments=session_attachments,
        workspace=sandbox.workspace if sandbox is not None else None,
    )


@tool(
    PROMPTS,
    injected=('computer_use', 'computer_session', 'limits', 'sandbox', 'outside', 'session_attachments', 'network', 'mode'),
    validate=validate_desktop,
    ready=ready,
    metadata={"permissions": {
        "crossing": desktop_crossing,
        "crossing_uses_context": True,
        "needs_permission": lambda args: bool(live_surfaces(args) or args.get("outside_sandbox")),
        "grant": {"field": "surfaces", "of": live_surfaces,
                  "words": lambda grant: "live desktop control"},
    }},
)
def desktop(
    action: Literal[*DESKTOP_ARGUMENTS], surface: Literal["virtual", "live"] = None,
    scope: Literal["window", "screen", "region", "all_displays"] = None, detail: Detail = None,
    region: list = None, fresh: bool = None, command: str = None, outside_sandbox: bool = None,
    window_id: str = None, title: str = None, app: str = None, coordinate: list = None,
    from_coordinate: list = None, to_coordinate: list = None,
    direction: Literal["up", "down", "left", "right"] = None,
    amount: int = None, text: str = None, key: str = None, reason: str = None,
    instructions: str = None, computer_use=None, computer_session=None, limits=None,
    sandbox=None, outside=None, session_attachments=None, network=None, mode=None,
):
    arguments = {
        "surface": surface, "scope": scope, "detail": detail, "region": region, "fresh": fresh,
        "command": command, "outside_sandbox": outside_sandbox, "window_id": window_id, "title":
        title, "app": app, "coordinate": coordinate, "from_coordinate": from_coordinate,
        "to_coordinate": to_coordinate, "direction": direction, "amount": amount, "text": text,
        "key": key, "reason": reason, "instructions": instructions,
    }
    return run_computer(
        computer_use, computer_session, action, computer_use.desktop_action if computer_use else None,
        arguments, limits=limits, sandbox=sandbox, outside=outside, attachments=session_attachments,
        mode=mode, network=network,
    )


TOOLS = (browser, desktop)
