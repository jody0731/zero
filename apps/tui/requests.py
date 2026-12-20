"""Run ordered server requests off Textual's drawing thread and deliver
their results on the UI loop. Independent lanes keep stop and navigation
responsive during a slow upload, lookup or recording.
"""

import queue
import threading

# Requests that may wait at once; past it a new one is refused at once (a
# server that answers nothing must not pile up the user's every key)
WAITING_MAX = 32


class Requests:
    """`submit(work, then, failed, lane="normal")`: runs `work()` off the
    drawing thread, then hands `then(result)` or `failed(error)` to `deliver`.
    The normal lane preserves edit order. Status, lookups, uploads, dictation and
    urgent actions each have their own bounded queue, started on first use."""

    def __init__(self, deliver, waiting_max=WAITING_MAX):
        self.deliver = deliver
        self.waiting = queue.Queue(maxsize=waiting_max)
        self.lanes = {
            "normal": self.waiting,
            "lookup": queue.Queue(maxsize=waiting_max),
            "status": queue.Queue(maxsize=waiting_max),
            "upload": queue.Queue(maxsize=waiting_max),
            "dictation": queue.Queue(maxsize=waiting_max),
            "urgent": queue.Queue(maxsize=waiting_max),
        }
        # Requests submitted and not yet answered, the one running included
        self.open = 0
        self.settled = threading.Condition()
        self.threads = {}

    def submit(self, work, then=None, failed=None, *, lane="normal"):
        box = self.lanes[lane]
        try:
            with self.settled:
                self.open += 1
                box.put_nowait((work, then, failed))
                if lane not in self.threads:
                    name = "tui-requests" if lane == "normal" else f"tui-{lane}"
                    worker = threading.Thread(target=self.run, args=(box,), name=name, daemon=True)
                    worker.start()
                    self.threads[lane] = worker
        except queue.ShutDown:
            self.done()
        except queue.Full:
            self.done()
            error = TimeoutError(
                f"ZERO's server hasn't answered; {box.maxsize} "
                "requests wait, and this one is dropped"
            )
            if failed is not None:
                failed(error)

    def run(self, box):
        while True:
            try:
                work, then, failed = box.get()
            except queue.ShutDown:
                return
            try:
                result = work()
            except Exception as error:
                if failed is not None:
                    self.deliver(failed, error)
            else:
                if then is not None:
                    self.deliver(then, result)
            finally:
                self.done()

    def done(self):
        with self.settled:
            self.open -= 1
            self.settled.notify_all()

    def wait_answered(self, timeout=None):
        """True once every request made so far has its answer handed on."""
        with self.settled:
            return self.settled.wait_for(lambda: self.open == 0, timeout)

    def stop(self):
        """The threads end after the requests already waiting."""
        for box in self.lanes.values():
            box.shutdown()
