"""The door to the user's MCP servers (McpServers): one per ZERO server,
made by the service, handed to each session it builds (design rule 3: what
is found at run time comes through a declared door). At boot it reads the
user's list and durable schema cache into IDLE servers without spawning any
process, HTTP client, or event-loop thread. Each server starts lazily on its
first authorized tool call on one background thread running the MCP SDK's
event loop, so starting, listing and calling block no session and no request
(rule 12); a session's call waits on that loop for its own answer only, a
stop at hand.

A server's life: idle (cached tools offered without a running process),
starting, ready (live tools offered and cached on disk), or failed (its error
and its last words on stderr kept). An idle server with no in-flight calls
closes cleanly back to idle after its idle window without interrupting open
work, keeping its cached tools offered. A ready server that goes away marks
gone without eagerly respawning; its tools stay offered, and the next call
starts it again and goes to the new one (Pi's and OpenClaw's way); a call is
never sent twice, since its server may have done it. A server that lists new
tools (`notifications/tools/list_changed`) is listed again and cached. At
ZERO's server's stop, each running server is closed as the SDK closes it: its
input closed, then SIGTERM, then SIGKILL, each after 2 s, its whole process
tree, while preserving the disk schema cache across restarts.

What a session sends of the tools with its requests: each server's whole,
in the list's order, while it fits what is left of TOOLS_PERCENT of the
line; a server that doesn't fit is skipped, its tools reachable all the
same through a search (found_tools/, core's `deferred`), so a server's tools
are either all sent or all found. A server's `tools` names the ones to
offer at all.
"""

import asyncio
import codecs
import concurrent.futures
import hashlib
import html
from components.mcp_servers.prompts import PROMPTS
import json
import os
import threading
import time
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path


from operating_system import stdio_entry
import paths
from core import json_schema, tools
from core.control import Stopped
from core.hooks import Deny, Hook
from core.tools import ERROR, Result
from components.mcp_servers import adapter, auth as mcp_auth, cache, listed
from components.mcp_servers.stdio import Launch, stdio_client
from components.sandbox.sandbox import Sandbox, Unsandboxed

# The share of a session's line its servers' tools sent with each request
# may take, in characters at the token a byte ZERO's own files count (the
# skills' list takes 2%); the rest are found through a search
TOOLS_PERCENT = 5
# Whose a server's tools are, as a search's listing and answer say it
SOURCE = "the MCP server {server}"
# A server's last words on stderr kept, in characters (Pi keeps 2,000)
STDERR_CHARS = 2000
STDERR_DRAIN_SECONDS = 0.25
# Maximum pages per inventory request
PAGES_MOST = 100
# How often a waiting call looks at the turn's stop, in seconds
LOOK_SECONDS = 0.1
# What a waiting call allows beyond its server's own clock, in seconds
BACKSTOP_SECONDS = 5
# How long ZERO's stop gives the servers to close: the SDK's 2 s for its
# input, 2 s after SIGTERM, 2 s to reap
CLOSE_SECONDS = 7
IDLE, STARTING, READY, FAILED, GONE, STOPPED = (
    "idle", "starting", "ready", "failed", "gone", "stopped",
)
# What an ask says a call crosses (asks.py): the server runs outside
FACT = ("The tool is the MCP server {server}'s: it runs in that server's own "
        "process, outside the sandbox.")
CROSSING_RULE = "mcp_server"
NOT_LISTED = "the MCP server {server} isn't listed now"
NOT_RUNNING = "the MCP server {server} isn't running: {why}"
GONE_NOW = ("the MCP server {server} went away during the call ({why}), so "
            "its outcome is unknown; ZERO starts it again, and a call made "
            "again goes to the new one")
TIMED_OUT = "no answer in {seconds:g} s (its call_seconds or mcp_call_seconds)"
UNPROBED_TOOL = object()
UNPROBED_DESCRIPTION = PROMPTS.text("unprobed")
NOT_OFFERED = "this server doesn't offer that tool"
CHANGED_TOOL = (
    "The tool changed while this call was checked; nothing ran. "
    "A new call uses its current definition."
)
INSTRUCTIONS_CHARS = 4_000


_INNER_ENV_LOADER = "\n".join((
    "import json, os, sys",
    "buf = bytearray()",
    "while True:",
    "    chunk = os.read(0, 1)",
    "    if not chunk:",
    "        sys.exit(1)",
    "    if chunk == b'\\n':",
    "        break",
    "    buf.extend(chunk)",
    "data = json.loads(buf.decode('utf-8'))['params']['env']",
    "env = {**os.environ, **data}",
    stdio_entry(),
))


@asynccontextmanager
async def _sandboxed_env_transport(params, resolved_env, errlog):
    from mcp import types as mcp_types
    from mcp.shared.message import SessionMessage

    async with stdio_client(params, errlog=errlog) as (read_stream, write_stream):
        await write_stream.send(
            SessionMessage(
                mcp_types.JSONRPCNotification(
                    jsonrpc="2.0",
                    method="zero/sandbox_env",
                    params={"env": resolved_env},
                )
            )
        )
        yield read_stream, write_stream


def _mcp_http_client_factory(headers=None, timeout=None, auth=None):
    from mcp.shared._httpx_utils import create_mcp_http_client

    client = create_mcp_http_client(headers=headers, timeout=timeout, auth=auth)
    client.follow_redirects = False
    client.max_redirects = 0
    return client


def _server_target_signature(entry):
    if entry is None:
        return "missing"
    return f"server:{int(entry.sandboxed)}:{cache.entry_approval_digest(entry)}"


def add_entry_signature(entry):
    return f"add:{int(entry.sandboxed)}:{cache.entry_approval_digest(entry)}"


def add_mcp_fact(entry, args):
    """Exact approval fact text shown to the user for an add_mcp_server call."""
    if entry.url:
        where = f"remote {entry.transport} at {entry.url}"
    else:
        boundary = (
            "in the read-only sandbox"
            if entry.sandboxed
            else "outside the sandbox"
        )
        where = f"command {entry.where()} ({boundary})"
    if (args or {}).get("from_agent"):
        source = args.get("source_name") or entry.name
        where = f"{where}, copied from {args['from_agent']} ({source})"
    return (
        f"Adds MCP server {entry.name} ({where}) to ZERO's list and probes it once "
        "to cache its tools, resources, prompts, and instructions."
    )


def _tool_signature(tool_name, tool):
    return (
        tool_name,
        tool.description,
        cache.canonical_json(tool.input_schema),
        cache.canonical_json(tool.output_schema),
    )


def _tool_signature_hash(server, expected_tool):
    fingerprint = cache.entry_approval_digest(server.entry)
    if expected_tool is UNPROBED_TOOL:
        return f"unprobed:{int(server.sandbox is not None)}:{fingerprint}"
    payload = [server.sandbox is not None, fingerprint, *expected_tool]
    return hashlib.sha256(cache.canonical_json(payload).encode("utf-8")).hexdigest()


class IncompleteInventory(ValueError):
    """A partial listing cannot replace a complete generation."""


async def inventory(fetch, kind, seconds=None):
    found = []
    seen = set()
    cursor = None
    for _ in range(PAGES_MOST):
        page = await asyncio.wait_for(fetch(cursor=cursor), seconds)
        found.extend(getattr(page, kind) or ())
        cursor = page.next_cursor
        if cursor is None:
            return found
        if not isinstance(cursor, str) or cursor in seen:
            raise IncompleteInventory(f"Incomplete MCP {kind} listing: invalid or repeated cursor.")
        seen.add(cursor)
    raise IncompleteInventory(f"Incomplete MCP {kind} listing: server has more than {PAGES_MOST} pages.")


class McpSessionHook(Hook):
    """Inject attributed MCP server instructions and pin reviewed tool signatures."""

    def __init__(self, tool_context=None):
        self.tool_context = tool_context

    def deferred_sources(self, session):
        door = session.tool_context.get("mcp_servers")
        if door is None:
            return ()
        with door.lock:
            return tuple(name for name, server in door.servers.items()
                         if server.configured_tools and server.state != STOPPED)

    def system_prompt(self, session):
        if session.tool_context.get("allowed_tools") == frozenset():
            return None
        door = session.tool_context.get("mcp_servers")
        if door is None:
            return None
        network = session.tool_context.get("network", "on")
        blocks = door.instruction_blocks(network)
        if not blocks:
            return None
        rendered = []
        for server_name, raw_text in blocks:
            text = raw_text.strip()
            if len(text) > INSTRUCTIONS_CHARS:
                text = text[:INSTRUCTIONS_CHARS]
            rendered.append(
                PROMPTS.text("server_instructions",
                    server=html.escape(server_name),
                    instructions=html.escape(text, quote=False),
                )
            )
        return "\n" + PROMPTS.text("instructions", blocks="\n".join(rendered)) + "\n\n"

    def before_tool(self, call):
        entry = call.tool_entry
        mcp_meta = entry["metadata"].get("mcp_servers") if entry is not None else None
        saved_sig = call.notes.get("mcp_tool_signature")
        if mcp_meta:
            current_sig = mcp_meta.get("signature")
            if saved_sig is None:
                call.notes["mcp_tool_signature"] = current_sig
                return None
            if saved_sig != current_sig:
                return Deny(CHANGED_TOOL)
            return None
        if entry is not None and entry["metadata"].get("mcp_server_target"):
            if call.error:
                return None
            door = (self.tool_context or {}).get("mcp_servers")
            server_name = (call.args or {}).get("server")
            target = (
                door.entry_of(server_name)
                if (door is not None and isinstance(server_name, str))
                else None
            )
            current_sig = _server_target_signature(target)
            if saved_sig is None:
                call.notes["mcp_tool_signature"] = current_sig
                return None
            if saved_sig != current_sig:
                return Deny(CHANGED_TOOL)
            return None
        if entry is not None and entry["metadata"].get("mcp_add_target"):
            if call.error:
                return None
            saved_add_sig = call.notes.get("mcp_add_signature")
            rule = call.notes.get("rule")
            has_add_rule = isinstance(rule, dict) and rule.get("rule") == "add_mcp_server"
            if saved_add_sig == "unapproved_non_interactive":
                return None if has_add_rule else Deny(CHANGED_TOOL)
            try:
                resolved, _ = listed.resolve_add_request(call.args or {})
            except ValueError:
                if saved_add_sig is not None:
                    if saved_add_sig != "missing":
                        return Deny(CHANGED_TOOL)
                    return None
                if has_add_rule:
                    return Deny(CHANGED_TOOL)
                call.notes["mcp_add_signature"] = "missing"
                return None
            current_add_sig = add_entry_signature(resolved)
            if saved_add_sig is None:
                if has_add_rule:
                    if rule.get("about") != add_mcp_fact(resolved, call.args or {}):
                        return Deny(CHANGED_TOOL)
                elif (
                    resolved.sandboxed
                    or (self.tool_context or {}).get("network", "on") == "on"
                ):
                    return Deny(CHANGED_TOOL)
                call.notes["mcp_add_signature"] = current_add_sig
                return None
            if saved_add_sig != current_add_sig:
                return Deny(CHANGED_TOOL)
            return None
        if saved_sig is not None or call.notes.get("mcp_add_signature") is not None:
            return Deny(CHANGED_TOOL)
        return None


McpToolVersionGuard = McpSessionHook


def _offered_signature(offered):
    return tuple(
        (model_name, _tool_signature(tool_name, tool))
        for model_name, (tool_name, tool) in offered.items()
    )


def _validate_live_args(model_name, tool, args):
    fitted = adapter.parameters(tool.input_schema)
    if fitted is None:
        return f"bad call to {model_name}: {json_schema.INVALID_ARGUMENT_SCHEMA}"
    return json_schema.arguments_problem(model_name, args, *fitted)


def _run_server_loop(loop):
    """Give pending calls on this private loop a bounded cancellation turn."""
    loop.run_forever()
    pending = asyncio.all_tasks(loop)
    if pending:
        for task in pending:
            task.cancel()
        loop.run_until_complete(asyncio.wait(pending, timeout=min(1.0, CLOSE_SECONDS)))


async def _cancel_task(task):
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


class Server:
    """One listed MCP server, as ZERO knows it now."""

    def __init__(self, entry, *, is_session_copy=False, owner_session=None, control_paths=None):
        self.entry = entry
        self.state = IDLE
        self.error = None
        self.client = None
        # The tools it offers, by the model's name: (the server's name,
        # its mcp Tool)
        self.tools = {}
        self.published = {}
        # Explicitly listed tool names registered as unprobed deferred placeholders
        # until the server is probed: model_name -> tool_name
        self.configured_tools = {}
        # Active notifications/tools/list_changed refresh (gen, task) pairs
        self.refresh_tasks = set()
        # Generation tagged if notifications/tools/list_changed arrived while STARTING
        self.refresh_pending_gen = None
        # What of its listing can't be offered, a line each
        self.notes = []
        self.protocol_version = None
        self.server_info = None
        self.instructions = None
        self.has_resources = False
        self.has_prompts = False
        self.is_session_copy = is_session_copy
        self.owner_session = owner_session
        self.active_sessions = {}
        self._stderr_lock = threading.Lock()
        self.stderr = ""
        self.started_at = None
        # Set when its start ends, either way; IDLE starts settled
        self.started = threading.Event()
        self.started.set()
        self.stopping = None
        self.future = None
        self.generation = 0
        self.in_flight = 0
        self.last_activity_at = 0.0
        self.idle_closing = False
        self.closing_done = threading.Event()
        self.closing_done.set()
        self.cached = False
        self.sandbox = (Sandbox(entry.cwd or os.getcwd(), no_changes=True,
                                control_paths=control_paths)
                        if entry.sandboxed else None)

    def append_stderr(self, chunk):
        """Keep only the diagnostic tail, including a partial last line."""
        with self._stderr_lock:
            self.stderr = (self.stderr + chunk[-STDERR_CHARS:])[-STDERR_CHARS:]

    def clear_stderr(self):
        with self._stderr_lock:
            self.stderr = ""

    def last_words(self):
        with self._stderr_lock:
            return self.stderr.strip()

    def network_allowed(self, network):
        return network == "on" or self.sandbox is not None

    def row(self, *, session_copies=0):
        """What the user sees of it (`zero mcp list`)."""
        return {
            **self.entry.shown(), "state": self.state, "error": self.error,
            "tools": len(self.tools), "protocol_version": self.protocol_version,
            "cached": self.cached, "instructions": self.instructions,
            "has_resources": self.has_resources, "has_prompts": self.has_prompts,
            "auth": self.entry.auth, "stateful": self.entry.stateful,
            "session_copies": session_copies,
        }


class McpServers:
    """The door. `listed_file()`: the user's list (listed.py); `limits`: the
    settings as they stand (mcp_start_seconds, mcp_call_seconds,
    mcp_idle_seconds)."""

    def __init__(self, listed_file, limits, version=None, cache_file=None,
                 custody_dir=paths.custody_dir):
        self.listed_file = listed_file
        self.limits = limits
        self.version = version or paths.changelog_version() or "0"
        self.cache_file = cache_file
        self.control_paths = None
        self.custody_dir = custody_dir
        self.servers = {}
        self.session_servers = {}
        self.notes = []
        self.lock = threading.Lock()
        self.loop = None
        self.thread = None
        self.reaper_task = None
        # The tools offered for a session's room: (line chars, change) ->
        # names, worked out again after any change
        self.changes = 0
        self.fits = {}

    def _custody_path(self):
        return Path(self.custody_dir() if callable(self.custody_dir) else self.custody_dir)

    def _cache_path(self):
        if self.cache_file is not None:
            raw = self.cache_file() if callable(self.cache_file) else self.cache_file
            return Path(raw)
        listed_path = Path(self.listed_file())
        if listed_path == paths.mcp_servers_file():
            return paths.mcp_schema_cache_file()
        return listed_path.with_name(f"{listed_path.stem}.cache.json")

    def _ensure_loop_locked(self):
        if self.loop is None:
            self.loop = asyncio.new_event_loop()
            self.thread = threading.Thread(
                target=_run_server_loop, args=(self.loop,), name="mcp-servers", daemon=True,
            )
            self.thread.start()
        return self.loop

    def _ensure_reaper_locked(self):
        if self.loop is None:
            return
        if self.reaper_task is not None and not self.reaper_task.done():
            return
        self.reaper_task = self.loop.create_task(self._reap_idle())

    # ------------------------------------------------------ start and stop

    def start(self):
        """Load listed servers and durable cached schemas into IDLE state
        without spawning processes, HTTP clients, or an event-loop thread."""
        found = listed.read(self.listed_file())
        self.notes = found.notes
        if not found.entries:
            return
        cached = cache.read_cache(self._cache_path())
        for entry in found.entries:
            server = Server(entry, control_paths=self.control_paths)
            record = cached.get(entry.name)
            matched = (
                record is not None
                and record.fingerprint == cache.entry_fingerprint(entry)
            )
            with self.lock:
                self.servers[entry.name] = server
                if matched:
                    server.protocol_version = record.protocol_version
                    server.server_info = record.server_info
                    server.instructions = record.instructions
                    server.has_resources = record.has_resources
                    server.has_prompts = record.has_prompts
                    server.cached = True
            if matched:
                self.offer(
                    server, record.tools, persist=False,
                    protocol_version=record.protocol_version,
                    server_info=record.server_info,
                    instructions=record.instructions,
                    has_resources=record.has_resources,
                    has_prompts=record.has_prompts,
                )
            elif entry.tools:
                self.offer_configured(server)

    def start_server(self, entry):
        """Start one server in the background; one by that name stops first."""
        self.stop_server(entry.name)
        server = Server(entry, control_paths=self.control_paths)
        with self.lock:
            self.servers[entry.name] = server
            self.launch(server)
        return server

    def probe_server(self, entry):
        """Start one server once to cache its tools, then close cleanly to
        IDLE (or keep FAILED with its error and stderr)."""
        self.stop_server(entry.name)
        server = Server(entry, control_paths=self.control_paths)
        wait_seconds = (entry.start_seconds or self.limits["mcp_start_seconds"]) + 1
        with self.lock:
            self.servers[entry.name] = server
            server.in_flight += 1
            gen = self.launch(server)
            started = server.started
        probe_held = True
        stopping = future = loop = closing_done = None
        close_to_idle = False
        remove_cache = False
        try:
            started.wait(wait_seconds)
            with self.lock:
                still_same = (
                    self.servers.get(entry.name) is server
                    and server.generation == gen
                )
                if still_same:
                    if server.state == READY and not server.idle_closing:
                        if server.in_flight == 1:
                            server.idle_closing = True
                            server.client = None
                            closing_done = threading.Event()
                            server.closing_done = closing_done
                            stopping, future = server.stopping, server.future
                            loop = self.loop
                            close_to_idle = True
                    elif server.state != READY:
                        if server.state == STARTING:
                            server.generation += 1
                            server.state = FAILED
                            server.error = self.failed_text(server, TimeoutError())
                            server.client = None
                            server.started.set()
                            stopping, future = server.stopping, server.future
                            server.stopping = None
                            server.future = None
                            loop = self.loop
                        remove_cache = True
                server.in_flight -= 1
                server.last_activity_at = time.monotonic()
                probe_held = False
        finally:
            if probe_held:
                with self.lock:
                    server.in_flight -= 1
                    server.last_activity_at = time.monotonic()
        if close_to_idle:
            try:
                self._close_handles(stopping, future, loop, CLOSE_SECONDS)
            finally:
                with self.lock:
                    if server.generation == gen and server.state != STOPPED:
                        server.generation += 1
                        server.state = IDLE
                        server.client = None
                        server.future = None
                        server.stopping = None
                        server.idle_closing = False
                    closing_done.set()
        elif remove_cache:
            if stopping is not None or future is not None:
                self._close_handles(stopping, future, loop, CLOSE_SECONDS)
            cache.remove_server(self._cache_path(), entry.name)
            if entry.tools:
                self.offer_configured(server)
        return server

    def launch(self, server):
        """Schedule a single-flight launch of `server`; caller holds `self.lock`."""
        old_stopping = server.stopping
        loop = self._ensure_loop_locked()
        if old_stopping is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(old_stopping.set)
            except RuntimeError:
                pass
        server.generation += 1
        gen = server.generation
        server.state = STARTING
        server.error = None
        server.client = None
        server.started.clear()
        server.started_at = time.time()
        server.clear_stderr()
        server.stopping = None
        server.refresh_pending_gen = None
        server.future = asyncio.run_coroutine_threadsafe(
            self.serve(server, gen), loop,
        )
        return gen

    def _close_handles(self, stopping, future, loop, seconds):
        loop_dead = loop is None or loop.is_closed()
        if stopping is not None and not loop_dead:
            try:
                loop.call_soon_threadsafe(stopping.set)
            except RuntimeError:
                loop_dead = True
        if future is not None:
            if loop_dead:
                if loop is None or not loop.is_closed():
                    future.cancel()
                return
            try:
                future.result(timeout=seconds)
            except Exception:
                if not loop.is_closed():
                    future.cancel()

    def stop_server(self, name, seconds=CLOSE_SECONDS, *, clear_cache=False):
        """Stop a server and all its session copies and take its tools back; False where none runs."""
        handles = []
        with self.lock:
            server = self.servers.pop(name, None)
            copies = [
                self.session_servers.pop(key)
                for key in list(self.session_servers)
                if key[0] == name
            ]
            loop = self.loop
            found = server is not None or bool(copies)
            if server is not None:
                server.generation += 1
                server.state = STOPPED
                server.client = None
                server.owner_session = None
                server.idle_closing = False
                server.started.set()
                server.closing_done.set()
                if server.stopping is not None or server.future is not None:
                    handles.append((server.stopping, server.future))
                server.stopping = None
                server.future = None
                self._publish_locked(server, ())
                server.configured_tools = {}
                self.changes += 1
                self.fits = {}
            for copy in copies:
                copy.generation += 1
                copy.state = STOPPED
                copy.client = None
                copy.idle_closing = False
                copy.started.set()
                copy.closing_done.set()
                if copy.stopping is not None or copy.future is not None:
                    handles.append((copy.stopping, copy.future))
                copy.stopping = None
                copy.future = None
        if found:
            for stopping, future in handles:
                self._close_handles(stopping, future, loop, seconds)
        if clear_cache:
            with self.lock:
                still_absent = name not in self.servers
            if still_absent:
                cache.remove_server(self._cache_path(), name)
        return found

    def credentials_changed(self, name, seconds=CLOSE_SECONDS):
        """Close stale running instances and clear prior errors when credentials change."""
        handles = []
        with self.lock:
            server = self.servers.get(name)
            copies = [
                self.session_servers.pop(key)
                for key in list(self.session_servers)
                if key[0] == name
            ]
            loop = self.loop
            if server is not None and server.state != STOPPED:
                server.error = None
                server.owner_session = None
                server.generation += 1
                if server.state in (STARTING, READY, FAILED, GONE):
                    server.state = IDLE
                    server.client = None
                    server.idle_closing = False
                    server.started.set()
                    server.closing_done.set()
                    if server.stopping is not None or server.future is not None:
                        handles.append((server.stopping, server.future))
                    server.stopping = None
                    server.future = None
            for copy in copies:
                copy.generation += 1
                copy.state = STOPPED
                copy.client = None
                copy.idle_closing = False
                copy.started.set()
                copy.closing_done.set()
                if copy.stopping is not None or copy.future is not None:
                    handles.append((copy.stopping, copy.future))
                copy.stopping = None
                copy.future = None
        for stopping, future in handles:
            self._close_handles(stopping, future, loop, seconds)

    def stop(self):
        """Every server closed, side by side, then the loop: ZERO's stop.
        Preserves the durable disk schema cache across restarts."""
        handles = []
        with self.lock:
            running = [*self.servers.values(), *self.session_servers.values()]
            self.servers = {}
            self.session_servers = {}
            loop = self.loop
            thread = self.thread
            reaper = self.reaper_task
            self.loop = None
            self.thread = None
            self.reaper_task = None
            self.changes += 1
            self.fits = {}
            for server in running:
                server.generation += 1
                server.state = STOPPED
                server.client = None
                server.owner_session = None
                server.idle_closing = False
                server.started.set()
                server.closing_done.set()
                if not server.is_session_copy:
                    self._publish_locked(server, ())
                    server.configured_tools = {}
                if server.stopping is not None or server.future is not None:
                    handles.append((server.stopping, server.future))
                server.stopping = None
                server.future = None
        if loop is None:
            return
        for stopping, _ in handles:
            if stopping is not None and not loop.is_closed():
                try:
                    loop.call_soon_threadsafe(stopping.set)
                except RuntimeError:
                    pass
        deadline = time.monotonic() + CLOSE_SECONDS
        for _, future in handles:
            if future is None:
                continue
            try:
                future.result(max(0.0, deadline - time.monotonic()))
            except Exception:
                future.cancel()
        if reaper is not None and not loop.is_closed():
            try:
                cancel_future = asyncio.run_coroutine_threadsafe(
                    _cancel_task(reaper), loop,
                )
            except RuntimeError:
                cancel_future = None
            if cancel_future is not None:
                try:
                    cancel_future.result(timeout=min(1.0, CLOSE_SECONDS))
                except Exception:
                    cancel_future.cancel()
        if not loop.is_closed():
            try:
                loop.call_soon_threadsafe(loop.stop)
            except RuntimeError:
                pass
        if thread is not None:
            thread.join(timeout=CLOSE_SECONDS)
        if not loop.is_running() and not loop.is_closed():
            loop.close()

    # ------------------------------------------------------ idle reaper

    async def _reap_idle(self):
        try:
            while True:
                due = []
                earliest = None
                now = time.monotonic()
                with self.lock:
                    for key, copy in list(self.session_servers.items()):
                        if (copy.in_flight == 0 and not copy.idle_closing
                                and copy.state in (IDLE, GONE, FAILED, STOPPED)):
                            del self.session_servers[key]
                    has_ready = False
                    all_servers = [*self.servers.values(), *self.session_servers.values()]
                    for server in all_servers:
                        if server.state != READY or server.idle_closing:
                            continue
                        has_ready = True
                        idle_seconds = (
                            server.entry.idle_seconds
                            or self.limits["mcp_idle_seconds"]
                        )
                        if server.in_flight > 0:
                            remaining = idle_seconds
                        else:
                            remaining = idle_seconds - (now - server.last_activity_at)
                        if server.in_flight == 0 and remaining <= 0:
                            server.idle_closing = True
                            server.client = None
                            server.closing_done = threading.Event()
                            due.append((
                                server, server.generation,
                                server.stopping, server.future,
                                server.closing_done,
                            ))
                        elif earliest is None or remaining < earliest:
                            earliest = remaining
                    if not has_ready and not due:
                        self.reaper_task = None
                        return
                if due:
                    await asyncio.gather(*(
                        self._finish_idle_close(
                            server, gen, stopping, future, closing_done,
                        )
                        for server, gen, stopping, future, closing_done in due
                    ))
                    continue
                delay = min(1.0, max(0.02, earliest if earliest is not None else 1.0))
                await asyncio.sleep(delay)
        except asyncio.CancelledError:
            with self.lock:
                if self.reaper_task is asyncio.current_task():
                    self.reaper_task = None
            raise

    async def _finish_idle_close(self, server, gen, stopping, future, closing_done):
        try:
            if stopping is not None:
                stopping.set()
            if future is not None:
                try:
                    await asyncio.wait_for(
                        asyncio.wrap_future(future), timeout=CLOSE_SECONDS,
                    )
                except (Exception, asyncio.CancelledError):
                    task = asyncio.current_task()
                    if task is not None and task.cancelling():
                        raise
                    if not future.done():
                        future.cancel()
        finally:
            with self.lock:
                if server.generation == gen and server.state != STOPPED:
                    server.generation += 1
                    server.state = IDLE
                    server.client = None
                    server.future = None
                    server.stopping = None
                    server.idle_closing = False
                    if server.is_session_copy:
                        if server.in_flight == 0:
                            key = (server.entry.name, server.owner_session)
                            if self.session_servers.get(key) is server:
                                del self.session_servers[key]
                    else:
                        if server.in_flight == 0:
                            server.owner_session = None
                closing_done.set()

    # ------------------------------------------------- a server's whole life

    async def serve(self, server, generation=None):
        """Start the server, list its tools, then hold it open until told to
        stop; what goes wrong is kept as its error."""
        stopping = asyncio.Event()
        with self.lock:
            gen = server.generation if generation is None else generation
            if server.generation != gen or server.state == STOPPED:
                server.started.set()
                return
            server.stopping = stopping
            if generation is None:
                server.started.clear()
        entry = server.entry
        start_seconds = entry.start_seconds or self.limits["mcp_start_seconds"]
        try:
            reader = StderrReader(server) if entry.transport == "stdio" else None
            try:
                await self.serve_once(server, gen, start_seconds, reader, stopping)
            except Exception:
                if reader is not None:
                    await reader.drain()
                raise
            finally:
                if reader is not None:
                    reader.done()
        except BaseException as error:
            with self.lock:
                if server.generation == gen and server.state != STOPPED:
                    if isinstance(error, asyncio.CancelledError) or stopping.is_set():
                        if not server.idle_closing:
                            server.state = STOPPED
                    else:
                        server.error = self.failed_text(server, error)
                        server.state = GONE if server.state == READY else FAILED
                        if not server.is_session_copy:
                            self.changes += 1
                            self.fits = {}
            if isinstance(error, (KeyboardInterrupt, SystemExit)):
                raise
        finally:
            with self.lock:
                if server.generation == gen:
                    server.client = None
                    server.started.set()

    async def serve_once(self, server, gen, start_seconds, reader, stopping):
        from mcp import Client
        from mcp.client.sse import sse_client
        from mcp.client.streamable_http import streamable_http_client
        from mcp.types import Implementation

        entry = server.entry
        start_deadline = time.monotonic() + start_seconds
        try:
            async with AsyncExitStack() as stack:
                resolved_env, resolved_headers, launch_command = await asyncio.to_thread(
                    mcp_auth.resolve_entry_launch, self._custody_path(), entry,
                )
                if reader is not None:
                    command = [launch_command, *entry.args]
                    if resolved_env:
                        command = [*paths.own_python(), "-c", _INNER_ENV_LOADER, *command]
                    box = server.sandbox or Unsandboxed(
                        entry.cwd or os.getcwd(), control_paths=self.control_paths,
                    )
                    # Configured values cross the private pipe only after the OS confines the child.
                    params = Launch(
                        box, command[0], tuple(command[1:]),
                        {"TMPDIR": box.private_tmp()} if server.sandbox else {}, entry.cwd,
                    )
                    if resolved_env:
                        transport = _sandboxed_env_transport(
                            params, resolved_env, reader.stream,
                        )
                    else:
                        transport = stdio_client(params, errlog=reader.stream)
                else:
                    oauth_auth = (
                        await asyncio.to_thread(
                            mcp_auth.build_http_auth, self._custody_path(), entry,
                        )
                        if entry.auth == "oauth"
                        else None
                    )
                    if entry.transport == "sse":
                        sse_timeout = max(
                            start_seconds,
                            entry.call_seconds or self.limits["mcp_call_seconds"],
                        )
                        transport = sse_client(
                            entry.url,
                            headers=resolved_headers,
                            timeout=sse_timeout,
                            auth=oauth_auth,
                            httpx_client_factory=_mcp_http_client_factory,
                        )
                    else:
                        http = await stack.enter_async_context(
                            _mcp_http_client_factory(
                                headers=resolved_headers, auth=oauth_auth,
                            )
                        )
                        transport = streamable_http_client(entry.url, http_client=http)

                async def heard(message):
                    # A notification, bare or in its wrapper
                    method = getattr(message, "method", None) or getattr(
                        getattr(message, "root", None), "method", None)
                    if method == "notifications/tools/list_changed":
                        self._schedule_refresh(server, gen)

                client = Client(
                    transport, read_timeout_seconds=start_seconds,
                    client_info=Implementation(name="zero", version=self.version),
                    message_handler=heard, cache=None,
                )
                remaining = start_deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError()
                await asyncio.wait_for(stack.enter_async_context(client), remaining)
                if reader is not None:
                    reader.spawned()
                protocol_version = client.protocol_version
                info = client.server_info
                server_info = (
                    None if info is None
                    else {"name": info.name, "version": info.version}
                )
                raw_instructions = getattr(client, "instructions", None)
                instructions = (
                    raw_instructions.strip()
                    if isinstance(raw_instructions, str) and raw_instructions.strip()
                    else None
                )
                caps = getattr(client, "server_capabilities", None)
                has_resources = bool(caps is not None and getattr(caps, "resources", None) is not None)
                has_prompts = bool(caps is not None and getattr(caps, "prompts", None) is not None)
                has_tools = caps is None or getattr(caps, "tools", None) is not None
                with self.lock:
                    if server.generation != gen or server.state == STOPPED:
                        return
                    server.client = client
                    server.protocol_version = protocol_version
                    server.server_info = server_info
                    server.instructions = instructions
                    server.has_resources = has_resources
                    server.has_prompts = has_prompts
                while True:
                    remaining = start_deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError()
                    with self.lock:
                        if server.generation != gen or server.state == STOPPED:
                            return
                        if server.refresh_pending_gen == gen:
                            server.refresh_pending_gen = None
                    listing = (
                        await asyncio.wait_for(self.listing(client), remaining)
                        if has_tools
                        else []
                    )
                    with self.lock:
                        if server.generation != gen or server.state == STOPPED:
                            return
                    self.offer(
                        server, listing, gen=gen, persist=False,
                        protocol_version=protocol_version, server_info=server_info,
                        instructions=instructions, has_resources=has_resources,
                        has_prompts=has_prompts,
                    )
                    await self._persist_cache_async(
                        server, gen, listing, protocol_version, server_info,
                        instructions=instructions, has_resources=has_resources,
                        has_prompts=has_prompts,
                    )
                    with self.lock:
                        if server.generation != gen or server.state == STOPPED:
                            return
                        if server.refresh_pending_gen == gen:
                            server.refresh_pending_gen = None
                            continue
                        server.state = READY
                        server.error = None
                        server.last_activity_at = time.monotonic()
                        server.started.set()
                        self._ensure_reaper_locked()
                        break
                await stopping.wait()
        finally:
            with self.lock:
                pending = [
                    task for task_gen, task in server.refresh_tasks
                    if task_gen == gen
                ]
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

    def _cache_write_valid(self, server, gen=None):
        with self.lock:
            return (
                self.servers.get(server.entry.name) is server
                and (gen is None or server.generation == gen)
                and server.state != STOPPED
            )

    def _schedule_refresh(self, server, gen):
        released = False
        task = None
        with self.lock:
            if (
                server.generation != gen
                or server.state == STOPPED
                or server.idle_closing
            ):
                return
            if server.state == STARTING:
                server.refresh_pending_gen = gen
                return
            if server.state != READY or server.client is None:
                return
            server.in_flight += 1

        def release():
            nonlocal released
            with self.lock:
                if released:
                    return
                released = True
                server.in_flight -= 1
                server.last_activity_at = time.monotonic()
                if task is not None:
                    server.refresh_tasks.discard((gen, task))

        try:
            task = asyncio.ensure_future(
                self.list_again(server, gen, release=release),
            )
        except BaseException:
            release()
            raise
        with self.lock:
            if not released:
                server.refresh_tasks.add((gen, task))
        task.add_done_callback(lambda _done: release())

    async def _persist_cache_async(
        self, server, gen, listing, protocol_version, server_info, *,
        instructions=None, has_resources=False, has_prompts=False,
    ):
        if server.is_session_copy:
            return
        with self.lock:
            if (
                self.servers.get(server.entry.name) is not server
                or (gen is not None and server.generation != gen)
                or server.state == STOPPED
            ):
                return
            cache_path = self._cache_path()
        await asyncio.to_thread(
            cache.save_server,
            cache_path, server.entry.name, server.entry,
            listing, protocol_version, server_info,
            should_write=lambda: self._cache_write_valid(server, gen),
            instructions=instructions,
            has_resources=has_resources,
            has_prompts=has_prompts,
        )
        with self.lock:
            if (
                self.servers.get(server.entry.name) is server
                and (gen is None or server.generation == gen)
                and server.state != STOPPED
            ):
                server.cached = True

    def failed_text(self, server, error):
        if isinstance(error, (TimeoutError, asyncio.TimeoutError)):
            seconds = (server.entry.start_seconds
                       or self.limits["mcp_start_seconds"])
            text = (f"it didn't start in {seconds:g} s (its start_seconds or "
                    "mcp_start_seconds)")
        else:
            text = adapter.reason(error)
        words = server.last_words()
        return f"{text}; its last words on stderr: {words}" if words else text

    async def listing(self, client):
        """Every tool the server lists, page by page."""
        return await inventory(client.list_tools, "tools")

    async def list_again(self, server, gen=None, *, release=None):
        """The server said its tools changed: listed again and offered."""
        own_release = release is None
        acquired = False
        try:
            with self.lock:
                if (
                    (gen is not None and server.generation != gen)
                    or server.state == STOPPED
                    or server.idle_closing
                ):
                    return
                client = server.client
                if client is None:
                    return
                if own_release:
                    server.in_flight += 1
                    acquired = True
                protocol_version = server.protocol_version
                server_info = server.server_info
                instructions = server.instructions
                has_resources = server.has_resources
                has_prompts = server.has_prompts
            try:
                listing = await self.listing(client)
            except Exception as error:
                with self.lock:
                    if gen is None or (server.generation == gen and server.state != STOPPED):
                        server.notes = [f"listing its tools again failed: "
                                        f"{adapter.reason(error)}"]
                return
            self.offer(
                server, listing, gen=gen, persist=False,
                protocol_version=protocol_version, server_info=server_info,
                instructions=instructions, has_resources=has_resources,
                has_prompts=has_prompts,
            )
            await self._persist_cache_async(
                server, gen, listing, protocol_version, server_info,
                instructions=instructions, has_resources=has_resources,
                has_prompts=has_prompts,
            )
        finally:
            if release is not None:
                release()
            elif acquired:
                with self.lock:
                    server.in_flight -= 1
                    server.last_activity_at = time.monotonic()

    # -------------------------------------------------------------- tools

    def _publish_locked(self, server, entries):
        """Commit a server's entire listing under its generation lock.

        The registry never calls a door under its lock. Identity checks keep
        an older door's shutdown from withdrawing a replacement's entries.
        """
        tools.add_found(entries, replacing=server.published)
        server.published = {entry["schema"]["function"]["name"]: entry for entry in entries}

    def offer_configured(self, server):
        """Register explicitly listed tool names as deferred placeholders so an
        uncached server can still be discovered and lazily started on first use."""
        configured_names = list(dict.fromkeys(server.entry.tools or ()))
        if not configured_names:
            return
        configured, entries = {}, []
        for tool_name in configured_names:
            model_name = adapter.tool_name(server.entry.name, tool_name)
            if model_name in configured:
                continue
            configured[model_name] = tool_name
            entries.append(self.configured_found_tool(server, model_name, tool_name))
        with self.lock:
            if (
                self.servers.get(server.entry.name) is not server
                or server.state == STOPPED
                or server.tools
            ):
                return
            self._publish_locked(server, entries)
            server.configured_tools = configured
            self.changes += 1
            self.fits = {}

    def offer(self, server, listing, *, gen=None, persist=True,
              protocol_version=None, server_info=None,
              instructions=None, has_resources=None, has_prompts=None):
        """The server's tools into core's registry, as found tools: those
        its entry names (every one without `tools`) whose arguments are an
        object's."""
        wanted = server.entry.tools
        offered, notes, entries = {}, [], []
        for tool in listing:
            if wanted is not None and tool.name not in wanted:
                continue
            fitted = adapter.parameters(tool.input_schema)
            if fitted is None:
                notes.append(f"{tool.name}: its arguments aren't an object's, "
                             "which the model's API takes; left out")
                continue
            name = adapter.tool_name(server.entry.name, tool.name)
            schema, extra = fitted
            offered[name] = (tool.name, tool)
            if not server.is_session_copy:
                entries.append(self.found_tool(server, name, tool, schema, extra))
        if wanted is not None:
            missing = sorted(set(wanted) - {t.name for t in listing})
            if missing:
                notes.append("its entry names tools it doesn't list: "
                             + ", ".join(missing))
        if server.is_session_copy:
            with self.lock:
                if gen is not None and (server.generation != gen or server.state == STOPPED):
                    return
                server.tools = offered
                server.notes = notes
                if protocol_version is not None:
                    server.protocol_version = protocol_version
                if server_info is not None:
                    server.server_info = server_info
                if instructions is not None:
                    server.instructions = instructions
                if has_resources is not None:
                    server.has_resources = bool(has_resources)
                if has_prompts is not None:
                    server.has_prompts = bool(has_prompts)
            return
        new_sig = _offered_signature(offered)
        with self.lock:
            if (server.state == STOPPED or self.servers.get(server.entry.name) is not server
                    or gen is not None and server.generation != gen):
                return
            pv = server.protocol_version if protocol_version is None else protocol_version
            info = server.server_info if server_info is None else server_info
            inst = server.instructions if instructions is None else instructions
            res_flag = server.has_resources if has_resources is None else bool(has_resources)
            prompt_flag = server.has_prompts if has_prompts is None else bool(has_prompts)
            found = tools.found_snapshot()
            same_offered = (
                not server.configured_tools
                and _offered_signature(server.tools) == new_sig
                and server.notes == notes
                and all(found.get(name) is entry for name, entry in server.published.items())
                and offered.keys() == server.published.keys()
            )
            if not same_offered:
                self._publish_locked(server, entries)
                server.tools = offered
                server.configured_tools = {}
                server.notes = notes
                self.changes += 1
                self.fits = {}
            server.protocol_version = pv
            server.server_info = info
            server.instructions = inst
            server.has_resources = res_flag
            server.has_prompts = prompt_flag
        if persist:
            cache.save_server(
                self._cache_path(), server.entry.name, server.entry,
                listing, pv, info,
                should_write=lambda: self._cache_write_valid(server, gen),
                instructions=inst,
                has_resources=res_flag,
                has_prompts=prompt_flag,
            )
            with self.lock:
                if (
                    self.servers.get(server.entry.name) is server
                    and (gen is None or server.generation == gen)
                    and server.state != STOPPED
                ):
                    server.cached = True

    def withdraw(self, server):
        with self.lock:
            self._publish_locked(server, ())
            server.tools = {}
            server.configured_tools = {}
            self.changes += 1
            self.fits = {}

    def changed(self):
        with self.lock:
            self.changes += 1
            self.fits = {}

    def _tool_metadata(self, server, name, tool_name, signature):
        server_name = server.entry.name

        def crossing(args, context):
            if server.sandbox is not None or not server.network_allowed((context or {}).get("network", "on")):
                return None
            # No reason argument: the fact is the ask's whole reason
            return {
                "rule": CROSSING_RULE,
                "fact": FACT.format(server=server_name),
                "plan_digest": signature,
            }

        def server_grant_words(grant):
            names = ", ".join(grant["mcp_servers"])
            return f"all tools of the MCP servers {names}"

        def tool_grant_words(grant):
            names = ", ".join(grant["tools"])
            return f"the MCP tools {names}"

        return {
            "mcp_servers": {
                "signature": signature,
            },
            "found_tools": {
                "source": SOURCE.format(server=server_name),
                "name_at_source": tool_name,
            },
            "permissions": {
                "crossing": crossing,
                "crossing_uses_context": True,
                "needs_permission": lambda args: server.sandbox is None,
                "grant": {
                    "field": "mcp_servers",
                    "of": lambda args: [server_name],
                    "words": server_grant_words,
                    "across_tools": True,
                    "previous": {
                        "field": "tools",
                        "of": lambda args: [name],
                        "words": tool_grant_words,
                    },
                },
            },
        }

    def configured_found_tool(self, server, name, tool_name):
        """An explicitly listed tool registered as a deferred placeholder before
        first probe."""
        server_name = server.entry.name
        signature = _tool_signature_hash(server, UNPROBED_TOOL)

        def run(args, context):
            door = context.get("mcp_servers")
            if door is None:
                return Result(ERROR + NOT_LISTED.format(server=server_name),
                              failed=True)
            return door.call(server_name, tool_name, args, context.get("stop"),
                             expected=server, expected_tool=UNPROBED_TOOL,
                             network=context.get("network", "on"),
                             session_id=context.get("session_id"))

        return tools.found_tool(
            name, adapter.description(server_name, UNPROBED_DESCRIPTION,
                                      server.sandbox is not None),
            {"type": "object", "properties": {}},
            run, ready=lambda context: False,
            reachable=lambda context: self.reaches_configured(name, context),
            extra_arguments=True,
            metadata=self._tool_metadata(server, name, tool_name, signature),
        )

    def found_tool(self, server, name, tool, schema, extra):
        """The tool as core's registry offers it (tools.found_tool)."""
        server_name, tool_name = server.entry.name, tool.name
        expected_tool = _tool_signature(tool_name, tool)
        signature = _tool_signature_hash(server, expected_tool)

        def run(args, context):
            door = context.get("mcp_servers")
            if door is None:
                return Result(ERROR + NOT_LISTED.format(server=server_name),
                              failed=True)
            return door.call(server_name, tool_name, args, context.get("stop"),
                             expected=server, expected_tool=expected_tool,
                             network=context.get("network", "on"),
                             session_id=context.get("session_id"))

        return tools.found_tool(
            name, adapter.description(server_name, tool.description,
                                      server.sandbox is not None), schema,
            run, ready=lambda context: self.offers(name, context),
            reachable=lambda context: self.reaches(name, context),
            extra_arguments=extra,
            output_schema=tool.output_schema,
            metadata=self._tool_metadata(server, name, tool_name, signature),
        )

    def reaches_configured(self, name, context):
        """Whether an unprobed explicitly listed tool is deferred-reachable."""
        if context.get("mcp_servers") is not self:
            return False
        network = context.get("network", "on")
        with self.lock:
            key = ("configured", self.changes, network == "on")
            if key not in self.fits:
                self.fits[key] = frozenset(
                    tool_name for server in self.servers.values()
                    if server.network_allowed(network) and server.configured_tools
                    and server.state != STOPPED
                    for tool_name in server.configured_tools
                )
            return name in self.fits[key]

    def offers(self, name, context):
        """Whether a session sends the tool with its requests now: it can
        reach it (`reaches`), and its server fits the session's room."""
        if not self.reaches(name, context):
            return False
        line_chars = context.get("line_chars")
        room = line_chars() * TOOLS_PERCENT // 100 if line_chars else None
        return name in self.fitting(room, context.get("network", "on"),
                                    context.get("deferred_sources", ()))

    def reaches(self, name, context):
        """Whether a session can call the tool now: its door is this one, and
        its server is idle, ready, or gone to start lazily at the call."""
        if context.get("mcp_servers") is not self:
            return False
        return name in self.offered_names(context.get("network", "on"))

    def offered_names(self, network="on"):
        """Every tool of the servers that are not stopped: cached tools stay
        offered so the next call starts or retries the server lazily."""
        with self.lock:
            key = ("all", self.changes, network == "on")
            if key not in self.fits:
                self.fits[key] = frozenset(
                    name for server in self.servers.values()
                    if server.network_allowed(network) and server.tools
                    and server.state != STOPPED
                    for name in server.tools)
            return self.fits[key]

    def fitting(self, room, network="on", deferred_sources=()):
        """The names sent within `room` characters (None: no bound): each
        server's tools whole, in the list's order, while their schemas fit
        what is left; a server that doesn't fit is skipped."""
        with self.lock:
            key = (room, self.changes, network == "on", deferred_sources)
            if key in self.fits:
                return self.fits[key]
            found = tools.found_snapshot()
            names, used = set(), 0
            for server in self.servers.values():
                if (server.entry.name in deferred_sources or not server.network_allowed(network)
                        or not server.tools or server.state == STOPPED):
                    continue
                own = [name for name in server.tools if name in found]
                size = sum(
                    len(json.dumps(found[name]["schema"],
                                   ensure_ascii=False))
                    for name in own)
                if room is not None and used + size > room:
                    continue
                names.update(own)
                used += size
            self.fits[key] = frozenset(names)
            return self.fits[key]

    # --------------------------------------------------------------- calls

    def instruction_blocks(self, network="on"):
        """(server_name, instructions) for reachable non-stopped servers."""
        with self.lock:
            return [
                (server.entry.name, server.instructions)
                for server in self.servers.values()
                if server.state != STOPPED
                and server.network_allowed(network)
                and server.instructions
                and server.instructions.strip()
                and (server.tools or server.configured_tools
                     or server.has_resources or server.has_prompts)
            ]

    def capability_servers(self, capability, network="on"):
        """Reachable non-stopped server names advertising `resources` or `prompts`."""
        attr = "has_resources" if capability == "resources" else "has_prompts"
        with self.lock:
            return [
                server.entry.name
                for server in self.servers.values()
                if server.state != STOPPED
                and server.network_allowed(network)
                and getattr(server, attr)
            ]

    def entry_of(self, name):
        """The Entry for a listed non-stopped server, or None."""
        with self.lock:
            server = self.servers.get(name)
            if server is None or server.state == STOPPED:
                return None
            return server.entry

    def _plan_target_locked(self, primary, server_name, session_id=None):
        """Plan target selection while holding `self.lock` without constructing `Server`."""
        if primary is None or session_id is None:
            return primary, None
        key = (server_name, session_id)
        existing = self.session_servers.get(key)
        if existing is not None and existing.state != STOPPED:
            return existing, None
        has_other_in_flight = (
            primary.in_flight > 0
            and any(
                sid != session_id and count > 0
                for sid, count in primary.active_sessions.items()
            )
        )
        stateful_collision = (
            primary.entry.stateful
            and primary.owner_session not in (None, session_id)
        )
        if ((primary.state in (STARTING, READY) or primary.in_flight > 0)
                and (stateful_collision or has_other_in_flight)):
            return None, primary.entry
        if primary.state not in (STARTING, READY) and primary.in_flight == 0:
            primary.owner_session = None
        if primary.entry.stateful and primary.owner_session is None:
            primary.owner_session = session_id
        return primary, None

    @staticmethod
    def _copy_primary_metadata(copy, primary):
        copy.tools = dict(primary.tools)
        copy.cached = primary.cached
        copy.instructions = primary.instructions
        copy.has_resources = primary.has_resources
        copy.has_prompts = primary.has_prompts
        copy.protocol_version = primary.protocol_version
        copy.server_info = primary.server_info

    def _run_on_target(
        self, server_name, make_coro, stop=None, *,
        network="on", session_id=None, expected=None, expected_signature=None,
        before_dispatch=None,
    ):
        """Run one coroutine against a lazily launched primary or session-copy target.

        Returns `(status, value)` where `status` is `"ok"`, `"error"`, or `"early"`.
        """
        candidate_copy = None
        candidate_entry = None
        while True:
            with self.lock:
                primary = self.servers.get(server_name)
                if expected is not None and primary is not expected:
                    return "error", "its configuration changed; nothing ran"
                if expected_signature is not None:
                    current_sig = _server_target_signature(
                        None if (primary is None or primary.state == STOPPED) else primary.entry
                    )
                    if current_sig != expected_signature:
                        return "error", CHANGED_TOOL
                if primary is None or primary.state == STOPPED:
                    return "error", NOT_LISTED.format(server=server_name)
                if not primary.network_allowed(network):
                    return "error", "this server requires network on"
                server, needed_entry = self._plan_target_locked(
                    primary, server_name, session_id=session_id,
                )
                if server is None and needed_entry is not None:
                    if candidate_copy is not None and candidate_entry == needed_entry:
                        self._copy_primary_metadata(candidate_copy, primary)
                        self.session_servers[(server_name, session_id)] = candidate_copy
                        server = candidate_copy
                    else:
                        build_entry = needed_entry
                if server is not None:
                    if server.state == STOPPED:
                        return "error", NOT_LISTED.format(server=server_name)
                    server.in_flight += 1
                    if session_id is not None:
                        server.active_sessions[session_id] = (
                            server.active_sessions.get(session_id, 0) + 1
                        )
                    break
            candidate_entry = build_entry
            candidate_copy = Server(
                build_entry, control_paths=self.control_paths,
                is_session_copy=True,
                owner_session=session_id,
            )
        try:
            attempted_launch = False
            while True:
                with self.lock:
                    current_primary = self.servers.get(server_name)
                    if server.is_session_copy:
                        still_attached = (
                            current_primary is primary
                            and current_primary.state != STOPPED
                            and self.session_servers.get((server_name, session_id)) is server
                        )
                    else:
                        still_attached = current_primary is server
                    if not still_attached or server.state == STOPPED:
                        return "error", NOT_LISTED.format(server=server_name)
                    if server.idle_closing:
                        closing_done = server.closing_done
                        wait_kind = "closing"
                    elif server.state == READY and server.client is not None:
                        if before_dispatch is not None:
                            early = before_dispatch(server)
                            if early is not None:
                                return "early", early
                        loop = self.loop
                        seconds = server.entry.call_seconds or self.limits["mcp_call_seconds"]
                        if loop is None or loop.is_closed():
                            return "error", NOT_LISTED.format(server=server_name)
                        gen = server.generation
                        coro = make_coro(server.client, seconds)
                        try:
                            future = asyncio.run_coroutine_threadsafe(coro, loop)
                        except (RuntimeError, AttributeError):
                            coro.close()
                            return "error", NOT_LISTED.format(server=server_name)
                        wait_kind = None
                    elif server.state == STARTING:
                        started_event = server.started
                        start_seconds = (
                            server.entry.start_seconds
                            or self.limits["mcp_start_seconds"]
                        )
                        wait_kind = "starting"
                        attempted_launch = True
                    elif server.state in (IDLE, GONE, FAILED) and not attempted_launch:
                        if (not server.is_session_copy and server.entry.stateful
                                and session_id is not None and server.owner_session is None):
                            server.owner_session = session_id
                        self.launch(server)
                        started_event = server.started
                        start_seconds = (
                            server.entry.start_seconds
                            or self.limits["mcp_start_seconds"]
                        )
                        wait_kind = "starting"
                        attempted_launch = True
                    else:
                        return "error", NOT_RUNNING.format(
                            server=server_name, why=server.error or server.state,
                        )
                if wait_kind == "closing":
                    if not self.wait(closing_done, CLOSE_SECONDS, stop):
                        return "error", NOT_RUNNING.format(
                            server=server_name, why="closing",
                        )
                    continue
                if wait_kind == "starting":
                    if not self.wait(started_event, start_seconds + 1, stop):
                        return "error", NOT_RUNNING.format(
                            server=server_name, why="it is still starting",
                        )
                    continue
                break
            deadline = time.monotonic() + seconds + BACKSTOP_SECONDS
            while not future.done():
                if stop is not None and stop.is_set():
                    future.cancel()
                    raise Stopped("stop")
                if loop.is_closed() or not loop.is_running():
                    if not loop.is_closed():
                        future.cancel()
                    return "error", NOT_LISTED.format(server=server_name)
                if time.monotonic() > deadline:
                    future.cancel()
                    return "error", TIMED_OUT.format(seconds=seconds)
                concurrent.futures.wait([future], timeout=LOOK_SECONDS)
            try:
                return "ok", future.result()
            except Exception as error:
                with self.lock:
                    if self.loop is not loop:
                        return "error", NOT_LISTED.format(server=server_name)
                return "error", self._operation_failed(server, gen, error, seconds)
        finally:
            with self.lock:
                server.in_flight -= 1
                if session_id is not None:
                    left = server.active_sessions.get(session_id, 0) - 1
                    if left <= 0:
                        server.active_sessions.pop(session_id, None)
                    else:
                        server.active_sessions[session_id] = left
                server.last_activity_at = time.monotonic()
                if (server.is_session_copy and server.in_flight == 0
                        and not server.idle_closing
                        and server.state in (IDLE, GONE, FAILED, STOPPED)):
                    key = (server.entry.name, server.owner_session)
                    if self.session_servers.get(key) is server:
                        del self.session_servers[key]

    def call(self, server_name, tool_name, args, stop=None, expected=None,
             *, network="on", session_id=None, expected_tool=None):
        """Call a server's tool from a session's thread: its Result. A stop
        returns at once (Stopped), and the SDK tells the server the call is
        cancelled. An idle, gone, or failed server starts lazily first."""
        def check_tool(server):
            model_name = adapter.tool_name(server.entry.name, tool_name)
            if expected_tool is UNPROBED_TOOL:
                live = server.tools.get(model_name)
                if live is None:
                    return adapter.failure(server_name, tool_name, NOT_OFFERED)
                problem = _validate_live_args(model_name, live[1], args)
                if problem is not None:
                    return Result(ERROR + problem, failed=True)
            elif expected_tool is not None:
                live = server.tools.get(model_name)
                if live is None or _tool_signature(*live) != expected_tool:
                    return Result(CHANGED_TOOL, failed=True)
            return None

        status, value = self._run_on_target(
            server_name,
            lambda client, seconds: client.call_tool(
                tool_name, args, read_timeout_seconds=seconds,
            ),
            stop=stop, network=network, session_id=session_id,
            expected=expected, before_dispatch=check_tool,
        )
        if status == "early":
            return value
        if status == "error":
            return adapter.failure(server_name, tool_name, value)
        return adapter.answer(server_name, tool_name, value)

    def list_resources(
        self, server_name, stop=None, *, network="on", session_id=None,
        expected_signature=None,
    ):
        """Lazily list resources and resource templates exposed by `server_name`."""
        async def run(client, seconds):
            resources = await inventory(client.list_resources, "resources", seconds)
            templates = []
            try:
                templates = await inventory(client.list_resource_templates, "resource_templates", seconds)
            except IncompleteInventory:
                raise
            except Exception as error:
                if (isinstance(error, (TimeoutError, asyncio.TimeoutError))
                        or connection_broken(error)):
                    raise
                # Servers may advertise resources without resource templates.
                pass
            return {
                "resources": [
                    {
                        "uri": str(item.uri),
                        "name": item.name,
                        "description": item.description,
                        "mime_type": item.mime_type,
                    }
                    for item in resources
                ],
                "templates": [
                    {
                        "uri_template": str(item.uri_template),
                        "name": item.name,
                        "description": item.description,
                        "mime_type": item.mime_type,
                    }
                    for item in templates
                ],
            }

        status, value = self._run_on_target(
            server_name, run, stop=stop, network=network, session_id=session_id,
            expected_signature=expected_signature,
        )
        if status != "ok":
            return {"ok": False, "error": value}
        return {"ok": True, **value}

    def read_resource(
        self, server_name, uri, stop=None, *, network="on", session_id=None,
        expected_signature=None,
    ):
        """Lazily read one resource URI from `server_name`."""
        async def run(client, seconds):
            result = await asyncio.wait_for(client.read_resource(uri), seconds)
            items = []
            for content in result.contents or ():
                row = {
                    "uri": str(content.uri),
                    "mime_type": getattr(content, "mime_type", None),
                }
                text = getattr(content, "text", None)
                if text is not None:
                    row["text"] = text
                else:
                    row["blob"] = getattr(content, "blob", "")
                items.append(row)
            return {"contents": items}

        status, value = self._run_on_target(
            server_name, run, stop=stop, network=network, session_id=session_id,
            expected_signature=expected_signature,
        )
        if status != "ok":
            return {"ok": False, "error": value}
        return {"ok": True, **value}

    def list_prompts(
        self, server_name, stop=None, *, network="on", session_id=None,
        expected_signature=None,
    ):
        """Lazily list prompt templates exposed by `server_name`."""
        async def run(client, seconds):
            prompts = await inventory(client.list_prompts, "prompts", seconds)
            return {
                "prompts": [
                    {
                        "name": item.name,
                        "description": item.description,
                        "arguments": [
                            {
                                "name": arg.name,
                                "description": arg.description,
                                "required": bool(arg.required),
                            }
                            for arg in (item.arguments or ())
                        ],
                    }
                    for item in prompts
                ],
            }

        status, value = self._run_on_target(
            server_name, run, stop=stop, network=network, session_id=session_id,
            expected_signature=expected_signature,
        )
        if status != "ok":
            return {"ok": False, "error": value}
        return {"ok": True, **value}

    def get_prompt(
        self, server_name, prompt_name, arguments=None, stop=None, *,
        network="on", session_id=None, expected_signature=None,
    ):
        """Lazily render one prompt template from `server_name`."""
        async def run(client, seconds):
            result = await asyncio.wait_for(
                client.get_prompt(prompt_name, arguments=arguments), seconds,
            )
            messages = [
                {
                    "role": message.role,
                    "text": adapter.block_text(message.content),
                }
                for message in (result.messages or ())
            ]
            return {"description": result.description, "messages": messages}

        status, value = self._run_on_target(
            server_name, run, stop=stop, network=network, session_id=session_id,
            expected_signature=expected_signature,
        )
        if status != "ok":
            return {"ok": False, "error": value}
        return {"ok": True, **value}

    def _operation_failed(self, server, gen, error, seconds):
        """A call that raised: the server's error, a timeout, or the server
        gone (started again lazily at the next call)."""
        from mcp import MCPError, types as mcp_types

        text = adapter.reason(error)
        while isinstance(error, BaseExceptionGroup):
            error = error.exceptions[0]
        if isinstance(error, TimeoutError) or (
            isinstance(error, MCPError) and error.code == mcp_types.REQUEST_TIMEOUT
        ):
            return TIMED_OUT.format(seconds=seconds)
        with self.lock:
            has_client = server.client is not None
        if has_client and not connection_broken(error):
            return text
        stopping = loop = None
        with self.lock:
            if server.generation == gen and server.state != STOPPED:
                server.generation += 1
                server.error = text
                server.state = GONE
                server.client = None
                server.started.set()
                stopping = server.stopping
                server.stopping = None
                server.future = None
                loop = self.loop
                if not server.is_session_copy:
                    self.changes += 1
                    self.fits = {}
        if stopping is not None and loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(stopping.set)
            except RuntimeError:
                pass
        return GONE_NOW.format(server=server.entry.name, why=text)

    def call_failed(self, server, gen, tool_name, error, seconds):
        """A tool call that raised, wrapped as an adapter failure Result."""
        return adapter.failure(
            server.entry.name, tool_name,
            self._operation_failed(server, gen, error, seconds),
        )

    @staticmethod
    def wait(event, seconds, stop=None):
        """Wait for `event` at most `seconds`, a stop raising Stopped."""
        deadline = time.monotonic() + seconds
        while not event.wait(LOOK_SECONDS):
            if stop is not None and stop.is_set():
                raise Stopped("stop")
            if time.monotonic() > deadline:
                return False
        return True

    # -------------------------------------------------------- looking

    def starting(self):
        """The servers whose start hasn't ended."""
        with self.lock:
            return [s for s in self.servers.values() if not s.started.is_set()]

    def wait_started(self, seconds, stop=None, *, network="on"):
        """Wait while any server is starting, at most `seconds`."""
        with self.lock:
            if not self.servers:
                return
        deadline = time.monotonic() + seconds
        for server in self.starting():
            if not server.network_allowed(network):
                continue
            left = deadline - time.monotonic()
            if left <= 0 or not self.wait(server.started, left, stop):
                return

    def _copy_count_locked(self, name):
        return sum(
            1 for (server_name, _), copy in self.session_servers.items()
            if server_name == name and copy.state != STOPPED
        )

    def statuses(self):
        """Snapshot only the state needed for inspection. No client or event loop required."""
        with self.lock:
            return [
                (server.entry, server.state == READY, server.cached, bool(server.error))
                for server in self.servers.values()
            ]

    def rows(self):
        """Each listed server's state, in the list's order."""
        with self.lock:
            return [
                server.row(session_copies=self._copy_count_locked(server.entry.name))
                for server in self.servers.values()
            ]

    def details(self, name):
        """One server: its row, its tools as the model calls them, what of
        its listing can't be offered, its last words on stderr; None where
        it isn't listed."""
        with self.lock:
            server = self.servers.get(name)
            if server is None:
                return None
            row = server.row(session_copies=self._copy_count_locked(name))
            server_info = server.server_info
            tool_list = [
                {"name": model_name, "tool": tool_name,
                 "description": (tool.description or "").strip()}
                for model_name, (tool_name, tool) in server.tools.items()
            ]
            notes = list(server.notes)
        return {
            **row, "server_info": server_info,
            "tool_list": tool_list,
            "notes": notes, "stderr": server.last_words(),
        }

    def wait_for(self, name, seconds):
        """Wait for one server's start to end, at most `seconds`."""
        with self.lock:
            server = self.servers.get(name)
        if server is not None:
            server.started.wait(seconds)


def connection_broken(error):
    """Whether a call's error says the server is gone (its pipe or stream
    closed), not that it answered with an error."""
    from mcp import MCPError, types as mcp_types

    while isinstance(error, BaseExceptionGroup) and error.exceptions:
        error = error.exceptions[0]
    names = {cls.__name__ for cls in type(error).__mro__}
    broken = {"ClosedResourceError", "BrokenResourceError", "EndOfStream",
              "BrokenPipeError", "ConnectionError", "RemoteProtocolError"}
    return bool(names & broken) or (
        isinstance(error, MCPError) and error.code == mcp_types.CONNECTION_CLOSED
    )


class StderrReader:
    """A command's stderr, read on a thread of its own into its server's
    last words. `stream`: the pipe's end the command writes to."""

    def __init__(self, server):
        self.server = server
        read_end, write_end = os.pipe()
        self.stream = os.fdopen(write_end, "w")
        self.reading = os.fdopen(read_end, "rb", buffering=0)
        self.thread = threading.Thread(
            target=self.read, name=f"mcp-stderr-{server.entry.name}",
            daemon=True)
        self.thread.start()

    def read(self):
        try:
            decode = codecs.getincrementaldecoder("utf-8")(errors="replace")
            while chunk := self.reading.read(STDERR_CHARS):
                self.server.append_stderr(decode.decode(chunk))
            self.server.append_stderr(decode.decode(b"", final=True))
        except (OSError, ValueError):
            pass
        finally:
            self.reading.close()

    def spawned(self):
        """The command holds its own copy of the pipe now; ZERO's is closed,
        so the reader ends when the command does."""
        self.done()

    async def drain(self):
        """Close our writer and give the reader time to collect startup stderr."""
        self.done()
        await asyncio.to_thread(self.thread.join, STDERR_DRAIN_SECONDS)

    def done(self):
        try:
            self.stream.close()
        except OSError:
            pass
