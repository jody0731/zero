"""Exercise the terminal and CLI jumps against the real server and a local model directory."""

from contextlib import contextmanager
import os
from pathlib import Path
import sys
import threading

import pytest
from rich.cells import cell_len

from apps.tui import main
from apps.tui.accounts_view import AccountsView
from apps.tui.app import ZeroApp
from apps.tui.connect_view import ClientsView, ServersView
from apps.tui.settings_view import SessionRow, SettingsView
from apps.tui.status_view import StatusView
from apps.tui.system_view import SystemView
from client.connection import Connection
from components.mcp_servers import listed
from fake_server import FakeServer
from helpers import server_process
from test_tui import dark_desktop, drive, shown, until


@contextmanager
def connected(paths, tmp_path):
    with FakeServer(models=["scripted"]) as local:
        (paths.home / "models.toml").write_text(
            f'[ollama]\ncontext_window = 128000\nurl = "{local.url}"\n', encoding="utf-8")
        (paths.home / "config.toml").write_text(
            'model="scripted"\nnetwork="on"\nsearch_service="off"\n', encoding="utf-8")
        listed.add(listed.Entry(name="library", command=sys.executable),
                   paths.home / "mcp_servers.toml")
        with server_process(paths, tmp_path, [], use_config=True):
            actor = {"kind": "caller", "id": "preview", "label": "Research assistant"}
            Connection(paths, source="mcp", actor=actor).hello()
            yield Connection(paths)


async def capture(pilot, name):
    folder = os.environ.get("ZERO_TUI_SHOTS")
    if folder:
        await pilot.pause()
        app = pilot.app
        svg = app.export_screenshot(title="ZERO")
        (Path(folder) / f"tui-{name}-{app.size.width}.svg").write_text(svg, encoding="utf-8")


async def settled(pilot, kind):
    app = pilot.app
    await until(pilot, lambda: isinstance(app.screen, kind) and app.screen.is_mounted
                and app.requests.open == 0)
    await pilot.pause()
    return app.screen


@pytest.mark.parametrize("size", [(112, 32), (45, 19)])
def test_settings_status_routes_live_off_and_appended_rows(paths, tmp_path, size):
    with connected(paths, tmp_path) as client:
        app = ZeroApp(client, str(tmp_path), defaults=client.hello())

        async def steps(pilot):
            app.command("/settings", "")
            general = await settled(pilot, SettingsView)
            assert "status" in general.rows
            for group in ("Current session", "Defaults"):
                fields = [row.name for row in general.rows if general.heading(row) == group]
                first = fields.index("search_service")
                assert fields[first:first + 6] == [
                    "search_service", "stt_service", "tts_service", "image_service",
                    "video_service", "auto_speak",
                ]
            await capture(pilot, "general")
            await pilot.press("right")
            assert general.heading(general.rows[general.selected]) == "Defaults"
            await capture(pilot, "defaults")
            await pilot.press("s")
            status = await settled(pilot, StatusView)
            assert status.core_count == 2
            assert [row["state"] for row in status.rows[:2]] == ["live", "live"]
            assert status.rows[2]["state"] == "off"
            assert status.rows[-1]["name"] == "Research assistant"
            listing = status.query_one("#status-rows")
            body = shown(listing)
            assert body.startswith("CORE") and "EXTENSIONS" in body
            assert status.regions[0].y == 1
            assert all(cell_len(line) <= listing.size.width for line in body.splitlines())
            await capture(pilot, "status")
            await pilot.click("#status-verify")
            status = await settled(pilot, StatusView)
            assert not status.pending and all(row["state"] == "live" for row in status.rows[:2])
            await pilot.click("#status-rows", offset=(5, status.regions[0].y))
            destination = await settled(pilot, SettingsView)
            assert destination.rows[destination.selected].name == "model"
            await pilot.press("escape")
            await settled(pilot, StatusView)

            async def jump(key, kind):
                status.selected = next(i for i, item in enumerate(status.rows) if item["id"] == key)
                status.draw()
                await pilot.press("enter")
                return await settled(pilot, kind)

            destination = await jump("image", SettingsView)
            row = destination.rows[destination.selected]
            assert isinstance(row, SessionRow) and row.name == "image_service"
            await pilot.press("escape")
            await settled(pilot, StatusView)
            system = await jump("shell", SystemView)
            assert system.focus_area == "sandbox" and system.diagnostics
            await capture(pilot, "health")
            await pilot.press("escape")
            await settled(pilot, StatusView)
            destination = await jump("desktop", SettingsView)
            assert destination.rows[destination.selected].name == "computer_idle_minutes"
            assert "Screen capture" in destination.computer_access
            await pilot.press("escape")
            await settled(pilot, StatusView)
            accounts = await jump("mcp-library", AccountsView)
            target = accounts.rows[accounts.selected]
            assert (target.owner, target.name) == ("mcp", "library")
            await pilot.press("escape")
            await settled(pilot, StatusView)
            clients = await jump(status.rows[-1]["id"], ClientsView)
            assert "Research assistant" in shown(clients.query_one("#help"))
            await pilot.press("escape")
            await settled(pilot, StatusView)
            await pilot.press("escape", "c")
            await settled(pilot, ServersView)
            await capture(pilot, "connections")

        drive(app, steps, size=size)


def test_cli_open_targets_default_and_explicit_session_without_switching_scopes(paths, tmp_path, monkeypatch):
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)
    with connected(paths, tmp_path) as client:
        sid = client.start("Check the launch", workspace=str(tmp_path), network="off")["session"]
        client.set(sid, search_service="auto")
        for flags, field in ((["--status", "reasoning"], "model"),
                             (["--status", "search", "--session", sid], "network")):
            async def steps(pilot):
                view = await settled(pilot, SettingsView)
                row = view.rows[view.selected]
                assert row.name == field
                assert isinstance(row, SessionRow) == (field == "network")
                assert pilot.app.client.session == (sid if field == "network" else None)

            monkeypatch.setattr("apps.tui.app.run_full_screen",
                                lambda connection, cwd, **options:
                                drive(ZeroApp(connection, cwd, **options), steps))
            main.interactive(client, main.parser().parse_args(flags), str(tmp_path), lambda: False)


def test_closing_status_while_verifying_drops_the_late_callback(paths, tmp_path, monkeypatch):
    started, finish = threading.Event(), threading.Event()
    with connected(paths, tmp_path) as client:
        read = client.status
        app = ZeroApp(client, str(tmp_path), defaults=client.hello())

        def paused(**options):
            if options["verify"]:
                started.set()
                assert finish.wait(5)
            return read(**options)

        monkeypatch.setattr(client, "status", paused)

        async def steps(pilot):
            app.command("/settings", "")
            await settled(pilot, SettingsView)
            await pilot.press("s")
            view = await settled(pilot, StatusView)
            await pilot.press("v")
            await until(pilot, started.is_set)
            await pilot.press("escape")
            assert not view.is_attached
            finish.set()
            await settled(pilot, SettingsView)

        drive(app, steps)
