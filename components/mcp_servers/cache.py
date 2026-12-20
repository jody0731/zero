"""Durable disk cache for MCP server tool schemas (state/mcp_schema_cache.json).

Stored at paths.mcp_schema_cache_file() (or a sibling <stem>.cache.json for
custom test lists) using paths.changing + paths.write_whole at mode 0o600.
Fingerprints hash env and header pairs without writing raw secret values to disk.
"""

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path


import paths

FILE_FORMAT = 1
TORONTO_OFFSET = timezone(timedelta(hours=-5))


@dataclass(frozen=True)
class CachedServer:
    """One MCP server's validated cached schema record."""

    fingerprint: str
    protocol_version: str | None
    server_info: dict | None
    tools: tuple
    cached_at: str | None = None
    instructions: str | None = None
    has_resources: bool = False
    has_prompts: bool = False


def canonical_json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _pairs_hash(pairs):
    ordered = sorted((pairs or {}).items())
    return hashlib.sha256(canonical_json(ordered).encode("utf-8")).hexdigest()


def entry_fingerprint(entry):
    """SHA-256 hex digest over transport and connection fields (no raw secrets)."""
    payload = {
        "transport": entry.transport,
        "command": entry.command,
        "args": list(entry.args),
        "cwd": entry.cwd,
        "url": entry.url,
        "auth": entry.auth,
        "oauth_scopes": list(entry.oauth_scopes),
        "oauth_client_id": entry.oauth_client_id,
        "env_hash": _pairs_hash(entry.env),
        "headers_hash": _pairs_hash(entry.headers),
    }
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def entry_approval_digest(entry):
    """SHA-256 hex digest over every normalized Entry field (no raw secrets)."""
    payload = {
        "name": entry.name,
        "transport": entry.transport,
        "command": entry.command,
        "args": list(entry.args),
        "cwd": entry.cwd,
        "url": entry.url,
        "auth": entry.auth,
        "oauth_scopes": list(entry.oauth_scopes),
        "oauth_client_id": entry.oauth_client_id,
        "tools": None if entry.tools is None else list(entry.tools),
        "outside_sandbox": bool(entry.outside_sandbox),
        "sandboxed": bool(entry.sandboxed),
        "stateful": bool(entry.stateful),
        "start_seconds": entry.start_seconds,
        "call_seconds": entry.call_seconds,
        "idle_seconds": entry.idle_seconds,
        "env_hash": _pairs_hash(entry.env),
        "headers_hash": _pairs_hash(entry.headers),
    }
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def serialize_tool(tool):
    """Serialize one MCP Tool's raw fields for disk caching."""
    record = {
        "name": tool.name,
        "description": tool.description,
        "inputSchema": tool.input_schema,
    }
    if tool.output_schema is not None:
        record["outputSchema"] = tool.output_schema
    return record


def deserialize_tool(raw):
    """Reconstruct an mcp.types.Tool from a cached dict, or None if malformed."""
    from mcp.types import Tool

    if not isinstance(raw, dict):
        return None
    name = raw.get("name")
    description = raw.get("description")
    input_schema = raw.get("inputSchema")
    output_schema = raw.get("outputSchema")
    if not isinstance(name, str) or not name:
        return None
    if description is not None and not isinstance(description, str):
        return None
    if not isinstance(input_schema, dict):
        return None
    if output_schema is not None and not isinstance(output_schema, dict):
        return None
    try:
        return Tool(
            name=name,
            description=description,
            inputSchema=input_schema,
            outputSchema=output_schema,
        )
    except (TypeError, ValueError):
        return None


def _parse_server_record(raw):
    if not isinstance(raw, dict):
        return None
    fingerprint = raw.get("fingerprint")
    if not isinstance(fingerprint, str) or not fingerprint:
        return None
    protocol_version = raw.get("protocol_version")
    if protocol_version is not None and not isinstance(protocol_version, str):
        return None
    server_info = raw.get("server_info")
    if server_info is not None and not isinstance(server_info, dict):
        return None
    cached_at = raw.get("cached_at")
    if cached_at is not None and not isinstance(cached_at, str):
        return None
    instructions = raw.get("instructions")
    if instructions is not None and not isinstance(instructions, str):
        return None
    has_resources = raw.get("has_resources", False)
    if not isinstance(has_resources, bool):
        return None
    has_prompts = raw.get("has_prompts", False)
    if not isinstance(has_prompts, bool):
        return None
    raw_tools = raw.get("tools")
    if not isinstance(raw_tools, list):
        return None
    parsed_tools = []
    for item in raw_tools:
        tool = deserialize_tool(item)
        if tool is None:
            return None
        parsed_tools.append(tool)
    return CachedServer(
        fingerprint=fingerprint,
        protocol_version=protocol_version,
        server_info=dict(server_info) if server_info is not None else None,
        tools=tuple(parsed_tools),
        cached_at=cached_at,
        instructions=instructions,
        has_resources=has_resources,
        has_prompts=has_prompts,
    )


def _read_raw(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    fmt = data.get(paths.FILE_FORMAT_KEY)
    if type(fmt) is not int or fmt < 1 or fmt > FILE_FORMAT:
        return None
    servers = data.get("servers")
    if not isinstance(servers, dict):
        return None
    return data


def read_cache(path):
    """Leniently load valid CachedServer records from disk; empty dict on miss."""
    data = _read_raw(path)
    if data is None:
        return {}
    found = {}
    for name, raw in data["servers"].items():
        if not isinstance(name, str) or not name:
            continue
        parsed = _parse_server_record(raw)
        if parsed is not None:
            found[name] = parsed
    return found


def _same_content(existing, payload):
    if not isinstance(existing, dict):
        return False
    return (
        existing.get("fingerprint") == payload["fingerprint"]
        and existing.get("protocol_version") == payload["protocol_version"]
        and existing.get("server_info") == payload["server_info"]
        and existing.get("tools") == payload["tools"]
        and existing.get("instructions") == payload["instructions"]
        and existing.get("has_resources", False) == payload["has_resources"]
        and existing.get("has_prompts", False) == payload["has_prompts"]
    )


def _now_iso():
    return datetime.now(TORONTO_OFFSET).isoformat(timespec="seconds")


def save_server(
    path, name, entry, listing, protocol_version, server_info, *,
    should_write=None, instructions=None, has_resources=False, has_prompts=False,
):
    """Atomically save one server's cached tools if content changed; True if written."""
    target = Path(path)
    payload = {
        "fingerprint": entry_fingerprint(entry),
        "protocol_version": protocol_version,
        "server_info": server_info,
        "tools": [serialize_tool(tool) for tool in listing],
        "instructions": instructions,
        "has_resources": bool(has_resources),
        "has_prompts": bool(has_prompts),
    }
    with paths.changing(target):
        if should_write is not None and not should_write():
            return False
        data = _read_raw(target)
        if data is None:
            data = {paths.FILE_FORMAT_KEY: FILE_FORMAT, "servers": {}}
        servers = data["servers"]
        if _same_content(servers.get(name), payload):
            return False
        servers[name] = {**payload, "cached_at": _now_iso()}
        encoded = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
        paths.write_whole(target, encoded, mode=0o600)
        return True


def remove_server(path, name):
    """Remove one server from the disk cache if present; True if written."""
    target = Path(path)
    if not target.exists():
        return False
    with paths.changing(target):
        data = _read_raw(target)
        if data is None or name not in data["servers"]:
            return False
        del data["servers"][name]
        encoded = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
        paths.write_whole(target, encoded, mode=0o600)
        return True
