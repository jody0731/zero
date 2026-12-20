"""The creating Job Object owns and reaps all descendants, even on server loss."""

import queue
import subprocess
import threading

from operating_system.windows.process_identity import identity


def pid_start(pid):
    try:
        return str(identity(pid).started_at)
    except OSError:
        return None


def kill_leftover(row):
    # The kernel closes the last non-inheritable job handle on owner exit.
    return False


def has_children(pgid):
    # A completed process releases the whole Job Object in wait().
    return False


def wait_leader(proc, interval):
    while proc.poll() is None:
        timeout = interval()
        try:
            proc.wait(timeout)
        except subprocess.TimeoutExpired:
            continue


def stop_group(proc):
    proc.kill()
    proc.wait(timeout=5)


class OutputPump:
    """Carry the same bounded pipe queue through a foreground-to-job handoff."""

    def __init__(self, stream):
        self.stream = stream
        self.data = queue.Queue(maxsize=16)
        self.finished = False
        self.thread = threading.Thread(target=self.run, name="command output", daemon=True)
        self.thread.start()

    def offer(self, chunk):
        while not self.stream.closed:
            try:
                self.data.put(chunk, timeout=0.1)
                return True
            except queue.Full:
                continue
        return False

    def run(self):
        try:
            while chunk := self.stream.read1(65536):
                if not self.offer(chunk):
                    return
        except (ValueError, OSError) as error:
            self.offer(error)
        finally:
            self.offer(None)


def read_chunks(proc, interval):
    if not hasattr(proc, "output_pump"):
        proc.output_pump = OutputPump(proc.stdout)
    while not proc.output_pump.finished:
        timeout = interval()
        try:
            chunk = proc.output_pump.data.get(timeout=timeout)
        except queue.Empty:
            proc.poll()
            continue
        if chunk is None:
            proc.output_pump.finished = True
            return
        if isinstance(chunk, BaseException):
            raise chunk
        yield chunk
