"""Plain commands over the public orchestration client."""

import argparse
import inspect
import json
from typing import get_args

from client import render
from client.zero_client import ZeroClient


AGENT_ACTIONS = {
    "start": ("start_agent", "start an agent on a goal"),
    "send": ("send_message", "continue work or respond to a question"),
    "wait": ("wait_for_agents", "observe agents or runs together"),
    "list": ("list_agents", "list visible agents and workscheme runs"),
    "read": ("read_agent", "read a receipt and a page of events"),
    "stop": ("stop_agent", "stop an agent and its descendants"),
    "board": ("board", "open, post to or read a shared board"),
}


def json_object(raw):
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("Expected a JSON object.")
    json.dumps(value, allow_nan=False)
    return value


def options(parser, operation, *, skip=()):
    """Keep command arguments and their types in step with ZeroClient."""
    params = inspect.signature(getattr(ZeroClient, operation)).parameters
    for name, param in params.items():
        if name == "self" or name in skip:
            continue
        required = param.default is inspect.Parameter.empty
        option = name if required else "--" + name.replace("_", "-")
        field = param.annotation
        kwargs = {"default": argparse.SUPPRESS}
        if field is list:
            kwargs["nargs"] = "+" if required else "*"
        elif field is bool:
            kwargs["action"] = argparse.BooleanOptionalAction if param.default else "store_true"
        elif field is dict:
            kwargs["type"] = json_object
        elif choices := get_args(field):
            kwargs["choices"] = choices
        else:
            kwargs["type"] = field
        if name == "wait_seconds":
            kwargs["help"] = "observe for 0–3600 seconds (default 50, 0 returns immediately)"
        elif name in ("source", "message"):
            kwargs["help"] = "text, or - to read from stdin"
        parser.add_argument(option, **kwargs)
    parser.add_argument("--json", action="store_true", help="print one JSON result")
    parser.set_defaults(handler=execute, operation=operation)


def commands(families):
    agents = families.add_parser("agent", help="commission and observe agents and their boards")
    actions = agents.add_subparsers(dest="verb", required=True)
    for verb, (operation, help_text) in AGENT_ACTIONS.items():
        options(actions.add_parser(verb, help=help_text), operation)
    workschemes = families.add_parser("workscheme", help="discover, copy and run Python orchestration scripts")
    actions = workschemes.add_subparsers(dest="verb", required=True)
    for verb in ("api", "list", "read", "save", "copy", "run"):
        parser = actions.add_parser(verb)
        if verb == "api":
            options(parser, "workschemes", skip=("action", "name", "scope", "source", "workspace"))
        elif verb == "run":
            inputs = parser.add_mutually_exclusive_group(required=True)
            inputs.add_argument("name", nargs="?", default=argparse.SUPPRESS)
            inputs.add_argument("--source", default=argparse.SUPPRESS, help="inline Python or - for stdin")
            parser.add_argument("--args-json", type=json_object, default=argparse.SUPPRESS, dest="args")
            parser.add_argument("--arg", action="append", default=argparse.SUPPRESS, metavar="KEY=VALUE")
            options(parser, "run_workscheme", skip=("name", "source", "args"))
        else:
            if verb != "list":
                parser.add_argument("name")
            if verb == "copy":
                parser.add_argument("--project", action="store_true", help="copy to this project's .zero/workschemes")
            if verb == "save":
                parser.add_argument("--source", required=True, help="inline Python or - for stdin")
            skip = {"action", "source"}
            if verb != "list":
                skip.add("name")
            if verb == "copy":
                skip.add("scope")
            options(parser, "workschemes", skip=skip)


def identity(receipt):
    label = "Python run" if receipt["kind"] == "python_run" else "Agent"
    return f"{receipt['agent_id']}  {label}  {receipt['state']}"


def receipt_text(data):
    if "api" in data:
        return data["api"]
    if "workschemes" in data:
        return "\n".join(f"{row['name']}  {row['scope']}  {row['description']}"
                         for row in data["workschemes"]) or "No workschemes found."
    if "workscheme" in data:
        item = data["workscheme"]
        return item.get("source", item["path"])
    if "agents" in data:
        return "\n".join(f"{identity(a)}  {a['title']}" for a in data["agents"]) or "No agents or runs."
    if "receipts" in data:
        return "\n".join(receipt_text(item) for item in data["receipts"])
    if "agent_id" not in data or "events" in data:
        return json.dumps(data, indent=2, ensure_ascii=False)
    lines = [f"{identity(data)}  seq={data['seq']}"]
    for board in data.get("boards", ()):
        lines.append(f"{board['board_id']}  {board['name']}  seq={board['seq']}")
    lines.extend(f"[User] {item['message']}" for item in data["from_user"])
    if ask := data.get("ask"):
        lines.append(render.ask_line(ask))
        lines.append(f"ask_id={ask['id']}")
        for key, label in (ask.get("choice_labels") or {}).items():
            lines.append(f"  {key}  {label}")
    if data["reply"]["answer"] is not None:
        lines.append(data["reply"]["answer"])
    elif data["reply"]["data"] is not None:
        lines.append(json.dumps(data["reply"]["data"], ensure_ascii=False))
    if data.get("error"):
        lines.append(data["error"])
    return "\n".join(lines)


def execute(connection, args, out):
    client = ZeroClient(connection=connection)
    fields = {k: v for k, v in vars(args).items()
              if k not in {"family", "verb", "handler", "operation", "json", "stdin", "command"}}
    for key in ("message", "source"):
        if fields.get(key) == "-":
            fields[key] = args.stdin.read()
    for raw in fields.pop("arg", []):
        name, equals, value = raw.partition("=")
        if not equals or not name.strip():
            raise ValueError("--arg expects KEY=VALUE.")
        try:
            value = json.loads(value)
        except ValueError:
            pass
        fields.setdefault("args", {})[name.strip()] = value
    if args.verb == "copy":
        target = "project" if fields.pop("project") else "user"
        original = client.workschemes("read", scope="builtin", **fields)["workscheme"]
        result = client.workschemes("save", scope=target, source=original["source"], **fields)
    else:
        if args.operation == "workschemes":
            fields["action"] = args.verb
        result = getattr(client, args.operation)(**fields)
    out(json.dumps(result, ensure_ascii=False) if args.json else receipt_text(result))
    return int(result.get("state") == "failed")
