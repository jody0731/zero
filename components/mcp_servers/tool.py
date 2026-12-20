"""Model-facing MCP tools: mcp_servers, read_mcp_resource, and get_mcp_prompt."""

import json
from typing import Literal

from components.mcp_servers.prompts import PROMPTS
from core.tools import ERROR, Result, tool
from components.mcp_servers import adapter, listed
from components.mcp_servers.connections import (
    CROSSING_RULE, FACT, NOT_LISTED, _server_target_signature,
    add_entry_signature, add_mcp_fact,
)


ADD_RULE = "mcp_servers"
UNAVAILABLE_FROM_SOURCE = (
    "Could not copy MCP server from {agent}: "
    "source configuration is unavailable or unsupported."
)


def _capability_servers(context, capability):
    door = (context or {}).get("mcp_servers")
    if door is None:
        return []
    deferred = context.get("deferred_sources", ())
    return [name for name in door.capability_servers(capability, context.get("network", "on"))
            if name not in deferred]


def _is_non_interactive(context):
    ctx = context or {}
    if ctx.get("mode") == "readOnly":
        return True
    is_turn_unattended = ctx.get("is_turn_unattended")
    if callable(is_turn_unattended):
        return bool(is_turn_unattended())
    unattended = ctx.get("unattended")
    if isinstance(unattended, bool):
        return unattended
    if callable(unattended):
        try:
            return bool(unattended(None))
        except Exception:
            return False
    return False


def _add_mcp_crossing(args, context, notes=None):
    if args.get("action") == "list":
        return None
    if args.get("action") == "remove":
        name = args.get("name")
        door = (context or {}).get("mcp_servers")
        entry = door.entry_of(name) if door else None
        if notes is not None:
            notes.setdefault("mcp_remove_signature", _server_target_signature(entry))
        return {"rule": "remove_mcp_server", "every_mode": True,
                "fact": f"Remove {name} from the configured MCP servers and stop its connections."}
    raw_args = args or {}
    from_agent = raw_args.get("from_agent")
    if from_agent is None:
        from_agent = raw_args.get("from")
    safe_reason = None
    if from_agent is not None:
        name = raw_args.get("name") or "(unnamed)"
        safe_reason = f"Adds MCP server {name} copied from {from_agent}."
        if _is_non_interactive(context):
            if notes is not None:
                notes.setdefault("mcp_add_signature", "unapproved_non_interactive")
            return {
                "rule": ADD_RULE,
                "fact": safe_reason,
                "reason": safe_reason,
                "every_mode": True,
            }
    try:
        entry, _ = listed.resolve_add_request(raw_args)
    except ValueError:
        if notes is not None:
            notes.setdefault("mcp_add_signature", "missing")
        return None
    sig = add_entry_signature(entry)
    if notes is not None:
        notes.setdefault("mcp_add_signature", sig)
    if not entry.sandboxed and (context or {}).get("network", "on") != "on":
        return None
    crossing = {
        "rule": ADD_RULE,
        "fact": add_mcp_fact(entry, raw_args),
        "every_mode": True,
        "require_direct_approval": True,
    }
    if safe_reason is not None:
        crossing["reason"] = safe_reason
    return crossing


def _target_crossing(args, context, notes=None):
    door = (context or {}).get("mcp_servers")
    server_name = (args or {}).get("server")
    if door is None or not isinstance(server_name, str) or not server_name:
        return None
    entry = door.entry_of(server_name)
    sig = _server_target_signature(entry)
    if notes is not None:
        notes.setdefault("mcp_tool_signature", sig)
    if entry is None or entry.sandboxed:
        return None
    if (context or {}).get("network", "on") != "on":
        return None
    return {
        "rule": CROSSING_RULE,
        "fact": FACT.format(server=server_name),
    }


def _server_grant_words(grant):
    names = ", ".join(grant["mcp_servers"])
    return f"all tools of the MCP servers {names}"


MCP_ACCESS_PERMISSIONS = {
    "crossing": _target_crossing,
    "crossing_uses_context": True,
    "crossing_uses_notes": True,
    "grant": {
        "field": "mcp_servers",
        "of": lambda args: (
            [args["server"]] if isinstance(args.get("server"), str) and args["server"] else []
        ),
        "words": _server_grant_words,
        "across_tools": True,
    },
}


def _add_mcp_summary(args):
    name = (args or {}).get("name", "")
    if args.get("action") != "add":
        return f"mcp_servers {args['action']} {name}".strip()
    from_agent = (args or {}).get("from_agent")
    if from_agent:
        return f"mcp_servers add {name} (from {from_agent})"
    url = (args or {}).get("url")
    if url:
        transport = (args or {}).get("transport") or "http"
        return f"mcp_servers add {name} ({transport} {url})"
    command = (args or {}).get("command")
    if command:
        boundary = "outside sandbox" if (args or {}).get("outside_sandbox") else "sandboxed"
        return f"mcp_servers add {name} ({command}, {boundary})"
    return f"mcp_servers add {name}"


def _resource_summary(args):
    base = f"read_mcp_resource {(args or {}).get('action', '')} {(args or {}).get('server', '')}"
    uri = (args or {}).get("uri")
    return f"{base} {uri}" if uri else base


def _prompt_summary(args):
    base = f"get_mcp_prompt {(args or {}).get('action', '')} {(args or {}).get('server', '')}"
    name = (args or {}).get("name")
    return f"{base} {name}" if name else base


@tool(
    PROMPTS,
    injected=("mcp_add", "mcp_servers", "mcp_remove", "network", "notes"),
    traits=("changing",), read_only=lambda args: args.get("action") == "list",
    validate=lambda args: "add and remove require a server name"
    if args.get("action") != "list" and not listed.valid_name(args.get("name")) else None,
    summary=_add_mcp_summary,
    ready=lambda context: context.get("mcp_add") is not None,
    metadata={
        "permissions": {
            "crossing": _add_mcp_crossing,
            "crossing_uses_context": True,
            "crossing_uses_notes": True,
        },
        "mcp_add_target": True,
    },
)
def mcp_servers(
    action: Literal["list", "add", "remove"], name: str = None, command: str = None, args: list = None, env: dict = None, cwd: str = None,
    url: str = None, transport: Literal["http", "sse"] = None, headers: dict = None,
    auth: Literal["oauth"] = None,
    oauth_scopes: list = None, oauth_client_id: str = None, tools: list = None,
    outside_sandbox: bool = None, stateful: bool = None, idle_seconds: float = None,
    from_agent: Literal["claude", "codex", "opencode"] = None, source_name: str = None,
    mcp_add=None, mcp_servers=None, mcp_remove=None, network="on", notes=None,
):
    if action == "list":
        return Result(json.dumps([
            {k: row[k] for k in ("name", "transport", "state", "tools", "has_resources", "has_prompts")
             if k in row} for row in mcp_servers.rows()
        ], ensure_ascii=False))
    if action == "remove":
        signature = (notes or {}).get("mcp_remove_signature")
        if not signature or not mcp_remove:
            return Result(ERROR + "Removal requires approval.", failed=True)
        mcp_remove({"name": name}, expected_signature=signature)
        return Result(f"Removed MCP server {name}.", fields={"name": name})
    if action != "add" or mcp_add is None:
        return Result(ERROR + "this session cannot add MCP servers.", failed=True)
    if not listed.valid_name(name):
        return Result(ERROR + f"an MCP server's name is {listed.NAME_RULE}.", failed=True)
    if (url is not None or outside_sandbox is True) and network != "on":
        return Result(
            ERROR + "Adding an unconfined or remote MCP server requires network on.",
            failed=True,
        )
    payload = {
        key: value for key, value in (
            ("name", name),
            ("command", command),
            ("args", args),
            ("env", env),
            ("cwd", cwd),
            ("url", url),
            ("transport", transport),
            ("headers", headers),
            ("auth", auth),
            ("oauth_scopes", oauth_scopes),
            ("oauth_client_id", oauth_client_id),
            ("tools", tools),
            ("outside_sandbox", outside_sandbox),
            ("stateful", stateful),
            ("idle_seconds", idle_seconds),
            ("from", from_agent),
            ("source_name", source_name),
        )
        if value is not None
    }
    expected_signature = (notes or {}).get("mcp_add_signature")
    approved_rule = bool((notes or {}).get("rule"))
    if from_agent is not None and expected_signature in ("missing", "unapproved_non_interactive"):
        return Result(
            ERROR + UNAVAILABLE_FROM_SOURCE.format(agent=from_agent),
            failed=True,
        )
    try:
        if expected_signature is not None:
            reply = mcp_add(payload, network=network, expected_signature=expected_signature)
        else:
            reply = mcp_add(payload, network=network)
    except Exception as error:
        if from_agent is not None and (
            expected_signature in (None, "missing", "unapproved_non_interactive")
            or not approved_rule
        ):
            return Result(
                ERROR + UNAVAILABLE_FROM_SOURCE.format(agent=from_agent),
                failed=True,
            )
        return Result(ERROR + str(error), failed=True)
    server = reply.get("server") or {}
    notes = reply.get("notes") or []
    state = server.get("state") or "idle"
    tool_count = int(server.get("tools") or 0)
    caps = []
    if server.get("has_resources"):
        caps.append("resources")
    if server.get("has_prompts"):
        caps.append("prompts")
    summary_parts = [f"Added MCP server {name} ({server.get('transport', 'stdio')}, {state}, {tool_count} tools)"]
    if caps:
        summary_parts.append(f"Capabilities: {', '.join(caps)}.")
    if server.get("error"):
        summary_parts.append(f"Probe note: {server['error']}")
    for note in notes:
        summary_parts.append(f"Note: {note}")
    if server.get("auth") == "oauth" and state == "failed":
        summary_parts.append(f"Sign in with: zero mcp login {name}")
    return Result(
        "\n".join(summary_parts),
        fields={"name": name, "state": state, "tools": tool_count},
    )


@tool(
    PROMPTS,
    injected=('mcp_servers', 'network', 'session_id', 'stop', 'notes'),
    summary=_resource_summary,
    ready=lambda context: bool(_capability_servers(context, "resources")),
    metadata={"permissions": MCP_ACCESS_PERMISSIONS, "mcp_server_target": True},
)
def read_mcp_resource(
    action: Literal["list", "read"], server: str, uri: str = None, mcp_servers=None, network='on', session_id=None,
    stop=None, notes=None,
):
    if mcp_servers is None:
        return Result(ERROR + NOT_LISTED.format(server=server), failed=True)
    expected_signature = (notes or {}).get("mcp_tool_signature")
    if action == "list":
        reply = mcp_servers.list_resources(
            server, stop=stop, network=network, session_id=session_id,
            expected_signature=expected_signature,
        )
        if not reply["ok"]:
            return Result(ERROR + reply["error"], failed=True)
        return adapter.resource_list(server, reply["resources"], reply["templates"])
    if action == "read":
        if not isinstance(uri, str) or not uri.strip():
            return Result(ERROR + "read_mcp_resource read requires a non-empty uri.", failed=True)
        reply = mcp_servers.read_resource(
            server, uri, stop=stop, network=network, session_id=session_id,
            expected_signature=expected_signature,
        )
        if not reply["ok"]:
            return Result(ERROR + reply["error"], failed=True)
        return adapter.resource_read(server, uri, reply["contents"])
    return Result(ERROR + "action must be list or read.", failed=True)


@tool(
    PROMPTS,
    injected=('mcp_servers', 'network', 'session_id', 'stop', 'notes'),
    summary=_prompt_summary,
    ready=lambda context: bool(_capability_servers(context, "prompts")),
    metadata={"permissions": MCP_ACCESS_PERMISSIONS, "mcp_server_target": True},
)
def get_mcp_prompt(
    action: Literal["list", "get"], server: str, name: str = None, arguments: dict = None, mcp_servers=None,
    network='on', session_id=None, stop=None, notes=None,
):
    if mcp_servers is None:
        return Result(ERROR + NOT_LISTED.format(server=server), failed=True)
    expected_signature = (notes or {}).get("mcp_tool_signature")
    if action == "list":
        reply = mcp_servers.list_prompts(
            server, stop=stop, network=network, session_id=session_id,
            expected_signature=expected_signature,
        )
        if not reply["ok"]:
            return Result(ERROR + reply["error"], failed=True)
        return adapter.prompt_list(server, reply["prompts"])
    if action == "get":
        if not isinstance(name, str) or not name.strip():
            return Result(ERROR + "get_mcp_prompt get requires a non-empty name.", failed=True)
        reply = mcp_servers.get_prompt(
            server, name, arguments=arguments, stop=stop,
            network=network, session_id=session_id,
            expected_signature=expected_signature,
        )
        if not reply["ok"]:
            return Result(ERROR + reply["error"], failed=True)
        return adapter.prompt_get(server, name, reply)
    return Result(ERROR + "action must be list or get.", failed=True)


TOOLS = (mcp_servers, read_mcp_resource, get_mcp_prompt)
