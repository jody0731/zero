"""One microphone lifetime, owned by the calling draft until stop or cancel."""

import threading
from contextlib import suppress

from apps.tui.widgets import ERRORS
from operating_system import audio


class Dictation:
    def __init__(self, connection):
        self.connection = connection
        self.stopped = threading.Event()
        self.cancelled = threading.Event()
        # Only the UI thread reads or writes the pending composer submission.
        self.submission = None

    def stop(self, cancel=False):
        if cancel:
            self.cancelled.set()
        self.stopped.set()

    def record(self, options, started, preview):
        """The worker owns the recorder and server lifecycle, even during shutdown."""
        if self.stopped.is_set():
            return
        reply = self.connection.start_dictation(**options)
        did = reply["dictation_id"]
        try:
            if not self.stopped.is_set():
                self.listen(did, int(reply.get("sample_rate") or 16000), started, preview)
                if not self.cancelled.is_set():
                    return self.connection.stop_dictation(did, allow_draft=True)
        except Exception:
            with suppress(*ERRORS):
                self.connection.cancel_dictation(did)
            raise
        self.connection.cancel_dictation(did)

    def listen(self, did, rate, started, preview):
        mic = audio.MicCapture(sample_rate=rate)
        seq = 0
        errors = []

        def send(pcm):
            # The recorder's reader calls these in order. Each chunk must reach
            # the server before the next sequence number is used.
            nonlocal seq
            if not self.stopped.is_set():
                self.connection.send_dictation_chunk(did, seq, pcm, sample_rate=rate)
                seq += 1

        def failed(error):
            errors.append(error)
            self.stopped.set()

        # Interim results are optional. Closing the watch interrupts its reader.
        watch = None
        with suppress(*ERRORS):
            watch = self.connection.watch_dictation(did)

        def follow():
            with suppress(*ERRORS):
                finalized = ""
                for event in watch:
                    if self.stopped.is_set():
                        break
                    if event.get("event") in ("interim", "final"):
                        text = (finalized + " " + event["text"]).strip()
                        if event["event"] == "final":
                            finalized = text
                        preview(text)

        try:
            if self.stopped.is_set():
                self.cancelled.set()
                return
            if not mic.start(send, on_error=failed):
                raise OSError("Could not start the microphone. Use /dictate PATH for a file.")
            if watch is not None:
                threading.Thread(target=follow, name="tui-dictation-watch", daemon=True).start()
            started()
            self.stopped.wait()
        finally:
            mic.stop()
            if watch is not None:
                watch.close()
        if errors:
            raise errors[0]
