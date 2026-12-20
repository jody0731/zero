"""A job's process: started from one long-lived thread, in its own process
group, its output pumped into files, stopped by group.

The shell runs its foreground commands with the same pump and stop
(shell/), and clips their output as a job's look does.
"""

import codecs
import secrets
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from core.control import Stopped
from operating_system import process_tree

# The start and the end of a job's output are kept; the middle is dropped
HEAD_BYTES = 8 << 20
TAIL_BYTES = 8 << 20
DRAIN_SECONDS = 2.0


def new_id():
    return f"job-{secrets.token_hex(3)}"


class Spawner:
    """Starts processes from one long-lived thread.

    bwrap's --die-with-parent kills a command when the thread that started it
    exits (PR_SET_PDEATHSIG follows the creating thread), and a session's runner
    thread exits after each turn; a job must outlive it.
    """

    def __init__(self):
        # One worker, and an idle worker never exits
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="spawner")

    def spawn(self, start, spec):
        return self.pool.submit(start, spec).result()


SPAWNER = Spawner()


# Readers open their own OutputFiles for a job. Serialize segment rollover
# with snapshots of the same path without retaining a lock per past job.
_output_locks = tuple(threading.Lock() for _ in range(64))


class OutputFiles:
    """A job's output on disk: the first `head` bytes, then the last `tail` to
    2 × `tail` bytes in rotating files named by where they start. What falls
    between is counted, never kept, so a runaway printer can't fill the disk."""

    def __init__(self, base, head=HEAD_BYTES, tail=TAIL_BYTES):
        self.base = Path(base)
        self.head, self.tail = head, tail
        self.base.parent.mkdir(parents=True, exist_ok=True)
        self.start_file = self.base.with_suffix(".out")
        self.start_file.touch()
        self.lock = _output_locks[hash(self.base) % len(_output_locks)]
        with self.lock:
            self._locate()

    def _locate(self):
        tails = self.tails()
        self.current = tails[-1] if tails else None
        if self.current is None:
            self.size = self.start_file.stat().st_size
        else:
            self.size = self.offset(self.current) + self.current.stat().st_size

    def tails(self):
        found = self.base.parent.glob(f"{self.base.name}.tail-*")
        return sorted(found, key=self.offset)

    @staticmethod
    def offset(path):
        return int(path.name.rsplit("-", 1)[1])

    def add(self, data, final=False):
        """The pump's sink (read_output); `final` changes nothing."""
        if not data:
            return
        with self.lock:
            self._append(data)

    def _append(self, data):
        room = self.head - self.size
        if room > 0:
            with open(self.start_file, "ab") as out:
                out.write(data[:room])
            self.size += min(room, len(data))
            data = data[room:]
        while data:
            if self.current is None or self.current.stat().st_size >= self.tail:
                self.current = self.base.parent / f"{self.base.name}.tail-{self.size}"
                tails = self.tails()
                # Keep the newest full tail file and the one just begun
                for old in tails[:-1]:
                    old.unlink()
                self.current.touch()
            take = self.tail - self.current.stat().st_size
            with open(self.current, "ab") as out:
                out.write(data[:take])
            self.size += min(take, len(data))
            data = data[take:]

    def recent(self, limit):
        """A contiguous tail for a human observer. Rotation may retire an older piece."""
        with self.lock:
            return self._recent(limit)

    def _recent(self, limit):
        position = self.size
        start = max(0, position - limit)
        chunks = []
        for file in [*reversed(self.tails()), self.start_file]:
            offset = 0 if file == self.start_file else self.offset(file)
            if offset >= position:
                continue
            first = max(offset, start)
            try:
                with file.open("rb") as stream:
                    stream.seek(first - offset)
                    chunk = stream.read(position - first)
            except FileNotFoundError:
                break
            if len(chunk) < position - first:
                break
            chunks.append(chunk)
            position = first
            if first <= start:
                break
        return b"".join(reversed(chunks)).decode("utf-8", errors="replace"), position

    def read(self, start):
        """The kept output from byte `start` on, and how much of it was dropped."""
        text, dropped, _ = self.read_through(start, final=True)
        return text, dropped

    def read_through(self, start, *, final=False):
        """Retain an incomplete UTF-8 suffix at the cursor until more bytes arrive."""
        with self.lock:
            pieces = [(0, self.start_file.read_bytes())]
            for path in self.tails():
                try:
                    pieces.append((self.offset(path), path.read_bytes()))
                except FileNotFoundError:
                    # Another process may have retired a tail during enumeration.
                    # Its gap ends at the next retained offset.
                    continue
        chunks = []
        out = bytearray()
        position = start
        dropped = 0
        for offset, data in pieces:
            end = offset + len(data)
            if end <= position:
                continue
            if offset > position:
                chunks.append(out.decode("utf-8", errors="replace"))
                out.clear()
                dropped += offset - position
                position = offset
            out += data[position - offset:]
            position = end
        text, used = codecs.utf_8_decode(out, "replace", final)
        chunks.append(text)
        return "".join(chunks), dropped, position - (len(out) - used)


class Job:
    """One process and the thread that pumps its output and waits for its end.

    `on_end(job, code)` runs in that thread once the process has ended and its
    output is on disk. `stopped_by` says who stopped it, if anyone did."""

    def __init__(self, id, proc, files, on_end):
        self.id = id
        self.proc = proc
        self.files = files
        self.on_end = on_end
        self.state_lock = threading.Lock()
        self.stop_flag = threading.Event()
        self.done = threading.Event()
        self.stopped_by = None
        self.output_error = None
        self.thread = threading.Thread(target=self.run, name=id, daemon=True)

    def start(self):
        self.thread.start()

    def run(self):
        try:
            try:
                read_output(self.proc, self.files, stop=self.stop_flag, reap=False)
            except Stopped:
                process_tree.stop_group(self.proc)
                drain(self.proc, self.files)
            else:
                # Keep the leader pinned until detached group members have exited.
                if process_tree.has_children(self.proc.pid):
                    process_tree.stop_group(self.proc)
            code = self.proc.wait()
            self.proc.stdout.close()
        except BaseException as error:
            self.output_error = str(error) or type(error).__name__
            stop_and_close(self.proc)
            code = self.proc.returncode or 1
        with self.state_lock:
            self.done.set()
        self.on_end(self, code)

    def stop(self, by, *, before_signal=None):
        """Claim the stop before completion and keep persistence outside the lock."""
        with self.state_lock:
            if self.stopped_by is not None or self.done.is_set():
                return False
            self.stopped_by = by
        try:
            if before_signal is not None:
                before_signal(self)
        finally:
            self.stop_flag.set()
        return True


def read_output(proc, output, timeout=None, stop=None, *, reap=True):
    """Drain stdout in chunks, including pipes held open by child processes."""
    deadline = None if timeout is None else time.monotonic() + timeout
    def interval():
        if stop is not None and stop.is_set():
            raise Stopped()
        remaining = None if deadline is None else deadline - time.monotonic()
        if remaining is not None and remaining <= 0:
            raise subprocess.TimeoutExpired(proc.args, timeout)
        return 0.2 if remaining is None else min(0.2, remaining)

    for data in process_tree.read_chunks(proc, interval):
        output.add(data)
    output.add(b"", final=True)
    if not reap:
        process_tree.wait_leader(proc, interval)
        return
    while proc.poll() is None:
        pause = interval()
        try:
            proc.wait(timeout=pause)
        except subprocess.TimeoutExpired:
            continue


def drain(proc, output):
    """True when a pipe held outside the killed group had to be cut off."""
    try:
        read_output(proc, output, timeout=DRAIN_SECONDS)
    except subprocess.TimeoutExpired:
        output.add(b"", final=True)
        return True
    return False


def stop_and_close(proc):
    """Reap the group and release its pipe if ownership could not transfer."""
    try:
        if proc.returncode is None:
            process_tree.stop_group(proc)
        proc.wait()
    finally:
        if proc.stdout is not None:
            proc.stdout.close()


def clip(text, limit):
    """Keep the start and the end of long output, cut the middle."""
    if len(text) <= limit:
        return text
    half = limit // 2
    cut = len(text) - limit
    return f"{text[:half]}\n[... {cut} characters cut ...]\n{text[-half:]}"
