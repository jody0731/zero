"""Use the desktop clipboard when available, with an optional terminal fallback."""

import os
import shutil
import subprocess

from operating_system import native


# What `copy` says when only the terminal was asked
TERMINAL = "the terminal (OSC 52)"
# A tool that hangs gives up after this many seconds
TIMEOUT_SECONDS = 3


commands = native("terminal").clipboard_commands


def copy(text, osc52, env=None, which=shutil.which, run=subprocess.run):
    """Put `text` on the clipboard; return what took it. `osc52(text)` asks
    the terminal, when no tool did."""
    for argv, _ in commands(os.environ if env is None else env):
        if which(argv[0]) is None:
            continue
        try:
            # wl-copy stays behind to serve the clipboard: no pipes held open
            done = run(argv, input=text.encode(), stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=TIMEOUT_SECONDS)
        except (OSError, subprocess.SubprocessError):
            continue
        if done.returncode == 0:
            return argv[0]
    osc52(text)
    return TERMINAL


def paste(env=None, which=shutil.which, run=subprocess.run):
    """The clipboard's text, or None when no tool reads it or it's empty."""
    for _, argv in commands(os.environ if env is None else env):
        if which(argv[0]) is None:
            continue
        try:
            done = run(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                       timeout=TIMEOUT_SECONDS)
        except (OSError, subprocess.SubprocessError):
            continue
        if done.returncode == 0 and done.stdout:
            return done.stdout.decode(errors="replace")
    return None
