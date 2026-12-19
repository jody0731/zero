"""A framed private channel, owned and reclaimed with its child process."""

import asyncio
from contextlib import asynccontextmanager, suppress
import subprocess

from operating_system import SYSTEM


if SYSTEM == "windows":
    from operating_system.windows.streams import connection
else:
    from operating_system.posix_streams import connection


MAX_FRAME_BYTES = 16 * 1024 * 1024


class Channel:
    def __init__(self, process, reader, writer):
        self.process = process
        self.reader = reader
        self.writer = writer
        self.error = b""

    async def drain_errors(self, stream):
        while block := await stream.read(8192):
            self.error = (self.error + block)[-8192:]

    async def send(self, frame):
        if len(frame) > MAX_FRAME_BYTES:
            raise ValueError("Host frame exceeds 16 MiB.")
        self.writer.write(frame + b"\n")
        await self.writer.drain()

    async def receive(self):
        frame = await self.reader.readline()
        if not frame:
            detail = self.error.decode(errors="replace").strip()
            raise RuntimeError(f"Workscheme host disconnected. {detail}".strip())
        return frame


@asynccontextmanager
async def host(box, argv, environment):
    spec = box.prepare(argv, env=environment, stdin=subprocess.PIPE,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    async with connection(box.spawn, spec, limit=MAX_FRAME_BYTES) as (process, reader, writer, errors):
        channel = Channel(process, reader, writer)
        drain = asyncio.create_task(channel.drain_errors(errors))
        try:
            yield channel
        finally:
            drain.cancel()
            with suppress(asyncio.CancelledError):
                await drain
