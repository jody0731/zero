"""Native stdio transport for MCP servers."""

from operating_system import SYSTEM


if SYSTEM == "windows":
    from operating_system.windows.streams import connection
else:
    from operating_system.posix_streams import connection

__all__ = ["connection"]
