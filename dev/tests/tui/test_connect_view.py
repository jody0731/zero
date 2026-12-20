"""Connecting a model from the screen (apps/tui/connect_view.py): "Connect
a model" in front when new sessions' model can't start, and "Models and
keys" in the settings. The server's side is the real service (model/service.py) on
the test's own home; servers are fake ones on localhost (fake_server.py).
The first test is the checkpoint's whole road: a fresh home with no keys
reaches a working session through the view alone."""

import asyncio
import os
from pathlib import Path
import threading
import tomllib

import pytest
from credential_fixtures import saved_model_key
from fake_server import FakeServer
from helpers import server_process
from model_key_fixture import (
    DEFAULT_MODEL,
    EXISTING_MODEL,
    FIRST_MODELS,
    NEW_KEY,
    REPLACEMENT_KEY,
    RETRIED_MODELS,
    RETRY_KEY,
    ROTATED_MODELS,
    SAVED_KEY,
    context_picker_fixture, model_key_fixture, picker_directory,
    saved_model_key,
    screenshot_path,
    seed_model_picker_session,
)
from test_tui import FakeZeroServer, drive, shown, until

import assembly
import components.model.servers as servers
import paths as where
import settings
from client.connection import Connection, ProtocolError
from protocol import entries as wire_entries
from server.main import build_runtime
from server.server import Server
from components.model.service import ModelService


@pytest.fixture(autouse=True)
def dark_desktop(monkeypatch):
    from apps.tui import app
    monkeypatch.setattr(app.terminal, "GDBUS", None)


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    """A home with no keys, no servers of its own and no default."""
    for name in servers.key_envs():
        monkeypatch.delenv(name, raising=False)
    for path in (where.models_file(), where.config_file()):
        path.unlink(missing_ok=True)


class ZeroServerWithModels(FakeZeroServer):
    """The fake server's sessions, with the real service's connect messages."""

    def __init__(self):
        super().__init__([], {})
        self.service = ModelService(config=settings.Config())

    def part_call(self, which, /, **fields):
        reply = getattr(self.service, f"{which}_message")(fields)
        if not reply["ok"]:
            raise ProtocolError(reply["error"])
        return reply

    def servers(self):
        return self.part_call("servers")

    def probe(self, **fields):
        reply = self.part_call("probe", **fields)
        return reply["url"], reply["models"]

    def model_window(self, model, **fields):
        return self.part_call("window", model=model, **{
            key: value for key, value in fields.items() if value is not None
        })

    def set_model_window(self, model, url, context_window):
        return self.part_call("set_window", model=model, url=url,
                              context_window=context_window)

    def connect(self, name, model, **fields):
        given = {k: v for k, v in fields.items() if v is not None}
        return self.part_call("connect", name=name, model=model, **given)

    def disconnect(self, name):
        return self.part_call("disconnect", name=name)


def toml(path):
    return tomllib.loads(path.read_text()) if path.exists() else {}


def is_view(app, name):
    return type(app.screen).__name__ == name


async def answer(pilot, app, text=""):
    """Type into the prompt in front and press Enter."""
    await until(pilot, lambda: is_view(app, "PromptView"))
    field = app.screen.query_one("#answer")
    field.value = text
    await pilot.press("enter")


async def pick(pilot, app, choice):
    """Choose a line of the pick list in front."""
    await until(pilot, lambda: is_view(app, "ChoiceView"))
    view = app.screen
    for _ in range(view.choices.index(choice)):
        await pilot.press("down")
    await pilot.press("enter")


def test_a_fresh_home_reaches_a_working_session_through_the_view_alone(
        paths, tmp_path):
    from apps.tui.app import ZeroApp

    # The test home's Ollama line would be a server connected: none here
    where.models_file().unlink()
    runtime = build_runtime(paths, config=settings.Config())
    zero = Server(runtime, paths)
    ready = threading.Event()
    thread = threading.Thread(target=zero.serve, kwargs={"ready": ready})
    thread.start()
    assert ready.wait(10)
    workspace = tmp_path / "work"
    workspace.mkdir()
    try:
        with FakeServer(models=["small"], reply="hi from my own server") as server:
            connection = Connection(paths)
            greeting = connection.hello()
            assert greeting["model"] is None
            app = ZeroApp(connection, str(workspace), defaults={
                name: greeting.get(name)
                for name in ("mode", "model", "modes", "default_model")
            })

            async def steps(pilot):
                await until(pilot, lambda: is_view(app, "ServersView")
                            and app.screen.rows)
                assert "Connect a model" in shown(app.screen.query_one(
                    ".view-title"))
                # The last row: a server of one's own
                await pilot.press("up", "enter")
                await answer(pilot, app, server.url.removesuffix("/v1"))
                # No key: a local server takes none
                await answer(pilot, app, "")
                await pick(pilot, app, "small")
                await answer(pilot, app, "mine")
                # The fake reports no window: it is asked
                await answer(pilot, app, "65536")
                await until(pilot, lambda: app.screen is app.view, timeout=15)
                assert app.defaults["model"] == "mine/small"
                await pilot.press(*"Say hi.", "enter")
                await until(pilot, lambda: bool(app.client.session))
                session = app.client.session
                await until(pilot, lambda: any(
                    wire_entries.entry_type(row) == "sessions/turn_end"
                    for row in connection.read(session)["records"]
                ), timeout=20)
                last = next(
                    row for row in reversed(connection.read(session)["records"])
                    if wire_entries.entry_type(row) == "sessions/turn_end"
                )
                assert wire_entries.field(last, "outcome") == "answered", last
                await until(pilot, lambda: "hi from my own server" in " ".join(
                    shown(w) for w in app.view.query(".message Static")))
                await pilot.press("ctrl+d")

            drive(app, steps)
            replies = [b for p, _, b in server.seen if p == "/v1/responses"]
    finally:
        zero.stop()
        thread.join(15)
    # The test call, then the turn
    assert len(replies) == 2 and replies[0]["max_output_tokens"] == 16
    assert replies[1]["tools"]
    assert toml(where.models_file())["mine"] == {
        "title": "mine", "url": server.url,
        "context_windows": {server.url: {"small": 65_536}},
    }
    assert settings.Config()()["model"] == "mine/small"


def test_first_launch_fits_catalog_names_and_identifies_an_empty_model_selection():
    from apps.tui.app import ZeroApp

    app = ZeroApp(ZeroServerWithModels(), "/w", defaults={"model": None, "mode": "workspace"})

    async def steps(pilot):
        await until(pilot, lambda: is_view(app, "ServersView") and len(app.screen.rows) > 1)
        view = app.screen
        servers = [server["title"] for server in view.rows if server]
        assert any(len(title) > 25 for title in servers)
        assert all(title in shown(view.query_one("#rows")) for title in servers)
        await pilot.resize_terminal(46, 17)
        view.selected = view.rows.index(max(filter(None, view.rows), key=lambda row: len(row["title"])))
        view.draw()
        assert view.rows[view.selected]["title"] in shown(view.query_one("#preview"))
        await pilot.press("escape")
        await until(pilot, lambda: app.screen is app.view)
        assert "No model" in shown(app.view.query_one("#status"))

    drive(app, steps, size=(126, 35))


def test_a_catalog_servers_key_is_typed_masked_and_its_window_is_known():
    from apps.tui.app import ZeroApp

    with FakeServer(models=["swift"], key="sk-typed",
                    windows={"swift": 65_536}) as server:
        # DeepSeek pointed at the fake: a line in models.toml wins
        where.models_file().write_text(
            f'[deepseek]\nurl = "{server.url}"\nkey_env = "DEEPSEEK_API_KEY"\n',
        )
        zero = ZeroServerWithModels()
        app = ZeroApp(zero, "/w", defaults={"model": None})

        async def steps(pilot):
            await until(pilot, lambda: is_view(app, "ServersView") and app.screen.rows)
            # DeepSeek is the catalog's first
            await pilot.press("enter")
            await until(pilot, lambda: is_view(app, "PromptView"))
            assert app.screen.query_one("#answer").password
            assert "DeepSeek's API key" in shown(app.screen.query_one("#prompt-instructions .dialog-heading"))
            await answer(pilot, app, "sk-typed")
            await pick(pilot, app, "swift")
            # The fixture endpoint reports a window, so the view skips the prompt.
            await until(pilot, lambda: app.screen is app.view, timeout=15)
            await pilot.press("ctrl+d")

        drive(app, steps)
    assert saved_model_key("deepseek") == "sk-typed"
    assert settings.Config()()["model"] == "deepseek/swift"
    assert app.defaults["model"] == "deepseek/swift"


def test_a_window_typed_with_commas_is_taken():
    from apps.tui.app import ZeroApp

    with FakeServer(models=["m"]) as server:
        zero = ZeroServerWithModels()
        app = ZeroApp(zero, "/w", defaults={"model": None})

        async def steps(pilot):
            await until(pilot, lambda: is_view(app, "ServersView") and app.screen.rows)
            await pilot.press("up", "enter")
            await answer(pilot, app, server.url)
            await answer(pilot, app, "")
            await pick(pilot, app, "m")
            await answer(pilot, app, "box")
            await answer(pilot, app, "32,768")
            await until(pilot, lambda: app.screen is app.view, timeout=15)
            await pilot.press("ctrl+d")

        drive(app, steps)
    assert toml(where.models_file())["box"]["context_windows"] == {
        server.url: {"m": 32_768},
    }


def test_terminal_picker_resolves_exact_id_and_asks_unknown_once(
    paths, tmp_path, monkeypatch,
):
    from apps.tui.app import ZeroApp
    from apps.tui.settings_view import SessionRow

    with context_picker_fixture(monkeypatch) as (cloud, local):
        session = None
        for first in (True, False):
            runtime = build_runtime(
                paths, config=settings.Config(),
            )
            server = Server(runtime, paths)
            ready = threading.Event()
            thread = threading.Thread(target=server.serve, kwargs={"ready": ready})
            thread.start()
            try:
                assert ready.wait(10)
                connection = Connection(paths)
                if first:
                    connection.set_model_server_key("openai", NEW_KEY)
                    session = seed_model_picker_session(connection, tmp_path / "work")
                app = ZeroApp(connection, str(tmp_path), model="mine/starter",
                              session=session, defaults=connection.hello())
                known = "openai/prism" if first else "openai/prism-small"

                async def steps(pilot):
                    await until(pilot, lambda: app.client.session == session)
                    await pilot.press(*"/model", "enter")
                    await until(pilot, lambda: is_view(app, "SettingsView")
                                and app.screen.rows
                                and isinstance(app.screen.rows[0], SessionRow))
                    await pilot.press("enter")
                    await until(pilot, lambda: is_view(app, "ChoiceView"))
                    assert "openai/unknown-preview" in app.screen.choices
                    if not first:
                        assert known not in app.screen.choices
                        await pilot.press("tab")
                    await pick(pilot, app, known)
                    await until(pilot, lambda: connection.runs_with(session)["model"]
                                == known)
                    assert is_view(app, "SettingsView")
                    await pilot.press("enter")
                    await pick(pilot, app, "mine/unknown")
                    if first:
                        await answer(pilot, app, "65536")
                    await until(pilot, lambda: connection.runs_with(session)["model"]
                                == "mine/unknown")
                    await pilot.press("escape", "ctrl+d")

                drive(app, steps)
            finally:
                server.stop()
                thread.join(15)
        assert cloud.seen and all(path == "/v1/models" for path, _, _ in cloud.seen)
        assert toml(where.models_file())["mine"]["context_windows"] == {
            local.url: {"unknown": 65_536},
        }


def test_with_a_model_ready_the_session_view_opens_as_before():
    from apps.tui.app import ZeroApp

    app = ZeroApp(FakeZeroServer([], {}), "/w", defaults={"model": "x"})

    async def steps(pilot):
        await pilot.pause(0.2)
        assert app.screen is app.view
        await pilot.press("ctrl+d")

    drive(app, steps)


def test_terminal_models_key_editor(paths, tmp_path, monkeypatch):
    from apps.tui.app import ZeroApp
    from apps.tui.settings_view import SessionRow

    with model_key_fixture(monkeypatch) as providers:
        models = where.models_file().read_bytes()
        config = where.config_file().read_bytes()
        runtime = build_runtime(paths, config=settings.Config())
        server = Server(runtime, paths)
        ready = threading.Event()
        worker = threading.Thread(target=server.serve, kwargs={"ready": ready})
        worker.start()
        workspace = tmp_path / "work"
        try:
            assert ready.wait(10)
            connection = Connection(paths)
            session = seed_model_picker_session(connection, workspace)
            discovery = [path for path, *_ in providers["deepseek"].seen if path.endswith("/models")]
            assert discovery == ["/v1/models"]
            providers["deepseek"].seen.clear()
            app = ZeroApp(connection, str(workspace), defaults=connection.hello(),
                          session=session)
            first = [f"openai/{name}" for name in FIRST_MODELS]
            rotated = [f"openai/{name}" for name in ROTATED_MODELS]

            async def enter_row(pilot, index):
                moves = index - app.screen.selected
                keys = ["down" if moves > 0 else "up"] * abs(moves)
                await pilot.press(*keys, "enter")

            async def settings_view(pilot, command="/settings"):
                await pilot.press(*command, "enter")
                await until(pilot, lambda: is_view(app, "SettingsView")
                            and bool(app.screen.rows))

            async def models_view(pilot):
                await settings_view(pilot)
                await enter_row(pilot, app.screen.rows.index("connections"))
                await until(pilot, lambda: is_view(app, "ServersView")
                            and any(row for row in app.screen.rows))
                assert app.defaults["model"] == DEFAULT_MODEL
                assert "New sessions use" not in shown(app.screen.query_one("#preview"))

            async def open_provider(pilot, name="openai"):
                index = next(i for i, row in enumerate(app.screen.rows)
                             if row and row["name"] == name)
                await enter_row(pilot, index)
                await until(pilot, lambda: is_view(app, "ChoiceView"))

            async def key_editor(pilot, value, view="ServersView"):
                await until(pilot, lambda: is_view(app, "PromptView"))
                field = app.screen.query_one("#answer")
                assert field.password and field.value == ""
                assert len(app.screen.query("Input")) == 1
                field.value = value
                await pilot.pause()
                path = screenshot_path("terminal-key-editor.svg")
                if path:
                    app.save_screenshot(path.name, str(path.parent))
                    assert value not in path.read_text()
                await pilot.click("#submit")
                await until(pilot, lambda: is_view(app, view)
                            and bool(saved_model_key("openai") == value))

            async def model_choices(pilot, included, excluded=(), *, select=None):
                for current in (False, True):
                    await settings_view(pilot, "/model" if current else "/settings")
                    index = next(i for i, row in enumerate(app.screen.rows)
                                 if getattr(row, "name", None) == "model"
                                 and isinstance(row, SessionRow) == current)
                    await enter_row(pilot, index)
                    await until(pilot, lambda: is_view(app, "ChoiceView"))
                    known = app.screen.choices
                    assert {EXISTING_MODEL, *included} <= set(known)
                    assert not set(excluded) & set(known)
                    if current and select:
                        await pick(pilot, app, select)
                        await until(pilot, lambda: is_view(app, "SettingsView"))
                        await pilot.press("escape")
                    else:
                        await pilot.press("escape", "escape")

            async def steps(pilot):
                await until(pilot, lambda: app.client.session == session)
                await model_choices(pilot, [], first + rotated)
                await models_view(pilot)
                rows = shown(app.screen.query_one("#rows"))
                assert "Key from environment" in rows and "Key missing" in rows
                for name in ("ollama", "local"):
                    await open_provider(pilot, name)
                    actions = app.screen.choices
                    assert "Manage models" in actions
                    assert not {"Add API key", "Replace saved key",
                                "Remove saved key"} & set(actions)
                    await pilot.press("escape")

                await open_provider(pilot)
                await pick(pilot, app, "Add API key")
                await key_editor(pilot, NEW_KEY)
                await until(pilot, lambda: any(row and row["name"] == "openai"
                            and row["has_saved_key"] for row in app.screen.rows))
                await pilot.press("escape", "escape")
                await model_choices(pilot, first, rotated)
                assert connection.runs_with(session)["model"] == DEFAULT_MODEL

                await models_view(pilot)
                await open_provider(pilot)
                await pick(pilot, app, "Replace saved key")
                await key_editor(pilot, REPLACEMENT_KEY)
                await pilot.press("escape", "escape")
                await model_choices(pilot, rotated, first, select=rotated[0])
                await until(pilot, lambda: connection.runs_with(session)["model"]
                            == rotated[0])

                await models_view(pilot)
                await open_provider(pilot)
                await pick(pilot, app, "Replace saved key")
                await key_editor(pilot, RETRY_KEY, view="ChoiceView")
                assert app.screen.label == (
                    "Key saved. Couldn’t load OpenAI’s model list."
                )
                assert "Manage models" in app.screen.choices
                await pick(pilot, app, "Details")
                await until(pilot, lambda: is_view(app, "TextView"))
                details = shown(app.screen.query_one("#help"))
                assert "HTTP 503" in details and "directory_unavailable" in details
                assert f"Try again for {RETRY_KEY}" in details
                assert len(providers["openai"].seen) == 3
                await pilot.press("escape")
                await open_provider(pilot)
                await pick(pilot, app, "Manage models")
                await until(pilot, lambda: is_view(app, "ModelsView"))
                options = app.screen.query_one("#model-list").options
                for name in RETRIED_MODELS:
                    assert any(name in option.prompt.plain for option in options)
                await pilot.press("escape", "escape", "escape")
                retried = [f"openai/{name}" for name in RETRIED_MODELS]
                await model_choices(pilot, retried)

                await models_view(pilot)
                await open_provider(pilot)
                await pick(pilot, app, "Remove saved key")
                await pick(pilot, app, "Remove saved key")
                await until(pilot, lambda: saved_model_key("openai") is None)
                await pilot.press("escape", "escape")
                await model_choices(pilot, [], first + rotated[1:])
                assert connection.runs_with(session)["model"] == rotated[0]
                await pilot.press("ctrl+d")

            drive(app, steps, size=(112, 34))
        finally:
            server.stop()
            worker.join(15)
        assert where.models_file().read_bytes() == models
        assert where.config_file().read_bytes() == config
        assert bool(saved_model_key("deepseek") == SAVED_KEY)
        assert saved_model_key("openai") is None
        assert [(path, header) for path, header, _ in providers["openai"].seen] == [
            ("/v1/models", f"Bearer {key}") for key in (
                NEW_KEY, REPLACEMENT_KEY, RETRY_KEY, RETRY_KEY,
            )
        ]
        for name, provider in providers.items():
            if name != "openai":
                expected = [] if name in ("private", "deepseek") else ["/v1/models"]
                assert [path for path, _, _ in provider.seen] == expected
        print("Terminal: both pickers share the saved key's models. Zero inference.")


@pytest.mark.parametrize("close_before_reply", [False, True])
def test_models_and_keys_in_the_settings_removes_a_server(
    monkeypatch, close_before_reply,
):
    from apps.tui.app import ZeroApp

    zero = ZeroServerWithModels()
    with FakeServer(models=["small"]) as server:
        assert zero.connect("mine", "small", url=server.url,
                            context_window=4096)["default"]
    app = ZeroApp(zero, "/w", defaults={"model": "mine/small"})
    removed = threading.Event()
    allow_reply = threading.Event()
    original_disconnect = zero.disconnect

    def disconnect(name):
        reply = original_disconnect(name)
        removed.set()
        assert allow_reply.wait(10)
        return reply

    monkeypatch.setattr(zero, "disconnect", disconnect)

    async def steps(pilot):
        await pilot.pause(0.2)
        # Ready: no Connect in front
        assert app.screen is app.view
        await pilot.press(*"/settings", "enter")
        await until(pilot, lambda: is_view(app, "SettingsView"))
        # Connections comes before System Prompts, Key bindings and Advanced.
        await pilot.press("up", "up", "up", "up")
        assert app.screen.rows[app.screen.selected] == "connections"
        await pilot.press("enter")
        await until(pilot, lambda: is_view(app, "ServersView") and any(
            row and row["name"] == "mine" for row in app.screen.rows
        ))
        view = app.screen
        rows = shown(view.query_one("#rows"))
        assert "● mine (yours)" in rows and "DeepSeek" in rows
        # The user's own server is the row before "Your own server…"
        await pilot.press("up", "up", "enter")
        await pick(pilot, app, "Remove server")
        try:
            await pick(pilot, app, "Remove")
            await until(pilot, removed.is_set)
            assert "mine" not in toml(where.models_file())
            if close_before_reply:
                await pilot.press("escape")
                await until(pilot, lambda: is_view(app, "SettingsView")
                            and not view.query("#rows"))
        finally:
            allow_reply.set()
        await until(pilot, lambda: app.defaults["model"] is None)
        if not close_before_reply:
            await until(pilot, lambda: "mine (yours)" not in shown(
                view.query_one("#rows"),
            ))
            await pilot.press("escape")
        await pilot.press("escape", "ctrl+d")

    drive(app, steps)
    assert settings.Config()()["model"] is None
    assert app.defaults["model"] is None


class ZeroServerServingModels(ZeroServerWithModels):
    """The service's messages, with the servers' models as a server would list
    them (no server is asked)."""

    def __init__(self, served):
        super().__init__()
        self.served = served

    def models(self, *, server=None, cached=False):
        return {"ok": True, "servers": [
            {"server": name, "title": name, "models": models}
            for name, models in self.served.items()
            if server is None or name == server]}


def connected_without_a_default(server):
    """A home with a server of its own connected and new sessions' model
    unset, as removing the default's server or a hand edit leaves it."""
    zero = ZeroServerServingModels({"mine": ["mine/small", "mine/big"]})
    zero.connect("mine", "small", url=server.url, context_window=4096)
    assert settings.Config().set("model", None) is None
    return zero


@pytest.mark.parametrize("saved", [None, ["mine/big"], []])
def test_welcome_leads_with_a_connected_server_and_tests_the_picked_default(saved):
    from components.model import picker
    from apps.tui.app import ZeroApp

    with FakeServer(models=["small", "big"], windows={"big": 65_536}) as server:
        zero = connected_without_a_default(server)
        if saved is not None:
            assert picker.save("mine", None, saved) is None
        app = ZeroApp(zero, "/w", defaults={})

        async def steps(pilot):
            await until(pilot, lambda: is_view(app, "ServersView") and any(app.screen.rows))
            assert app.screen.rows[0]["name"] == "mine"
            assert "Your connections" in shown(app.screen.query_one("#rows"))
            await pilot.press("enter")
            await until(pilot, lambda: is_view(app, "ChoiceView"))
            if saved:
                assert app.screen.choices == ["big", "another model…"]
                await pilot.press("tab")
                assert app.screen.choices == ["big", "small", "another model…"]
            else:
                assert app.screen.choices == ["small", "big", "another model…"]
            assert settings.Config()()["model"] is None
            await pick(pilot, app, "big")
            await until(pilot, lambda: app.screen is app.view
                        and app.defaults.get("model") == "mine/big")
            notes = " ".join(shown(w) for w in app.view.query(".note"))
            assert "connected mine/big" in notes
            assert server.seen[-1][2]["model"] == "big"
            await pilot.press("ctrl+d")

        drive(app, steps)
    assert settings.Config()()["model"] == "mine/big"


def test_welcome_offers_custom_last_and_esc_leaves_the_default_unset():
    from apps.tui.app import ZeroApp

    with FakeServer(models=["small"]) as server:
        zero = connected_without_a_default(server)
        app = ZeroApp(zero, "/w", defaults={})

        async def steps(pilot):
            await until(pilot, lambda: is_view(app, "ServersView") and any(app.screen.rows))
            assert "Connect a model" in shown(app.screen.query_one(".view-title"))
            assert app.screen.rows[-1] is None
            await pilot.press("up", "enter")
            await until(pilot, lambda: is_view(app, "PromptView"))
            await pilot.press("escape", "escape")
            await until(pilot, lambda: app.screen is app.view)
            await pilot.press("ctrl+d")

        drive(app, steps)
    assert settings.Config()()["model"] is None


def test_welcome_offers_cloud_and_remote_connections_and_detects_local_servers():
    from apps.tui.app import ZeroApp

    app = ZeroApp(ZeroServerServingModels({}), "/w", defaults={})

    async def steps(pilot):
        await until(pilot, lambda: is_view(app, "ServersView") and app.screen.rows)
        assert "Connect a model" in shown(app.screen.query_one(".view-title"))
        rows = shown(app.screen.query_one("#rows"))
        assert "Sign in with ChatGPT" in rows and "Paste an API key" in rows
        assert "Automatic when running" in rows and "Ollama" in rows and "llama-server" in rows
        assert "LM Studio" in rows and "Remote server · SSH or LAN" in rows
        await pilot.press("up")
        assert "ssh://studio" in shown(app.screen.query_one("#preview"))
        await pilot.press("escape", "ctrl+d")

    drive(app, steps)


def default_model_row(view):
    return next(index for index, row in enumerate(view.rows)
                if getattr(row, "name", None) == "model"
                and type(row).__name__ == "Setting")


def test_new_sessions_model_has_no_none_set_and_del_keeps_it():
    """"none set" was the first row of Default → Model, and Del put the
    model back to none at one key; new sessions then couldn't start.
    Neither unsets it now: removing its server does, said."""
    from apps.tui.app import ZeroApp
    from apps.tui.settings_view import SettingsView

    with FakeServer(models=["small"]) as server:
        zero = ZeroServerServingModels({"mine": ["mine/small"]})
        zero.connect("mine", "small", url=server.url, context_window=4096)
    app = ZeroApp(zero, "/w", defaults={"model": "mine/small"})

    async def steps(pilot):
        await pilot.press(*"/settings", "enter")
        await until(pilot, lambda: isinstance(app.screen, SettingsView))
        view = app.screen
        view.selected = default_model_row(view)
        view.draw()
        await pilot.press("delete")
        await pilot.pause(0.1)
        assert settings.Config()()["model"] == "mine/small"
        await pilot.press("enter")
        await until(pilot, lambda: is_view(app, "ChoiceView"))
        assert "none set" not in " ".join(app.screen.choices)
        assert app.screen.choices[0] == "mine/small"
        await pilot.press("escape", "escape", "ctrl+d")

    drive(app, steps)
    assert settings.Config()()["model"] == "mine/small"


@pytest.mark.parametrize("size,theme", [((104, 32), "dark"), ((48, 16), "light")])
def test_terminal_model_management(paths, tmp_path, monkeypatch, size, theme):
    """Edit one shortlist, reopen the picker, and simulate a concurrent editor."""
    from apps.tui.app import ZeroApp
    from apps.tui.connect_view import ServersView
    from apps.tui.settings_view import SessionRow

    default = "openai/prism-flex"
    extra = "openai/prism-standard"
    with picker_directory() as cloud, FakeServer(models=["local/reviewer"]) as local:
        where.models_file().write_text(
            f'[ollama]\ncontext_window=128000\nurl="{local.url}"\n'
            f'[openai]\ncontext_window=128000\nurl="{cloud.url}"\n', encoding="utf-8",
        )
        where.config_file().write_text(f'model = "{default}"\n', encoding="utf-8")
        with server_process(paths, tmp_path, [], use_config=True):
            connection = Connection(paths)
            app = ZeroApp(connection, str(tmp_path), model=default, defaults=connection.hello())
            app.config["theme"] = theme

            async def capture(pilot, view):
                await pilot.pause()
                if folder := os.environ.get("ZERO_MODEL_PICKER_SHOTS"):
                    root = Path(folder) / "terminal"
                    root.mkdir(exist_ok=True)
                    name = f"{view}-{theme}-{size[0]}x{size[1]}.svg"
                    app.save_screenshot(name, str(root))

            async def open_picker(pilot):
                await pilot.press(*"/model", "enter")
                await until(pilot, lambda: is_view(app, "SettingsView") and app.screen.rows
                            and isinstance(app.screen.rows[0], SessionRow))
                await pilot.press("enter")
                await until(pilot, lambda: is_view(app, "ChoiceView"))
                assert default in app.screen.choices
                assert "local/reviewer" in app.screen.choices

            async def manage(pilot):
                await app.push_screen(ServersView(app))
                await until(pilot, lambda: any(row for row in app.screen.rows))
                index = next(i for i, server in enumerate(app.screen.rows)
                             if server and server["name"] == "openai")
                app.screen.selected = index
                await pilot.press("enter")
                await pick(pilot, app, "Manage models")
                await until(pilot, lambda: is_view(app, "ModelsView"))
                return app.screen

            async def steps(pilot):
                await open_picker(pilot)
                assert extra not in app.screen.choices
                assert "openai/prism-small" not in app.screen.choices
                assert "openai/prism-flash" in app.screen.choices
                assert len([m for m in app.screen.choices if m.startswith("openai/")]) == 3
                await capture(pilot, "picker")
                await pilot.press("tab")
                assert len([m for m in app.screen.choices if m.startswith("openai/")]) == 73
                await capture(pilot, "show-all")
                await pilot.press("tab", *"snapshot-2019")
                assert app.screen.choices == ["openai/snapshot-2019-12-15"]
                await capture(pilot, "search")
                app.screen.query_one("#find-model").value = "community/"
                await pilot.pause()
                choices = app.screen.query_one("OptionList")
                assert len(choices.options) == 2
                for row in choices.options:
                    assert row.prompt.plain.startswith("  openai/community/")
                    assert row.prompt.plain[2:].replace("\n  ", "") == row.id
                await pilot.press("down")
                await capture(pilot, "long-picker")
                for columns, lines in ((48, 16), (104, 32), size):
                    await pilot.resize_terminal(columns, lines)
                    await pilot.pause()
                    highlighted = choices.highlighted_option
                    assert highlighted.id.endswith("-32B")
                    assert ("\n" in highlighted.prompt.plain) == (columns == 48)
                await pilot.press("escape", "escape")

                panel = await manage(pilot)
                options = panel.query_one("#model-list")
                assert len(options.options) == 73 and len(panel.enabled()) == 3
                await capture(pilot, "manager")
                field = panel.query_one("#model-query")
                field.value = "community/"
                await pilot.pause()
                assert len(options.options) == 2
                for row in options.options:
                    label = row.prompt.plain
                    assert label.startswith("[ ] community/")
                    assert label[4:].replace("\n    ", "").rstrip() == row.id.removeprefix("openai/")
                await capture(pilot, "variants")
                field.value = ""
                await pilot.press("shift+tab")
                assert len(options.options) == 5
                await pilot.press("down", "down", "down", "enter")
                await until(pilot, lambda: not panel.saving)
                assert panel.saved and extra in panel.saved
                await capture(pilot, "reasoning")
                await pilot.press("shift+tab")
                assert len(options.options) == 4
                # The current/default stays available even if excluded from the shortlist.
                await pilot.press(*"prism-flex")
                assert len(options.options) == 1 and options.options[0].id == default
                await capture(pilot, "filtered")
                await pilot.press("enter")
                await until(pilot, lambda: not panel.saving)
                assert not options.options and default not in panel.saved
                panel.query_one("#model-query").value = ""
                await pilot.pause()
                assert len(options.options) == 3
                await capture(pilot, "enabled")
                await pilot.press("escape", "escape")
                await open_picker(pilot)
                assert extra in app.screen.choices
                assert app.screen.choices.count(default) == 1
                await capture(pilot, "custom")
                await pilot.press("escape", "escape")
                panel = await manage(pilot)
                assert panel.saved and extra in panel.saved
                await pilot.press("ctrl+r")
                await until(pilot, lambda: not panel.saving)
                assert panel.saved is None and extra not in panel.enabled()
                # Scroll into the full list. Press Enter twice and leave while
                # the first save is still waiting for the server.
                released = threading.Event()
                commit = connection.set_model_picker

                def hold(*args):
                    assert released.wait(10)
                    return commit(*args)

                with monkeypatch.context() as blocked:
                    blocked.setattr(connection, "set_model_picker", hold)
                    options = panel.query_one("#model-list")
                    await pilot.press("pagedown", "pagedown", "up", "up")
                    await pilot.pause()
                    offset = options.scroll_y
                    assert offset > 0
                    start = options.highlighted
                    toggles = [option.id for option in options.options[start:start + 2]]
                    assert len(toggles) == 2
                    try:
                        await pilot.press("enter", "down", "enter", "escape")
                        assert panel.saving and app.screen is panel
                        assert options.scroll_y == offset
                    finally:
                        released.set()
                    await until(pilot, lambda: app.screen is not panel)
                await pilot.press("escape")
                panel = await manage(pilot)
                assert panel.saved == [*panel.suggested, *toggles]
                await pilot.press("ctrl+r")
                await until(pilot, lambda: not panel.saving)
                await asyncio.to_thread(connection.set_model_picker, "openai", None, [])
                await pilot.press("enter")
                await until(pilot, lambda: not panel.saving)
                assert "changed elsewhere" in shown(panel.query_one("#model-notice"))
                assert panel.saved is None
                await pilot.press("escape", "escape")
                await open_picker(pilot)
                assert [m for m in app.screen.choices if m.startswith("openai/")] == [default]
                await pilot.press(*"prism-small", "enter")
                await until(pilot, lambda: app.client.model == "openai/prism-small")
                await pilot.press("escape", "ctrl+d")

            drive(app, steps, size)
        saved = toml(where.config_file())
        assert saved["model"] == default
        assert saved["model_picker"] == {"openai": []}
        assert cloud.seen and all(path == "/v1/models" for path, _, _ in cloud.seen)


class PickerServer(ZeroServerWithModels):
    def models(self, *, server, cached=False):
        return self.part_call("models", server=server, cached=cached)

    def set_model_picker(self, server, previous, models):
        return self.part_call("set_picker", server=server, previous=previous, models=models)


@pytest.mark.parametrize("name,url", [
    ("openai", "https://api.openai.com/v1"),
    ("rig", "http://rig.lan:8080/v1"),
])
def test_manage_unlisted_models_in_empty_directory(monkeypatch, name, url):
    from apps.tui.app import ZeroApp
    from apps.tui.connect_view import ServersView
    from components.model import directory

    model = f"{name}/novel"
    where.models_file().write_text(f'[{name}]\nurl="{url}"\nkey_env="FIXTURE_KEY"\n', encoding="utf-8")
    monkeypatch.setenv("FIXTURE_KEY", "fixture")
    monkeypatch.setattr(directory, "rows", lambda *a, **kw: [])
    zero = PickerServer()
    zero.set_model_picker(name, None, [model])
    app = ZeroApp(zero, "/w", model=model, defaults={"model": model})

    async def steps(pilot):
        await app.push_screen(ServersView(app))
        view = app.screen
        await until(pilot, lambda: any(view.rows))
        view.selected = next(i for i, row in enumerate(view.rows) if row and row["name"] == name)
        problems = []
        monkeypatch.setattr(view, "show_error", problems.append)
        await pilot.press("enter")
        await pick(pilot, app, "Manage models")
        await until(pilot, lambda: problems or is_view(app, "ModelsView"))
        assert not problems
        panel = app.screen
        await pilot.pause()
        assert not panel.listed and not panel.refresh_error
        assert panel.saved == [model]
        assert [item.id for item in panel.query_one("#model-list").options] == [model]
        await pilot.press("enter")
        await until(pilot, lambda: panel.saved == [])
        assert toml(where.config_file())["model_picker"][name] == []
        await pilot.press("ctrl+r")
        await until(pilot, lambda: panel.saved is None)

    drive(app, steps, size=(48, 16))
    assert name not in toml(where.config_file()).get("model_picker", {})


@pytest.mark.parametrize("name,url", [
    ("openai", "https://api.openai.com/v1"),
    ("rig", "http://rig.lan:8080/v1"),
])
def test_manage_models_after_offline_refresh_shows_editable_saved_roster(monkeypatch, name, url):
    from apps.tui.app import ZeroApp
    from apps.tui.connect_view import ServersView
    from components.model import directory

    def offline(*args, **kwargs):
        raise OSError("temporary outage")

    model = f"{name}/novel"
    where.models_file().write_text(f'[{name}]\nurl="{url}"\nkey_env="FIXTURE_KEY"\n', encoding="utf-8")
    monkeypatch.setenv("FIXTURE_KEY", "fixture")
    directory.listing(url, "fixture", server=name, fetch=lambda _: [{"id": "novel", "context_window": 64000}])
    directory._saved_reports.clear()
    directory._listings.clear()
    monkeypatch.setattr(directory, "rows", offline)
    monkeypatch.setattr(directory, "time", lambda: 10**11)
    zero = PickerServer()
    assert zero.models(server=name, cached=True)["servers"][0]["models"] == [model]
    app = ZeroApp(zero, "/w", model=model, defaults={"model": model})

    async def steps(pilot):
        await app.push_screen(ServersView(app))
        await until(pilot, lambda: any(app.screen.rows))
        view = app.screen
        row = next(r for r in view.rows if r and r["name"] == name)
        problems = []
        monkeypatch.setattr(view, "show_error", problems.append)
        view.show_models(row, [{"server": name, "models": [], "error": "Unavailable"}])
        assert problems == ["Unavailable"] and app.screen is view
        view.selected = view.rows.index(row)
        await pilot.press("enter")
        await pick(pilot, app, "Manage models")
        await until(pilot, lambda: len(problems) > 1 or is_view(app, "ModelsView"))
        assert problems == ["Unavailable"]
        panel = app.screen
        await pilot.pause()
        options = panel.query_one("#model-list")
        assert [item.id for item in options.options if not item.disabled] == [model]
        assert options.size.height > 0
        assert "Model list request failed" in shown(panel.query_one("#model-notice"))
        await pilot.press(*"nov", "enter")
        await until(pilot, lambda: not panel.saving)
        assert panel.saved == []
        assert "Model list request failed" in shown(panel.query_one("#model-notice"))

    drive(app, steps, size=(48, 16))
