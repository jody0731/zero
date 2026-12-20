"""Use a two-second idle timeout for the listener started by Electron."""

from functools import partial
import json
from pathlib import Path
import sys


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from apps.http_door import desktop, launcher
    from paths import Paths

    paths = Paths()
    launcher.ensure_door = partial(launcher.ensure_door, managed=False,
                                   command=[*launcher.door_command(), "--idle-seconds", "2"])
    if sys.argv[1:] == ["--startup"]:
        result = desktop.startup(paths, json.load(sys.stdin))
        result["bridge"][-1] = __file__
    else:
        result = desktop.handle(paths, json.load(sys.stdin))
    print(json.dumps(result))
