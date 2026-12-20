"""Drive the packaged Textual app inside the current generation's own interpreter."""

import asyncio
from pathlib import Path
import sys


sys.path.insert(0, sys.argv[1])
from installation import install_folder
from apps.tui.app import ZeroApp
from apps.tui.updates_view import UpdatesView
from client import launcher
from client.connection import Connection
from paths import Paths
from protocol.version import REQUIRED_FEATURES


async def drive():
    install_folder.hold_engine()
    paths = Paths()
    client = Connection(paths, ensure=lambda: launcher.ensure_server(paths))
    hello = client.hello()
    assert set(REQUIRED_FEATURES).issubset(hello["features"]) and not hello["development"]
    assert hello["version"] == sys.argv[2]
    directory = str(Path.cwd().resolve())
    sid = client.start("TUI proof", workspace=directory)["session"]
    assert client.updates(check=True)["engine"]["available"]
    app = ZeroApp(client, directory, session=sid, defaults=dict(hello, updates=True))
    async with app.run_test(size=(96, 24)) as pilot:
        async with asyncio.timeout(45):
            while not (app.update_available and app.client.session == sid and not app.requests.open):
                await pilot.pause(0.05)
            await pilot.press(*"/update", "enter")
            while not (isinstance(app.screen, UpdatesView) and app.screen.result):
                await pilot.pause(0.05)
        view = app.screen
        assert sys.argv[4] in str(view.query_one("#update-summary").render())
        await pilot.press("u")
        async with asyncio.timeout(300):
            while view.working or view.applying:
                await pilot.pause(0.2)
        message = str(view.query_one("#update-summary").render())
        assert f"Engine {sys.argv[3]} is running" in message, message
        await pilot.press("escape")
        assert app.client.session == sid
        assert client.hello()["pid"] != hello["pid"] and client.hello()["version"] == sys.argv[3]
        new = client.start("Added after restart", workspace=directory)["session"]
        async with asyncio.timeout(45):
            while not any(row["id"] == new for row in app.lists.sessions):
                await pilot.pause(0.1)
        assert install_folder.installed().release(sys.argv[2]).exists()
        print("Verified TUI release preview, apply key and a live session list while still leasing the older engine.", flush=True)


asyncio.run(drive())
