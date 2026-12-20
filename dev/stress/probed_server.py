"""ZERO's server as `zero server` runs it (server/main.py's run, on the home
ZERO_HOME names), with the probes put in first (probes.py). When it stops, the
probes' findings within the run's window are written out.

    python dev/stress/probed_server.py OUT WINDOW SCRATCH_LIST
OUT: the findings' JSON. WINDOW: a JSON file, {"from": t, "to": t} on the
monotonic clock, written by the run before the server stops (none: all of
it). SCRATCH_LIST: where each scratch folder the sandbox makes is listed.
"""

import json
import sys
from pathlib import Path

if __name__ == "__main__":
    sys.path[0] = str(Path(__file__).resolve().parents[2])

import server.main  # noqa: E402
from dev.stress import probes  # noqa: E402
from paths import Paths  # noqa: E402


def main(argv=None):
    out, window, scratch_list = (argv or sys.argv[1:])[:3]
    stop = probes.install(scratch_list)
    try:
        server.main.run(Paths())
    finally:
        stop.set()
        found = None
        try:
            span = json.loads(Path(window).read_text())
            found = (span["from"], span["to"])
        except (OSError, ValueError, KeyError):
            pass
        probes.dump(out, found)


if __name__ == "__main__":
    main()
