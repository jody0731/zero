"""A public MCP stream pair over a process owned by the session's sandbox."""

import asyncio
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
import subprocess

import anyio

from operating_system.channel import connection


MAX_MESSAGE_BYTES = 64 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class Launch:
    box: object
    command: str
    args: tuple[str, ...]
    env: dict
    cwd: str | None

    def prepare(self, errlog):
        from mcp.client.stdio import get_default_environment

        return self.box.prepare(
            (self.command, *self.args), env={**get_default_environment(), **self.env},
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errlog, cwd=self.cwd,
        )


async def receive(reader, events):
    from mcp import types
    from mcp.shared.message import SessionMessage

    async with events:
        try:
            while frame := await reader.readline():
                try:
                    message = types.jsonrpc_message_adapter.validate_json(frame.decode(errors="replace"))
                    item = SessionMessage(message)
                except ValueError as error:
                    item = error
                await events.send(item)
        except (anyio.ClosedResourceError, anyio.BrokenResourceError, OSError):
            return
        except ValueError as error:
            await events.send(error)


async def write(writer, commands, events):
    async with commands:
        try:
            async for item in commands:
                line = item.message.model_dump_json(by_alias=True, exclude_unset=True)
                writer.write(line.encode() + b"\n")
                await writer.drain()
        except (anyio.ClosedResourceError, anyio.BrokenResourceError, OSError):
            await events.aclose()


@asynccontextmanager
async def stdio_client(launch, errlog):
    spec = await asyncio.to_thread(launch.prepare, errlog)
    async with connection(launch.box.spawn, spec, limit=MAX_MESSAGE_BYTES) as (
        process, reader, writer, _,
    ):
        output, incoming = anyio.create_memory_object_stream(0)
        outgoing, commands = anyio.create_memory_object_stream(0)
        async with incoming, outgoing:
            tasks = (asyncio.create_task(receive(reader, output)),
                     asyncio.create_task(write(writer, commands, output)))
            try:
                yield incoming, outgoing
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                with suppress(OSError, ValueError):
                    writer.write_eof()
                # Give a cooperative server time to flush its own state before group cleanup.
                deadline = asyncio.get_running_loop().time() + 2
                while process.poll() is None and asyncio.get_running_loop().time() < deadline:
                    await asyncio.sleep(0.02)
