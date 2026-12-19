"""A detached server launched on demand under the calling user."""

import os
from pathlib import Path
import subprocess


# Windows command admission probes have separate 5, 12 and 5 second deadlines.
# Allow for all three plus first-load scanning of the runtime.
start_seconds = 35
needs_supervisor = False


def available(run=subprocess.run):
    return False


def detached():
    return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW,
            "cwd": Path(os.environ["SystemRoot"])}
