"""Make inherited, full-duplex child stdio selectable by the parent's event loop."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
import socket
import subprocess

from operating_system.posix_process_tree import stop_async


@asynccontextmanager
async def connection(start, spec, *, limit):
    parent, child = socket.socketpair()
    process = writer = errors = None
    try:
        parent.setblocking(False)
        with child:
            process = start(replace(spec, stdin=child, stdout=child))
        reader, writer = await asyncio.open_connection(sock=parent, limit=limit)
        stderr = None
        if spec.stderr == subprocess.PIPE:
            stderr = asyncio.StreamReader(limit=limit)
            errors, _ = await asyncio.get_running_loop().connect_read_pipe(
                lambda: asyncio.StreamReaderProtocol(stderr), process.stderr,
            )
        yield process, reader, writer, stderr
    finally:
        if writer is not None:
            writer.close()
        else:
            parent.close()
        if errors is not None:
            errors.close()
        if process is not None:
            if process.returncode is None:
                await stop_async(process)
            if process.stderr is not None:
                process.stderr.close()
