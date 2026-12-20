"""The app's drawing under load: ZERO's full screen (apps/tui), headless as its
tests drive it (Textual's pilot), on the server the run loads, following one
busy session and every 10 s switching between its view and the session list.
A timer on the drawing loop records how much later than asked it runs (as
DeepSeek Harness's drawing-thread stress does), and each piece of work the
server's events hand the screen is timed on the drawing thread.

    python dev/stress/screen_probe.py OUT SESSION STOP WINDOW
runs until the file STOP exists, then writes its findings within WINDOW (the
run's {"from", "to"}) to OUT.
"""

import asyncio
import json
import sys
import time
from pathlib import Path

if __name__ == "__main__":
    sys.path[0] = str(Path(__file__).resolve().parents[2])

from apps.tui import app as tui  # noqa: E402
from apps.tui.session_list_view import SessionListView  # noqa: E402
from client.connection import Connection  # noqa: E402
from dev.stress.stats import summary, worst_each_second  # noqa: E402
from paths import Paths  # noqa: E402

# The drawing loop's timer, in seconds
TICK_SECONDS = 0.02
# Each view's turn before the switch
VIEW_SECONDS = 10
LATE = {"session view": "drawing: the loop's wait, a session's view",
        "session list": "drawing: the loop's wait, the session list"}
WORK = "drawing: a server event's work on the screen"


def main(argv=None):
    out, session, stop, window = (argv or sys.argv[1:])[:4]
    # Never the desktop's theme: as the screen's tests
    tui.desktop_theme = lambda: "zero-dark"
    samples = {name: [] for name in (*LATE.values(), WORK)}
    handle = tui.ZeroApp.on_work_from_thread

    def timed(self, message):
        at = time.monotonic()
        try:
            return handle(self, message)
        finally:
            samples[WORK].append((at, time.monotonic() - at))

    tui.ZeroApp.on_work_from_thread = timed
    connection = Connection(Paths(), source="stress-screen")
    app = tui.ZeroApp(connection, str(Path.cwd()), session=session)

    async def run():
        async with app.run_test(size=(120, 40)) as pilot:
            switched = time.monotonic()
            while not Path(stop).exists():
                at = time.monotonic()
                await asyncio.sleep(TICK_SECONDS)
                late = max(time.monotonic() - at - TICK_SECONDS, 0.0)
                listing = isinstance(app.screen, SessionListView)
                view = "session list" if listing else "session view"
                samples[LATE[view]].append((at, late))
                if time.monotonic() - switched >= VIEW_SECONDS:
                    switched = time.monotonic()
                    await pilot.press("escape" if listing else "ctrl+o")

    asyncio.run(run())
    try:
        span = json.loads(Path(window).read_text())
        start, end = span["from"], span["to"]
    except (OSError, ValueError, KeyError):
        start, end = float("-inf"), float("inf")
    stages, series = {}, {}
    for name, rows in samples.items():
        rows = [r for r in rows if start <= r[0] <= end]
        found = summary([r[1] for r in rows])
        if found is not None:
            stages[name] = found
            series[name] = worst_each_second(rows, start if rows else 0)
    Path(out).write_text(json.dumps({"stages": stages, "series": series}))


if __name__ == "__main__":
    main()
