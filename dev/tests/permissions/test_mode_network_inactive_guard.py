"""Ordinary turns do no web or MCP work and incur no permission I/O."""

from collections import Counter
from pathlib import Path
from time import perf_counter

import httpx2

import assembly
from components.mcp_servers import connections, listed
from components.permissions import grants
from components.web import tool as web_tool
from core import entries, tools
from dev.evalkit.scripted import ScriptedModel
from mcp.types import Tool
from server.main import build_runtime
from server.server import Server


def test_ordinary_turns_leave_web_mcp_and_saved_grants_inactive(paths, tmp_path, monkeypatch):
    counts = Counter()
    permissions = paths.home / "permissions.toml"
    grants.save(permissions, {"tool": "run_command", "prefixes": ["pwd"]})

    def watch(call, kind):
        def counted(*args, **kwargs):
            counts[kind] += 1
            return call(*args, **kwargs)
        return counted

    for module, operation, kind in (
        (web_tool, "get", "fetch_url"),
        (web_tool, "available_services", "search_web"),
        (listed, "read", "mcp_list"),
        (connections.McpServers, "starting", "mcp_registry"),
        (connections.McpServers, "offered_names", "mcp_registry"),
        (connections.McpServers, "fitting", "mcp_registry"),
        (connections.McpServers, "call", "mcp_call"),
        (connections.Server, "network_allowed", "mcp_filter"),
    ):
        monkeypatch.setattr(module, operation, watch(getattr(module, operation), kind))

    original_open = Path.open

    def open_file(path, *args, **kwargs):
        if path == permissions:
            counts["grants_file"] += 1
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_file)
    monkeypatch.setattr(grants, "listing", watch(grants.listing, "grant_check"))
    # The positive control exercises a real crossing and the saved grant lookup.
    monkeypatch.setitem(tools.TOOLS["run_command"], "fn", lambda **kwargs: tools.Result("Working folder"))
    scripts = {
        "Granted command": [("run_command", {"command": "pwd", "outside_sandbox": True})],
        "Check usage": [("usage", {})],
        "Local fetch": [("fetch_url", {"url": "http://127.0.0.1/note"})],
    }

    def session(sid, info, log=None, ask=None):
        model = ScriptedModel([{"tools": scripts[info["title"]]}, {"content": "Read."}])
        transport = httpx2.MockTransport(lambda request:
                                        httpx2.Response(200, text="Fetched note."))
        return assembly.server_session(
            paths, sid, info, log=log, ask=ask, client=model, instructions=None,
            web=web_tool.Web(transport),
        )

    start = perf_counter()
    runtime = build_runtime(paths, make_session=session, model="scripted", mcp_servers=None)
    zero = Server(runtime, paths)
    runtime.start()
    door = connections.McpServers(lambda: paths.home / "mcp_servers.toml", runtime.config())
    runtime.services["mcp_servers"].door = door

    def turn(text, network):
        reply = zero.answer({
            "message": "session/submit", "mode": "workspace", "network": network,
            "text": text, "workspace": str(tmp_path), "id": text, "source": "cli",
        })
        assert reply["ok"] and runtime.wait(timeout=0.6)
        branch = runtime.read_branch(reply["session"])
        end = branch[-1].entry
        assert end.get("outcome") == "answered", end.get("error") or end.get("detail")
        result, = (record.entry for record in branch if entries.has(record.entry, "tool_result"))
        assert result.get("ran") and not result.get("failed"), result

    try:
        counts.clear()
        turn("Check usage", "off")
        assert all(counts[kind] == 0 for kind in (
            "fetch_url", "search_web", "mcp_list", "mcp_registry", "mcp_call",
            "mcp_filter", "grants_file", "grant_check",
        )), counts

        server = connections.Server(listed.Entry("remote", url="http://127.0.0.1/mcp"))
        door.servers["remote"] = server
        door.offer(
            server,
            [Tool(name="echo", inputSchema={"type": "object"})],
            persist=False,
        )
        counts.clear()
        turn("Local fetch", "on")
        assert all(counts[kind] >= 1 for kind in (
            "fetch_url", "mcp_registry", "mcp_filter",
        )), counts
        assert counts["grants_file"] == counts["grant_check"] == 0
        turn("Granted command", "on")
        assert counts["grants_file"] and counts["grant_check"], counts
        assert counts["mcp_call"] == counts["mcp_list"] == 0
    finally:
        door.stop()
        runtime.stop()
        runtime.store.close()
    assert perf_counter() - start < 1.0
