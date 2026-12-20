"""Bridge anonymous command pipes to the asyncio caller while the child is active."""

import asyncio
from contextlib import asynccontextmanager
import subprocess
import threading

from operating_system import process_tree


class PipeReader:
    """Read at most one block ahead of StreamReader's high-water mark."""

    def __init__(self, pipe, limit):
        self.pipe = pipe
        self.loop = asyncio.get_running_loop()
        self.reader = asyncio.StreamReader(limit=limit)
        self.reader.set_transport(self)
        self.ready = threading.Event()
        self.stopping = threading.Event()
        self.paused = False
        self.ready.set()
        self.thread = threading.Thread(name="command reader", target=self.run, daemon=True)
        self.thread.start()

    def pause_reading(self):
        self.paused = True

    def resume_reading(self):
        self.paused = False
        self.ready.set()

    def deliver(self, data):
        self.reader.feed_data(data)
        if not self.paused:
            self.ready.set()

    def run(self):
        try:
            while self.ready.wait() and not self.stopping.is_set():
                self.ready.clear()
                data = self.pipe.read1(65536)
                if not data:
                    break
                self.loop.call_soon_threadsafe(self.deliver, data)
        except (ValueError, OSError) as error:
            self.loop.call_soon_threadsafe(self.reader.set_exception, error)
        finally:
            self.loop.call_soon_threadsafe(self.reader.feed_eof)

    def close(self):
        self.stopping.set()
        self.ready.set()
        self.thread.join(timeout=1)


class Writer:
    def __init__(self, pipe):
        self.pipe = pipe
        self.data = b""

    def write(self, data):
        self.data += data

    def flush(self, data):
        self.pipe.write(data)
        self.pipe.flush()

    async def drain(self):
        data, self.data = self.data, b""
        await asyncio.to_thread(self.flush, data)

    def write_eof(self):
        self.pipe.close()


@asynccontextmanager
async def connection(start, spec, *, limit):
    process = start(spec)
    pipes = []
    try:
        output = PipeReader(process.stdout, limit)
        pipes.append(output)
        errors = None
        if spec.stderr == subprocess.PIPE:
            errors = PipeReader(process.stderr, limit)
            pipes.append(errors)
        yield process, output.reader, Writer(process.stdin), errors.reader if errors else None
    finally:
        if process.returncode is None:
            process_tree.stop_group(process)
        for pipe in pipes:
            pipe.close()
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None:
                stream.close()
