"""A local lease for the installed HTTP listener, independent of its open tabs.

The listening process owns the lock from bind through close. A launcher can
request that particular listener's retirement without a network control route,
a process signal, or trusting a stale PID after a crash.
"""

from contextlib import contextmanager
import json
import os
import secrets
import time

from operating_system import files, home_lock, locks
from paths import read_bounded_inside, write_whole


class WebHost:
    def __init__(self, store, home):
        self.key = store.leases / (home_lock.home_id(home) + ".web")
        self.registration = self.key.with_suffix(".listener")

    @contextmanager
    def serving(self, generation, port):
        token = secrets.token_hex(16)
        handle = files.open(self.key, os.O_RDWR | os.O_CREAT | files.O_NOFOLLOW, 0o600)
        try:
            # A brief reader may be checking the previous process's lease.
            deadline = time.monotonic() + 1
            while True:
                try:
                    locks.lock(handle, blocking=False)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.02)
            value = dict(version=generation, port=port, token=token, pid=os.getpid())
            write_whole(self.registration, json.dumps(value), 0o600)
            try:
                yield self._request(token).exists
            finally:
                self.registration.unlink(missing_ok=True)
        finally:
            files.close(handle)

    def _request(self, token):
        return self.key.with_suffix(f".{token}.retire")

    def active(self):
        if not self.registration.is_file():
            return None
        try:
            handle = files.open(self.key, os.O_RDONLY | files.O_NOFOLLOW)
        except FileNotFoundError:
            return None
        try:
            try:
                locks.lock(handle, blocking=False)
            except BlockingIOError:
                try:
                    value, clipped = read_bounded_inside(self.key.parent, self.registration.name, 1024)
                    record = json.loads(value)
                    token = record["token"]
                    if clipped or len(token) != 32 or bytes.fromhex(token).hex() != token:
                        raise ValueError("Invalid HTTP door identity.")
                    return record
                except FileNotFoundError:
                    return None
            return None
        finally:
            files.close(handle)

    def retire(self, *, keep=None, seconds=10):
        """Called with the HTTP launch lock. Return the departed listener."""
        current = self.active()
        if current is None or (current["version"], current["port"]) == keep:
            return None
        request = self._request(current["token"])
        write_whole(request, "", 0o600)
        try:
            deadline = time.monotonic() + seconds
            while self.active() == current:
                if time.monotonic() >= deadline:
                    raise TimeoutError("The previous ZERO HTTP door is still closing.")
                time.sleep(0.05)
            return current
        finally:
            request.unlink(missing_ok=True)
