"""Lazy MCP inactive-path zero-overhead guard and real-entrypoint acceptance."""

import json
import sys
import threading
import time
from collections import Counter
from pathlib import Path
from time import perf_counter

from mcp.types import Tool

import assembly
from apps.cli import commands
from client.connection import Connection
from components.mcp_servers import cache, connections, listed
from core import entries, tools
from dev.evalkit.scripted import ScriptedModel
from server.main import build_runtime
from server.server import Server
from server.store import Store

SERVER_SCRIPT = Path(__file__).with_name("server_for_tests.py")


def _cached_tools(prefix):
    return [
        Tool(
            name="echo",
            description=f"{prefix} echo tool.",
            inputSchema={
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "required": ["text"],
            },
        ),
        Tool(
            name="add",
            description=f"{prefix} add tool.",
            inputSchema={
                "type": "object",
                "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}},
                "required": ["a", "b"],
            },
            outputSchema={
                "type": "object",
                "properties": {"sum": {"type": "integer"}},
                "required": ["sum"],
            },
        ),
    ]


def _start_socket_server(paths, make_session=None, *, config=None):
    runtime = build_runtime(
        paths, make_session=make_session, config=config, model="scripted",
    )
    srv = Server(runtime, paths, server_idle_minutes=60)
    ready = threading.Event()
    thread = threading.Thread(target=srv.serve, args=(ready,), daemon=True)
    thread.start()
    assert ready.wait(10)
    return srv, runtime, thread


def _stop_socket_server(srv, thread):
    srv.stop("stopped")
    thread.join(10)


def test_lazy_mcp_inactive_path_does_zero_boots_or_io(paths, tmp_path, monkeypatch):
    """Boot + ordinary turn + found_tools discovery + denied MCP calls do
    zero subprocess spawns, zero HTTP client opens, zero MCP loop threads,
    zero mcp_servers.toml re-reads, zero cache writes, and zero mcp_servers
    Store SQL queries in under 1 second."""
    mcp_list_path = paths.home / "mcp_servers.toml"
    cache_path = paths.state / "mcp_schema_cache.json"
    stdio_entry = listed.Entry(
        name="local_mcp",
        command=sys.executable,
        args=(str(SERVER_SCRIPT),),
        outside_sandbox=True,
    )
    http_entry = listed.Entry(
        name="remote_mcp",
        url="http://127.0.0.1:9/mcp",
    )
    listed.add(stdio_entry, mcp_list_path)
    listed.add(http_entry, mcp_list_path)
    cache.save_server(
        cache_path, "local_mcp", stdio_entry,
        _cached_tools("local"), "2025-03-26", {"name": "local", "version": "1.0"},
    )
    cache.save_server(
        cache_path, "remote_mcp", http_entry,
        _cached_tools("remote"), "2025-03-26", {"name": "remote", "version": "1.0"},
    )

    from mcp.client import sse, streamable_http

    counts = Counter()

    def watch(call, kind):
        def counted(*args, **kwargs):
            counts[kind] += 1
            return call(*args, **kwargs)
        return counted

    monkeypatch.setattr(
        connections, "stdio_client",
        watch(connections.stdio_client, "stdio_spawn"),
    )
    monkeypatch.setattr(
        streamable_http, "streamable_http_client",
        watch(streamable_http.streamable_http_client, "http_open"),
    )
    monkeypatch.setattr(
        sse, "sse_client",
        watch(sse.sse_client, "sse_open"),
    )
    monkeypatch.setattr(listed, "read", watch(listed.read, "listed_read"))
    monkeypatch.setattr(cache, "save_server", watch(cache.save_server, "cache_write"))

    original_query = Store.query

    def tracked_query(store, sql, *args):
        frame = sys._getframe(1)
        while frame is not None:
            if frame.f_globals.get("__name__", "").startswith("components.mcp_servers."):
                counts["mcp_sql"] += 1
                break
            frame = frame.f_back
        return original_query(store, sql, *args)

    monkeypatch.setattr(Store, "query", tracked_query)

    scripts = {
        "ordinary": [
            {"tools": [("usage", {})]},
            {"content": "Checked usage."},
        ],
        "discover": [
            {"tools": [(
                "search_tools",
                {"pattern": "."},
            )]},
            {"tools": [("search_tools", {"pattern": "remote_mcp.*add"})]},
            {"tools": [("search_tools", {"name": "mcp__local_mcp__add"})]},
            {"content": "Discovered cached tools."},
        ],
        "denied_readonly": [
            {"tools": [(
                "call_tool",
                {"name": "mcp__local_mcp__echo", "arguments": {"text": "blocked"}},
            )]},
            {"content": "Denied by readOnly."},
        ],
        "denied_ask": [
            {"tools": [(
                "call_tool",
                {"name": "mcp__local_mcp__echo", "arguments": {"text": "declined"}},
            )]},
            {"content": "Declined by user."},
        ],
        "denied_offline": [
            {"tools": [(
                "call_tool",
                {"name": "mcp__remote_mcp__echo", "arguments": {"text": "offline"}},
            )]},
            {"content": "Blocked by network off."},
        ],
    }

    def make_session(sid, info, log=None, ask=None):
        model = ScriptedModel(scripts[info["title"]])
        session = assembly.server_session(
            paths, sid, info, log=log, ask=ask, client=model, instructions=None,
        )
        # Keep MCP tools deferred so found_tools discovery runs on cached schemas.
        session.tool_context["line_chars"] = lambda: 100
        return session

    start = perf_counter()
    runtime = build_runtime(paths, make_session=make_session, model="scripted")
    zero = Server(runtime, paths)
    runtime.start()
    door = runtime.services["mcp_servers"].door

    def submit_turn(label, *, mode="workspace", network="on"):
        reply = zero.answer({
            "message": "session/submit", "mode": mode, "network": network,
            "text": label, "workspace": str(tmp_path), "id": f"msg-{label}",
            "source": "cli",
        })
        assert reply["ok"] and runtime.wait(timeout=0.8)
        return reply["session"]

    try:
        # Boot loaded both cached servers into IDLE with zero spawns and zero loop thread
        assert door.loop is None and door.thread is None
        assert not any(t.name == "mcp-servers" for t in threading.enumerate())
        assert counts["stdio_spawn"] == 0 and counts["http_open"] == 0
        assert counts["cache_write"] == 0 and counts["mcp_sql"] == 0
        assert counts["listed_read"] == 1
        rows = {row["name"]: row for row in door.rows()}
        assert rows["local_mcp"]["state"] == connections.IDLE
        assert rows["local_mcp"]["cached"] is True and rows["local_mcp"]["tools"] == 2
        assert rows["remote_mcp"]["state"] == connections.IDLE
        assert rows["remote_mcp"]["cached"] is True and rows["remote_mcp"]["tools"] == 2

        # Reset listed_read after boot; no turns should re-read mcp_servers.toml
        counts.clear()

        # 1. Ordinary non-MCP turn
        sid = submit_turn("ordinary", mode="workspace", network="on")
        assert runtime.read_branch(sid)[-1].entry.get("outcome") == "answered"

        # 2. found_tools discovery over cached schemas (search_tools)
        sid = submit_turn("discover", mode="workspace", network="on")
        branch = runtime.read_branch(sid)
        assert branch[-1].entry.get("outcome") == "answered"
        results = [
            record.entry.get("result") for record in branch
            if entries.has(record.entry, "tool_result")
        ]
        assert len(results) == 3
        assert "mcp__local_mcp__add" in results[0] and "mcp__remote_mcp__add" in results[0]
        assert "mcp__remote_mcp__add" in results[1]
        assert "mcp__local_mcp__add" in results[2] and "outside the sandbox" in results[2]

        # 3. Denied MCP call in readOnly mode
        sid = submit_turn("denied_readonly", mode="readOnly", network="on")
        branch = runtime.read_branch(sid)
        assert branch[-1].entry.get("outcome") == "answered"
        denied = [
            record.entry.get("result") for record in branch
            if entries.has(record.entry, "tool_result")
        ]
        assert any("Not run:" in text for text in denied)

        # 4. Denied MCP call via declined ask
        sid = submit_turn("denied_ask", mode="workspace", network="on")
        branch = runtime.read_branch(sid)
        assert entries.has(branch[-1].entry, "ask")
        ask_entry = branch[-1].entry
        decline = zero.answer({
            "message": "session/submit", "session": sid, "reply_to": ask_entry.id,
            "choice": "no", "text": "no", "id": "msg-decline", "source": "cli",
        })
        assert decline["ok"] and runtime.wait(timeout=0.8)
        assert runtime.read_branch(sid)[-1].entry.get("outcome") == "declined"

        # 5. Denied MCP call when network="off"
        sid = submit_turn("denied_offline", mode="full", network="off")
        branch = runtime.read_branch(sid)
        assert branch[-1].entry.get("outcome") == "answered"
        offline_results = [
            record.entry.get("result") for record in branch
            if entries.has(record.entry, "tool_result")
        ]
        assert offline_results and (
            "requires network on" in offline_results[0]
            or "No deferred tool" in offline_results[0]
            or "wasn't called" in offline_results[0]
            or "not found" in offline_results[0].lower()
            or "isn't" in offline_results[0].lower()
        )

        # Still zero MCP boots, zero loop threads, zero file I/O, zero MCP SQL
        assert door.loop is None and door.thread is None
        assert not any(t.name == "mcp-servers" for t in threading.enumerate())
        assert all(counts[kind] == 0 for kind in (
            "stdio_spawn", "http_open", "sse_open", "listed_read", "cache_write", "mcp_sql",
        )), counts
        # read_mcp_resource and get_mcp_prompt stay hidden (0 schema tokens) when no server advertises them
        session_sample = runtime.harness(sid)
        advertised_names = {s["function"]["name"] for s in session_sample.tool_schemas()}
        assert "read_mcp_resource" not in advertised_names
        assert "get_mcp_prompt" not in advertised_names
    finally:
        runtime.stop()
        runtime.store.close()
    assert not tools.FOUND
    assert perf_counter() - start < 1.0


def test_real_cli_and_authorized_call_boot_only_target_server_and_idle_close(
    paths, tmp_path, monkeypatch,
):
    """Positive active control + real-entrypoint Tier A acceptance:
    real `zero mcp add/list/get/remove` via Server/Connection + restart +
    authorized call_tool boots ONLY the target server, returns structured
    output, and idle-closes back to IDLE."""
    paths.make()
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    # Phase 1: Boot server #1, add two deferred servers (alpha, beta) via real CLI commands
    srv1, runtime1, thread1 = _start_socket_server(paths)
    conn1 = Connection(paths, source="cli")
    try:
        out = []
        code = commands.run([
            "mcp", "add", "alpha", "--idle-seconds", "0.35", "--",
            sys.executable, str(SERVER_SCRIPT), "--spares", "30",
        ], conn1, out=out.append)
        assert code == 0
        assert "(idle, 36 tools)" in "\n".join(out)

        out.clear()
        code = commands.run([
            "mcp", "add", "beta", "--idle-seconds", "0.35", "--",
            sys.executable, str(SERVER_SCRIPT), "--spares", "30",
        ], conn1, out=out.append)
        assert code == 0
        assert "(idle, 36 tools)" in "\n".join(out)

        out.clear()
        assert commands.run(["mcp", "list", "--json"], conn1, out=out.append) == 0
        listed_reply = json.loads(out[0])
        by_name = {row["name"]: row for row in listed_reply["servers"]}
        assert by_name["alpha"]["state"] == "idle" and by_name["alpha"]["cached"] is True
        assert by_name["beta"]["state"] == "idle" and by_name["beta"]["cached"] is True
        assert by_name["alpha"]["idle_seconds"] == 0.35

        out.clear()
        assert commands.run(["mcp", "get", "alpha", "--json"], conn1, out=out.append) == 0
        alpha_detail = json.loads(out[0])["server"]
        assert len(alpha_detail["tool_list"]) == 36
    finally:
        _stop_socket_server(srv1, thread1)
        runtime1.store.close()
    assert not tools.FOUND

    # Phase 2: Restart server #2 against the same ZERO_HOME and verify 0 boots at restart,
    # then authorize call_tool against alpha only.
    boots = []
    original_serve_once = connections.McpServers.serve_once

    async def tracked_serve_once(self, server, gen, start_seconds, reader, stopping):
        boots.append(server.entry.name)
        return await original_serve_once(self, server, gen, start_seconds, reader, stopping)

    monkeypatch.setattr(connections.McpServers, "serve_once", tracked_serve_once)

    def make_session(sid, info, log=None, ask=None):
        model = ScriptedModel([
            {"tools": [("search_tools", {
                "pattern": "^mcp__alpha__add$",
            })]},
            {"tools": [("search_tools", {"name": "mcp__alpha__add"})]},
            {"tools": [("call_tool", {
                "name": "mcp__alpha__add", "arguments": {"a": 19, "b": 23},
            })]},
            {"content": "Alpha sum is 42."},
        ])
        session = assembly.server_session(
            paths, sid, info, log=log, ask=ask, client=model, instructions=None,
        )
        session.tool_context["line_chars"] = lambda: 100
        return session

    srv2, runtime2, thread2 = _start_socket_server(paths, make_session=make_session)
    conn2 = Connection(paths, source="cli")
    try:
        door2 = runtime2.services["mcp_servers"].door
        assert boots == [] and door2.loop is None
        servers_before, _ = conn2.mcp_servers()
        assert {row["name"]: (row["state"], row["cached"], row["tools"]) for row in servers_before} == {
            "alpha": ("idle", True, 36),
            "beta": ("idle", True, 36),
        }

        reply = conn2.send("Compute 19 + 23 via alpha", mode="full", workspace=str(workspace))
        assert runtime2.wait(timeout=15)
        branch = runtime2.read_branch(reply["session"])
        assert branch[-1].entry.get("outcome") == "answered"
        call_records = [
            record.entry for record in branch
            if entries.has(record.entry, "tool_result")
            and record.entry.get("tool") == "mcp__alpha__add"
        ]
        assert len(call_records) == 1
        assert call_records[0].get("called_through") == "call_tool"
        assert call_records[0].get("fields") == {"sum": 42}
        # Only alpha booted; sibling beta stayed idle with 0 boots
        assert boots == ["alpha"]
        by_name = {row["name"]: row for row in conn2.mcp_servers()[0]}
        assert by_name["alpha"]["state"] == "ready"
        assert by_name["beta"]["state"] == "idle"

        # Idle shutdown returns alpha to idle with cached tools preserved
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            by_name = {row["name"]: row for row in conn2.mcp_servers()[0]}
            if by_name["alpha"]["state"] == "idle":
                break
            time.sleep(0.05)
        assert by_name["alpha"]["state"] == "idle" and by_name["alpha"]["cached"] is True
        assert by_name["alpha"]["tools"] == 36

        # Real CLI remove cleans both mcp_servers.toml and mcp_schema_cache.json
        assert commands.run(["mcp", "remove", "alpha"], conn2, out=lambda _: None) == 0
        assert commands.run(["mcp", "remove", "beta"], conn2, out=lambda _: None) == 0
        assert conn2.mcp_servers()[0] == []
        assert cache.read_cache(paths.state / "mcp_schema_cache.json") == {}
    finally:
        _stop_socket_server(srv2, thread2)
        runtime2.store.close()
    assert not tools.FOUND
