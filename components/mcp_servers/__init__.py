"""MCP servers: the tools of others' MCP servers, as ZERO's model's tools.

ZERO is their MCP client (`zero mcp serve`, apps/mcp/, is the other side:
ZERO as an MCP server for other agents). The user lists the servers in
ZERO's home (listed.py: mcp_servers.toml, `zero mcp add|list|get|remove`,
an entry copied from another agent's list); cached schemas load lazily at
server boot without starting any server, and each server starts on its first
authorized tool call and stops after an idle window (connections.py,
McpServers; service.py). The adapter (adapter.py) translates between MCP and
ZERO and states the protocol versions it speaks. A tool's text and its
answers reach the model marked as its server's, and what a server says of
its own tools' permissions isn't read: every unconfined call needs
permission, asked as a call that leaves the sandbox is.
"""

from settings import Setting

SETTINGS = (
    # Codex's, OpenCode's and OpenClaw's 30 s to start
    Setting("mcp_start_seconds", "Limits",
            "Seconds an MCP server may take to start", 30, "number"),
    # An entry's call_seconds wins for its server.
    Setting("mcp_call_seconds", "Limits",
            "Seconds an MCP server's tool may take to answer", 60, "number"),
    # An entry's idle_seconds wins for its server.
    Setting("mcp_idle_seconds", "Limits",
            "Seconds an idle MCP server stays running", 300, "number"),
)
