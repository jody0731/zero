"""The authenticated door launches one terminal host per one-use admission."""

import json
import os
from pathlib import Path
import subprocess
import threading

from operating_system import SYSTEM, python_command


def environment():
    env = {key: value for key, value in os.environ.items()
           if not key.upper().startswith(("ELECTRON_", "ZERO_", "NODE_", "PYTHON", "LISTEN_"))
           and key not in {"INVOCATION_ID", "JOURNAL_STREAM", "NOTIFY_SOCKET", "SHLVL", "OLDPWD", "PWD"}}
    if home := os.environ.get("ZERO_HOME"):
        env["ZERO_HOME"] = home
    env.update(TERM="xterm-256color", COLORTERM="truecolor")
    return env


def check_directory(directory, identity):
    path = Path(directory)
    if not path.is_absolute() or path == path.parent or path.resolve(strict=True) != path:
        raise ValueError("Reopen the checkout after choosing its location.")
    info = path.stat()
    if (info.st_dev, info.st_ino) != tuple(identity):
        raise ValueError("The checkout changed. Reopen the session.")


def launch_host(script, home, admission):
    """Keep the helper outside the server command tree. Its only authority
    travels on stdin. The private server connection owns the shell lifetime.
    """
    options = ({"creationflags": subprocess.CREATE_NO_WINDOW} if SYSTEM == "windows"
               else {"start_new_session": True})
    env = environment()
    env["ZERO_HOME"] = str(home)
    child = subprocess.Popen([*python_command(), str(script)], env=env,
                             stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, **options)
    try:
        with child.stdin:
            child.stdin.write(json.dumps(admission).encode())
        threading.Thread(target=child.wait, daemon=True, name="terminal-exit").start()
    except BaseException:
        child.kill()
        child.wait()
        raise
