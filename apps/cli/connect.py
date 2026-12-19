"""Register and verify the local stdio command without starting an agent."""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import tomllib

from client.zero_client import ZeroClient
from paths import write_whole


TARGETS = ("claude", "codex", "antigravity", "cursor", "one")
ARGS = ["mcp", "serve"]


def choose_target():
    for index, name in enumerate(TARGETS, 1):
        print(f"  {index}. {name}")
    choice = input("Connect which app? ").strip().casefold()
    if choice in TARGETS:
        return choice
    if choice.isdecimal() and 1 <= int(choice) <= len(TARGETS):
        return TARGETS[int(choice) - 1]
    raise ValueError("Choose an app by number or name.")


def launcher(target):
    command = None if target == "one" else os.environ.get("ZERO_LAUNCHER")
    command = command or shutil.which("zero")
    if not command:
        raise ValueError("Install zero on PATH to connect this app.")
    return str(Path(command).absolute())


def discover(command):
    """Time a fresh launch including negotiation and tool discovery."""
    messages = [
        {"method": "initialize", "id": 1, "params": {
            "protocolVersion": "2025-11-25", "capabilities": {},
            "clientInfo": {"name": "zero connect", "version": "1"},
        }},
        {"method": "notifications/initialized"},
        {"method": "tools/list", "id": 2},
    ]
    data = "".join(json.dumps({"jsonrpc": "2.0", **message}) + "\n" for message in messages)
    start = time.monotonic()
    process = subprocess.run([command, *ARGS], input=data, text=True, encoding="utf-8",
                             capture_output=True, timeout=5)
    elapsed_ms = (time.monotonic() - start) * 1000
    try:
        hello, listing = (json.loads(line) for line in process.stdout.splitlines())
        names = [tool["name"] for tool in listing["result"]["tools"]]
        expected = {name for name in vars(ZeroClient) if not name.startswith("_")}
        if (process.returncode or hello["id"] != 1 or listing["id"] != 2
                or hello["result"]["serverInfo"]["name"] != "zero"
                or hello["result"]["protocolVersion"] != "2025-11-25"
                or len(names) != len(expected) or set(names) != expected):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise ValueError("The launcher failed ZERO's stdio handshake or tool discovery.") from None
    return elapsed_ms, len(names)


def config_path(target):
    home = Path.home()
    if target == "codex":
        return Path(os.environ.get("CODEX_HOME") or home / ".codex") / "config.toml"
    if target == "claude":
        folder = os.environ.get("CLAUDE_CONFIG_DIR")
        return (Path(folder) if folder else home) / ".claude.json"
    if target == "antigravity":
        return home / ".gemini/config/mcp_config.json"
    if target == "cursor":
        return home / ".cursor" / "mcp.json"
    raise ValueError("This app discovers zero on PATH.")


def unique_keys(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate keys in the app configuration.")
    return result


def registered(text, command, *, codex):
    if codex:
        config = tomllib.loads(text)
        key = "mcp_servers"
    else:
        config = json.loads(text, object_pairs_hook=unique_keys) if text else {}
        key = "mcpServers"
    if not isinstance(config, dict) or not isinstance(servers := config.setdefault(key, {}), dict):
        raise ValueError(f"Expected a {key} table.")
    entry = {"command": command, "args": ARGS}
    if "zero" in servers:
        current = servers["zero"]
        if (not isinstance(current, dict) or current.get("args") != ARGS
                or not isinstance(current.get("command"), str) or "url" in current):
            raise ValueError(f"Another registration already owns {key}.zero.")
        if current["command"] == command:
            return text
        current["command"] = command
        if codex:
            header = re.search(r"(?m)^[ \t]*\[mcp_servers\.zero\][ \t]*(?:#.*)?$", text)
            if header:
                suffix = text[header.end():]
                updated = text[:header.end()] + re.sub(
                    r"(?m)^([ \t]*command[ \t]*=[ \t]*).+$",
                    lambda match: match[1] + json.dumps(command, ensure_ascii=False), suffix, count=1,
                )
                if tomllib.loads(updated) == config:
                    return updated
            raise ValueError("Could not safely replace mcp_servers.zero.command.")
    else:
        servers["zero"] = entry
        if codex:
            updated = (text + ("\n\n" if text else "") + "[mcp_servers.zero]\n"
                       + f"command = {json.dumps(command, ensure_ascii=False)}\nargs = {json.dumps(ARGS)}\n")
            if tomllib.loads(updated) != config:
                raise ValueError("Could not safely add mcp_servers.zero.")
            return updated
    return json.dumps(config, indent=2, ensure_ascii=False, allow_nan=False) + "\n"


def register(path, command):
    try:
        before = path.read_bytes().decode("utf-8")
    except FileNotFoundError:
        before = ""
    after = registered(before, command, codex=path.suffix == ".toml")
    if after != before:
        write_whole(path, after, mode=0o600, force_mode=True)


def connect(target):
    try:
        target = target or choose_target()
        command = launcher(target)
        elapsed_ms, count = discover(command)
        location = "PATH"
        if target != "one":
            location = config_path(target)
            register(location, command)
        print(f"{target} · {location} · {command} mcp serve · {count} tools in {elapsed_ms:.1f} ms")
        return 0
    except (EOFError, OSError, ValueError, subprocess.TimeoutExpired) as error:
        print(f"zero connect: {error}", file=sys.stderr)
        return 1
