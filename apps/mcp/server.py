"""ZERO's stdio MCP server. An initialized connection has a dedicated caller identity."""

import json
import os
import re
import secrets
import sys
import threading
from functools import cache

import operating_system
import paths
from core import prompts
from apps.mcp.prompts import PROMPTS, advertised
from client.connection import Connection, NotRunning, ProtocolError
from paths import Paths, changelog_version

SOURCE = "mcp"
MAX_CALLS = 16
ERRORS = (ValueError, LookupError, ProtocolError, NotRunning)
prompts.configure(paths.system_prompts_dir, paths.read_bounded_inside)
HANDSHAKE_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
STATELESS_VERSIONS = ("2026-07-28",)
# A stateless request's `_meta` keys, and its client capabilities
VERSION_KEY = "io.modelcontextprotocol/protocolVersion"
CAPABILITIES_KEY = "io.modelcontextprotocol/clientCapabilities"
SERVER_INFO_KEY = "io.modelcontextprotocol/serverInfo"
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
UNSUPPORTED_VERSION = -32022
TOOL_NAMES = tuple(PROMPTS.tools)


@cache
def client_class():
    # Initializing a transport only needs the protocol version and prose.
    # Bind the shipped contract before listing or using any tools.
    from client.zero_client import ZeroClient

    for name in TOOL_NAMES:
        PROMPTS.bind(getattr(ZeroClient, name), ("self",))
    return ZeroClient


class McpError(Exception):
    """A JSON-RPC error: its code, its message, and data where it has some."""

    def __init__(self, code, message, data=None):
        super().__init__(message)
        self.code = code
        self.data = data


def is_notification(message):
    return isinstance(message, dict) and "id" not in message


class McpServer:
    """One stdio endpoint. Discovery is independent of the local runtime."""

    def __init__(self, tools, release=None, *, on_initialize=None):
        self.tools = tools
        self.release = release or changelog_version() or "unknown"
        self._on_initialize = on_initialize

    def server_info(self):
        return {"name": "zero", "title": "Z.E.R.O.", "version": self.release}

    def capabilities(self):
        return {"tools": {"listChanged": False}}

    def answer(self, message):
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return failure(None, McpError(INVALID_REQUEST,
                                          "not a JSON-RPC 2.0 message"))
        if "method" not in message:
            # A response to a request of ours: there are none
            return None
        msg_id = message.get("id")
        if is_notification(message):
            return None
        try:
            return {"jsonrpc": "2.0", "id": msg_id,
                    "result": self.result(message)}
        except McpError as error:
            return failure(msg_id, error)
        except Exception as error:
            print(f"ZERO's MCP server: {type(error).__name__}: {error}",
                  file=sys.stderr)
            return failure(msg_id, McpError(INTERNAL_ERROR, "internal error"))

    def result(self, message):
        method = message.get("method")
        params = message.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            raise McpError(INVALID_PARAMS, "params is an object")
        meta = params.get("_meta")
        if method == "initialize":
            return self.initialized(params)
        stateless = isinstance(meta, dict) and VERSION_KEY in meta
        version = None
        if stateless or method == "server/discover":
            version = self.stateless_version(params)
        if method == "server/discover":
            return {"supportedVersions": [*STATELESS_VERSIONS],
                    "capabilities": self.capabilities(),
                    "instructions": PROMPTS.text("instructions"), "ttlMs": 0,
                    "cacheScope": "private", "resultType": "complete",
                    "_meta": {SERVER_INFO_KEY: self.server_info()}}
        if method == "ping":
            return {}
        if method == "tools/list":
            client_class()
            with prompts.using(prompts.snapshot(owners=(PROMPTS,))):
                listed = {"tools": advertised(operating_system.probe().sandbox)}
            if version is not None:
                listed.update(ttlMs=0, cacheScope="private",
                              resultType="complete")
            return listed
        if method == "tools/call":
            return self.called(params, version)
        raise McpError(METHOD_NOT_FOUND, f"method not found: {method}")

    def initialized(self, params):
        """The handshake's answer: the client's version where this server
        answers it, else its newest (the client then decides)."""
        if self._on_initialize is not None:
            self._on_initialize(params)
        asked = params.get("protocolVersion")
        version = (asked if asked in HANDSHAKE_VERSIONS
                   else HANDSHAKE_VERSIONS[-1])
        return {"protocolVersion": version,
                "capabilities": self.capabilities(),
                "serverInfo": self.server_info(),
                "instructions": PROMPTS.text("instructions")}

    def stateless_version(self, params):
        meta = params.get("_meta")
        if not isinstance(meta, dict):
            raise McpError(INVALID_PARAMS, "params._meta must be an object "
                           f"carrying {VERSION_KEY!r} and {CAPABILITIES_KEY!r}")
        missing = [key for key in (VERSION_KEY, CAPABILITIES_KEY)
                   if key not in meta]
        if missing:
            raise McpError(INVALID_PARAMS, "params._meta is missing "
                           + ", ".join(missing))
        version = meta[VERSION_KEY]
        if not isinstance(version, str):
            raise McpError(INVALID_PARAMS, "the protocol version is a string")
        if version not in STATELESS_VERSIONS:
            raise McpError(UNSUPPORTED_VERSION,
                           f"unsupported protocol version {version}",
                           {"supported": [*STATELESS_VERSIONS],
                            "requested": version})
        return version

    def called(self, params, version):
        """A tool's result: its reply as text, and as data from 2025-06-18
        on; a tool's error as an error result the calling model reads."""
        name = params.get("name")
        arguments = params.get("arguments")
        if arguments is None:
            arguments = {}
        if name not in TOOL_NAMES:
            raise McpError(INVALID_PARAMS, f"unknown tool: {name}")
        if not isinstance(arguments, dict):
            raise McpError(INVALID_PARAMS, "a tool's arguments are an object")
        tools = self.tools()
        try:
            reply = call_tool(tools, name, arguments)
        except ERRORS as error:
            done = {"content": [{"type": "text", "text": str(error)}],
                    "isError": True}
        else:
            done = {"content": [{"type": "text",
                                 "text": json.dumps(reply, ensure_ascii=False, separators=(",", ":"))}],
                    "structuredContent": reply, "isError": False}
        if version is not None:
            done["resultType"] = "complete"
        return done


def call_tool(tools, name, arguments):
    """Only a declared tool can reach the local client."""
    from core.json_schema import arguments_problem

    client_class()
    schema = next(tool for tool in PROMPTS.mcp_tools() if tool["name"] == name)["inputSchema"]
    problem = arguments_problem(name, arguments, schema, False, builtin=True)
    if problem:
        raise ValueError(problem)
    if "mode" in schema["properties"]:
        host = operating_system.probe()
        mode = arguments.get("mode", schema["properties"]["mode"].get("default"))
        if problem := host.sandbox.unavailable(mode, arguments.get("network")):
            raise ValueError(f"confinement_unavailable: {problem}")
    return getattr(tools, name)(**arguments)


def failure(msg_id, error):
    body = {"code": error.code, "message": str(error)}
    if error.data is not None:
        body["data"] = error.data
    return {"jsonrpc": "2.0", "id": msg_id, "error": body}


def answer_text(server, text):
    """The reply to a JSON-RPC message or batch as it came in text, or None
    when nothing is owed (notifications only)."""
    try:
        message = json.loads(text)
    except ValueError:
        return failure(None, McpError(PARSE_ERROR, "invalid JSON"))
    return answer_message(server, message)


def answer_message(server, message):
    if isinstance(message, list):
        if not message:
            return failure(None, McpError(INVALID_REQUEST, "an empty batch"))
        replies = [server.answer(each) for each in message]
        replies = [reply for reply in replies if reply is not None]
        return replies or None
    return server.answer(message)


def _clean_mcp_label(raw):
    """Strip control chars and brackets, collapse whitespace, and disambiguate 'user'."""
    cleaned = "".join(
        " " if ord(ch) < 32 or ord(ch) == 127 or ch in "[]" else ch
        for ch in raw
    )
    cleaned = re.sub(r"\s+", " ", cleaned).strip()[:64]
    if not cleaned:
        return "MCP"
    if cleaned.casefold() == "user":
        return "Caller (User)"
    return cleaned


def stdio_actor_from_client_info(params, *, actor_id=None):
    """Derive a sanitized per-process caller Actor from stdio `initialize` clientInfo."""
    if not isinstance(params, dict):
        return None
    client_info = params.get("clientInfo")
    if not isinstance(client_info, dict):
        return None
    raw_name = client_info.get("name")
    if not isinstance(raw_name, str) or not raw_name.strip():
        return None
    label = _clean_mcp_label(raw_name)
    resolved_id = actor_id or f"mcp:stdio-{os.getpid()}"
    return {"kind": "caller", "id": resolved_id, "label": label}


def serve():
    """Each request can observe independently. An entire JSON reply uses one write lock."""
    paths = Paths()
    process_actor_id = f"mcp:stdio-{os.getpid()}-{secrets.token_hex(6)}"
    actor_lock = threading.Lock()
    current_actor = [{"kind": "caller", "id": process_actor_id, "label": "MCP"}]

    def ensure():
        # Discovery and initialization never boot the server or load its installer.
        from client.launcher import ensure_server
        return ensure_server(paths)

    # What the launcher reports goes to stderr: stdout is the protocol's
    base_connection = Connection(
        paths, ensure=ensure, source=SOURCE,
        actor=current_actor[0],
    )

    def bind_stdio_actor(params):
        if actor := stdio_actor_from_client_info(params, actor_id=process_actor_id):
            with actor_lock:
                current_actor[0] = actor

    def make_tools():
        with actor_lock:
            actor = current_actor[0]
        return client_class()(connection=base_connection.with_context(actor=actor))

    server = McpServer(make_tools, on_initialize=bind_stdio_actor)
    writing = threading.Lock()

    def answer(message):
        write(answer_message(server, message))

    def write(reply):
        if reply is None:
            return
        text = json.dumps(reply, ensure_ascii=False)
        with writing:
            sys.stdout.write(text + "\n")
            sys.stdout.flush()

    # Bound outstanding work as well as workers. Synchronous negotiation still
    # needs no connection. EOF drains admitted replies before stdio is closed.
    from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

    outstanding = set()
    with ThreadPoolExecutor(max_workers=MAX_CALLS, thread_name_prefix="mcp") as pool:
        for line in sys.stdin:
            if not line.strip():
                continue
            try:
                message = json.loads(line)
            except ValueError:
                write(failure(None, McpError(PARSE_ERROR, "invalid JSON")))
                continue
            # Finish negotiation in input order, including when a probe closes stdin.
            requests = message if isinstance(message, list) else [message]
            if any(isinstance(item, dict) and item.get("method") == "tools/call" for item in requests):
                if len(outstanding) == MAX_CALLS:
                    done, outstanding = wait(outstanding, return_when=FIRST_COMPLETED)
                    for future in done:
                        future.result()
                outstanding.add(pool.submit(answer, message))
            else:
                answer(message)
        for future in outstanding:
            future.result()
    return 0
