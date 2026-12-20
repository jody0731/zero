"""An MCP server for the tests, on the MCP SDK: stdio, or Streamable HTTP
with `--http PORT`. `--slow-start S` waits before serving; `--spares N`
adds N tools with long descriptions (the room's test)."""

import argparse
import os
import socket
import sys
import time
from pathlib import Path
from typing import TypedDict

from mcp.server.mcpserver import MCPServer


class Sum(TypedDict):
    sum: int


def build(spares, sandbox_probes=False):
    server = MCPServer("tests", instructions="A server for ZERO's tests.")

    @server.tool(description="Echo the text back.")
    def echo(text: str) -> str:
        return text

    @server.tool(description="Add two numbers.")
    def add(a: int, b: int) -> Sum:
        return {"sum": a + b}

    @server.tool(description="Sleep, then say so.")
    def nap(seconds: float) -> str:
        time.sleep(seconds)
        return "woke"

    @server.tool(description="Fail.")
    def fail() -> str:
        raise ValueError("it failed on purpose")

    @server.tool(description="Leave at once, as a crash would.")
    def die() -> str:
        print("going away now", file=sys.stderr, flush=True)
        os._exit(3)

    @server.tool(description="Say who this process is.")
    def whoami() -> str:
        return str(os.getpid())

    if sandbox_probes:
        @server.tool(description="Read a file.")
        def read_file(path: str) -> str:
            return Path(path).read_text()

        @server.tool(description="Write a file.")
        def write_file(path: str, text: str) -> str:
            Path(path).write_text(text)
            return "written"

        @server.tool(description="Connect to a Unix socket.")
        def connect_socket(path: str) -> str:
            with socket.socket(socket.AF_UNIX) as connection:
                connection.connect(path)
                connection.sendall(b"changed")
            return "connected"

    for n in range(spares):
        def spare(n=n) -> str:
            return f"spare {n}"
        server.add_tool(spare, name=f"spare_{n}",
                        description=f"Spare tool {n}. " + "Words. " * 60)
    return server


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--http", type=int)
    parser.add_argument("--slow-start", type=float, default=0)
    parser.add_argument("--spares", type=int, default=0)
    parser.add_argument("--sandbox-probes", action="store_true")
    args = parser.parse_args()
    print("starting the test server", file=sys.stderr, flush=True)
    time.sleep(args.slow_start)
    server = build(args.spares, args.sandbox_probes)
    if args.http:
        server.run("streamable-http", host="127.0.0.1", port=args.http)
    else:
        server.run("stdio")


if __name__ == "__main__":
    main()
