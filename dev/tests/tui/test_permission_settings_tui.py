"""Exercise terminal permission controls against a running server."""

import tomllib

from textual.widgets import OptionList

from apps.tui import main as tui
from apps.tui.app import ZeroApp
from apps.tui.dialogs import ChoiceView
from apps.tui.settings_view import SessionRow, SettingsView
from client.connection import Connection
from helpers import in_process_server
from test_tui import dark_desktop, drive, shown, until

MODES = ("readOnly", "workspace", "full")
NETWORKS = ("off", "on")


async def enter(pilot, text):
    pilot.app.fill_input(text)
    await pilot.press("enter")


async def choose(pilot, value):
    # The list is queryable before mount selects the current setting.
    await until(pilot, lambda: isinstance(pilot.app.screen, ChoiceView)
                and pilot.app.screen.is_mounted and pilot.app.screen.query(OptionList))
    picker = pilot.app.screen
    values = picker.values or picker.choices
    options = picker.query_one(OptionList)
    options.highlighted = values.index(value)
    assert values[options.highlighted] == value
    await pilot.press("enter")
    await until(pilot, lambda: pilot.app.screen is not picker)


def test_tui_cycles_and_sets_all_mode_network_pairs(paths, tmp_path, monkeypatch):
    config = paths.home / "config.toml"
    config.write_text('mode = "readOnly"\nmodel = "scripted"\n')
    with in_process_server(paths, [{"content": "Answered."}], monkeypatch):
        connection = Connection(paths)
        app = ZeroApp(connection, str(tmp_path), defaults=connection.hello())

        async def steps(pilot):
            assert app.session_value("mode") == "readOnly"
            for mode in ("workspace", "readOnly"):
                await pilot.press("shift+tab")
                assert app.session_value("mode") == mode
            await enter(pilot, "/mode full")
            assert app.session_value("mode") == "full"

            for network in NETWORKS:
                await enter(pilot, f"/network {network}")
                assert (app.session_value("mode"), app.session_value("network")) == ("full", network)
            await enter(pilot, "/network")
            view = app.screen
            assert isinstance(view, SettingsView)
            await until(pilot, lambda: view.rows and app.requests.open == 0)
            assert view.rows[view.selected].name == "network"
            await pilot.press("enter")
            assert app.screen.values == list(NETWORKS)
            await choose(pilot, "off")
            await until(pilot, lambda: app.requests.open == 0)
            await pilot.press("escape")
            assert app.session_value("network") == "off"
            assert " · off" not in shown(app.view.query_one("#status"))

            await enter(pilot, "Hello")
            await until(pilot, lambda: app.client.session and not app.client.running)
            session = app.client.session
            initial = connection.runs_with(session)
            assert (initial["mode"], initial["network"]) == ("full", "off")

            await enter(pilot, "/settings")
            view = app.screen
            assert isinstance(view, SettingsView)
            await until(pilot, lambda: view.rows and app.requests.open == 0)
            current = {row.name: i for i, row in enumerate(view.rows) if isinstance(row, SessionRow)}
            assert current["network"] == current["mode"] + 1
            for mode in MODES:
                view.selected = current["mode"]
                view.action_change()
                await choose(pilot, mode)
                for network in NETWORKS:
                    view.selected = current["network"]
                    view.action_change()
                    await choose(pilot, network)
                    await until(pilot, lambda: app.requests.open == 0)
                    runs = connection.runs_with(session)
                    assert (runs["mode"], runs["network"]) == (mode, network)
            assert connection.hello()["mode"] == "readOnly"
            assert connection.hello()["network"] == "on"

        drive(app, steps)


def test_tui_subagent_overrides_reach_first_turn_and_live_session(paths, tmp_path, monkeypatch):
    config = paths.home / "config.toml"
    config.write_text('mode = "workspace"\nmodel = "scripted"\nsubagents = true\n'
                      'subagent_model = "scripted"\nsubagent_effort = "high"\n')
    original = config.read_bytes()
    with in_process_server(paths, [{"content": "Answered."}], monkeypatch):
        connection = Connection(paths)
        app = ZeroApp(connection, str(tmp_path), defaults=connection.hello())

        async def steps(pilot):
            async def change(name):
                view = app.screen
                assert isinstance(view, SettingsView)
                await until(pilot, lambda: view.rows and app.requests.open == 0)
                view.selected = next(i for i, row in enumerate(view.rows)
                                     if isinstance(row, SessionRow) and row.name == name)
                view.action_change()

            await enter(pilot, "/settings")
            await change("subagent_effort")
            await until(pilot, lambda: isinstance(app.screen, ChoiceView))
            assert "inherit session effort" in app.screen.choices
            assert app.screen.current.startswith("high")
            await pilot.press("escape")
            await until(pilot, lambda: isinstance(app.screen, SettingsView))
            assert app.client.draft_settings() == {}

            await change("subagent_effort")
            await choose(pilot, "")
            await change("subagent_model")
            await choose(pilot, "session model")
            await change("subagents")
            await until(pilot, lambda: app.requests.open == 0)
            expected = {"subagents": False, "subagent_model": None, "subagent_effort": None}
            assert app.client.draft_settings() == expected
            for name, value in expected.items():
                assert app.screen.now[name] is value
            view = app.screen
            view.selected = next(i for i, row in enumerate(view.rows)
                                 if isinstance(row, SessionRow) and row.name == "subagent_effort")
            view.draw()
            await pilot.resize_terminal(46, 18)
            await until(pilot, lambda: "inherit session effort" in shown(view.query_one("#preview")))
            assert max(map(len, shown(view.query_one("#rows")).splitlines())) <= 42
            await pilot.resize_terminal(104, 34)
            await until(pilot, lambda: "inherit session effort" not in shown(view.query_one("#preview")))
            assert "inherit session effort" in shown(view.query_one("#rows"))
            await pilot.press("escape")

            await enter(pilot, "Hello")
            await until(pilot, lambda: app.client.session and not app.client.running)
            session = app.client.session
            first = connection.runs_with(session)
            for name, value in expected.items():
                assert first[name] is value

            await enter(pilot, "/settings")
            await change("subagents")
            await change("subagent_effort")
            await choose(pilot, "default")
            await until(pilot, lambda: app.requests.open == 0)
            live = connection.runs_with(session)
            assert live["subagents"] is True
            assert live["subagent_model"] is None
            assert live["subagent_effort"] == "default"
            assert config.read_bytes() == original

        drive(app, steps)


def test_tui_shows_each_pending_permission_setting(paths, tmp_path, monkeypatch):
    script = [{"tools": [("ask", {"question": "Continue?"})]}]
    with in_process_server(paths, script, monkeypatch):
        connection = Connection(paths)
        session = connection.send("Ask me", workspace=str(tmp_path), network="off")["session"]
        app = ZeroApp(connection, str(tmp_path), session=session, defaults=connection.hello())

        async def steps(pilot):
            def status():
                return shown(app.view.query_one("#status"))

            await until(pilot, lambda: app.row() and app.row()["ask"])
            assert status().startswith("workspace") and " · off" not in status()
            assert connection.set(session, network="on")["next_turn"]
            await until(pilot, lambda: "network" in (app.row().get("pending") or ()))
            assert "next turn" not in status()
            assert connection.set(session, mode="readOnly")["next_turn"]
            await until(pilot, lambda: status().startswith("readOnly (next turn)"))
            assert status().count("next turn") == 1

        drive(app, steps)


def test_tui_accepts_an_explicit_launch_and_saves_current_modes(paths, tmp_path, monkeypatch):
    config = paths.home / "config.toml"
    config.write_text('mode = "workspace"\nmodel = "scripted"\nnetwork = "off"\n'
                      'queue_messages = true\ncustom = "keep"\njudge_model = "retired"\n')
    original = config.read_bytes()
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)

    with in_process_server(paths, [{"content": "Answered."}], monkeypatch):
        connection = Connection(paths)

        def launch(arguments, steps):
            monkeypatch.setattr("apps.tui.app.run_full_screen",
                                lambda connection, cwd, **options:
                                drive(ZeroApp(connection, cwd, **options), steps))
            tui.interactive(connection, tui.parser().parse_args(["new", *arguments]),
                            str(tmp_path), lambda: False)

        async def explicit(pilot):
            app = pilot.app
            assert app.defaults["queue_messages"] is True
            assert app.screen is app.view
            await enter(pilot, "Hello")
            await until(pilot, lambda: app.client.session and not app.client.running)
            runs = connection.runs_with(app.client.session)
            assert (runs["mode"], runs["network"]) == ("workspace", "off")

        async def save(pilot):
            app = pilot.app
            app.set_setting("mode", "full")
            await until(pilot, lambda: app.defaults["mode"] == "full")
            assert shown(app.view.query_one("#status")).startswith("full")

        launch(["--mode", "workspace", "--network", "off"], explicit)
        assert config.read_bytes() == original
        launch([], save)
        assert connection.hello()["mode"] == "full"
        saved = tomllib.loads(config.read_text())
        assert (saved["mode"], saved["network"], saved["model"], saved["custom"]) == (
            "full", "off", "scripted", "keep")
        assert saved["queue_messages"] is True
        assert "judge_model" not in saved
