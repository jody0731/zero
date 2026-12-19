"""Bounded startup and teardown for owned computer workers."""

import subprocess
import time


START_TIMEOUT_SECONDS = 12
STOP_TIMEOUT_SECONDS = 3
VISIBLE_STOP_TIMEOUT_SECONDS = 5.0


def wait_for(process, ready, name, *, timeout_seconds=START_TIMEOUT_SECONDS):
    deadline = time.monotonic() + timeout_seconds
    while True:
        if process is not None and process.poll() is not None:
            raise OSError(f"{name} exited during startup (status {process.returncode}).")
        if found := ready():
            return found
        if time.monotonic() >= deadline:
            raise TimeoutError(f"{name} did not become ready.")
        time.sleep(0.025)


def stop_process(process, *, timeout_seconds=STOP_TIMEOUT_SECONDS):
    if process is None:
        return
    if process.poll() is None:
        process.terminate()
    try:
        process.wait(timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
