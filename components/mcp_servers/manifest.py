"""MCP servers component manifest: external tool connections."""

import paths
from core.components import ComponentManifest
from components.mcp_servers import SETTINGS
from components.mcp_servers.connections import McpSessionHook
from components.mcp_servers.service import McpServersService


def _session_hooks(build):
    return [McpSessionHook(build.tool_context)]


def _service(build):
    mcp_servers = build.options.get("mcp_servers", paths.mcp_servers_file)
    return McpServersService(mcp_servers, build.limits)


MANIFEST = ComponentManifest(
    name="mcp_servers",
    order=18,
    settings=SETTINGS,
    session_hooks=_session_hooks,
    service=_service,
)
