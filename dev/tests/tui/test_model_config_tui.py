"""TUI model configuration UX tests: ContextWindowRow, ServersView api_title,
Context window edit/reset, and Check features against loopback servers."""

import json
import threading
import tomllib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from credential_fixtures import seed_model_key
from fake_server import FakeServer
from test_connect_view import answer, is_view, pick
from dev.tests.model.test_siwc import Listener
from test_tui import FakeZeroServer, drive, row, shown, until

import components.model.servers as servers
import paths as where
import settings
from client.connection import Connection
from custody import oauth
from components.model.auth_providers import OPENAI_SIWC
from server.main import build_runtime
from server.server import Server


@pytest.fixture(autouse=True)
def dark_desktop(monkeypatch):
    from apps.tui import app
    monkeypatch.setattr(app.terminal, "GDBUS", None)


@pytest.fixture(autouse=True)
def clean_keys(monkeypatch):
    for name in servers.key_envs():
        monkeypatch.delenv(name, raising=False)


class _GoogleLoopback:
    """Loopback server speaking Google /v1beta/models and /v1beta/interactions."""

    def __init__(self, key="synthetic-google-key"):
        self.key = key
        self.requests = []
        self._server = None
        self._thread = None

    def __enter__(self):
        parent = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                return

            def _send_json(self, status, payload):
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _send_sse(self, events):
                body = "".join(
                    f"event: {name}\ndata: {json.dumps(data)}\n\n"
                    for name, data in events
                ) + "event: done\ndata: [DONE]\n\n"
                raw = body.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                if self.headers.get("x-goog-api-key") != parent.key:
                    self._send_json(401, {"error": {"message": "bad key"}})
                    return
                parent.requests.append(("GET", self.path, None))
                if self.path.startswith("/v1beta/models"):
                    self._send_json(200, {
                        "models": [{
                            "name": "models/aurora",
                            "supportedGenerationMethods": ["generateContent"],
                            "thinking": True,
                            "supportedThinkingLevels": ["low", "medium", "high", "xhigh"],
                            "inputTokenLimit": 1_048_576,
                            "outputTokenLimit": 65_536,
                        }],
                    })
                    return
                self._send_json(404, {"error": {"message": "not found"}})

            def do_POST(self):
                if self.headers.get("x-goog-api-key") != parent.key:
                    self._send_json(401, {"error": {"message": "bad key"}})
                    return
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length)) if length else {}
                parent.requests.append(("POST", self.path, body))
                if self.path == "/v1beta/interactions":
                    text = '{"colour": "blue"}' if body.get("response_format") else "ok"
                    self._send_sse([
                        ("step.start", {
                            "event_type": "step.start",
                            "index": 0,
                            "step": {"type": "model_output"},
                        }),
                        ("step.delta", {
                            "event_type": "step.delta",
                            "index": 0,
                            "delta": {"type": "text", "text": text},
                        }),
                        ("step.stop", {"event_type": "step.stop", "index": 0}),
                        ("interaction.completed", {
                            "event_type": "interaction.completed",
                            "interaction": {
                                "id": "int_1",
                                "status": "completed",
                                "usage": {
                                    "total_input_tokens": 12,
                                    "total_cached_tokens": 0,
                                    "total_output_tokens": 4,
                                    "total_thought_tokens": 0,
                                },
                            },
                        }),
                    ])
                    return
                self._send_json(404, {"error": {"message": "not found"}})

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(
            target=self._server.serve_forever, daemon=True,
        )
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._server.shutdown()
        self._server.server_close()

    @property
    def url(self):
        host, port = self._server.server_address
        return f"http://{host}:{port}/v1beta"


def _toml(path):
    return tomllib.loads(path.read_text()) if path.exists() else {}


def test_tui_chatgpt_sign_in_survives_leaving_and_can_be_replaced_or_cancelled(
    paths, tmp_path, monkeypatch,
):
    from apps.tui.app import ZeroApp
    from apps.tui.connect_view import LoginView, ServersView
    from apps.tui.settings_view import SettingsView
    from dev.tests.model.test_siwc import CLIENT_ID
    from test_auth_custody_oauth import callback_url

    monkeypatch.setattr(oauth, "CallbackServer", Listener)
    runtime = build_runtime(paths)
    server = Server(runtime, paths)

    def request(path, payload, timeout):
        return server.reply_to(payload["message"], payload, payload["protocol"])

    monkeypatch.setattr("client.connection.request", request)
    wire = Connection(paths)
    session = row("s")
    client = FakeZeroServer([session], {})
    for name in ("servers", "login_start", "login_status", "login_cancel", "login_complete"):
        monkeypatch.setattr(client, name, getattr(wire, name), raising=False)
    app = ZeroApp(client, str(tmp_path), model=session["model"], session="s")
    logins = runtime.services["models"].login_manager(OPENAI_SIWC)

    def exchange(attempt, client_id, code):
        assert client_id == CLIENT_ID and code == "synthetic-paste-code"
        with attempt.lock:
            attempt.finish("completed")

    monkeypatch.setattr(logins.kernel, "exchange", exchange)

    async def manage_chatgpt(pilot):
        await pilot.press("enter")
        await until(pilot, lambda: isinstance(app.screen, ServersView) and any(app.screen.rows))
        view = app.screen
        view.selected = next(i for i, item in enumerate(view.rows)
                             if item and item["name"] == OPENAI_SIWC.server_name)
        await pilot.press("enter")

    async def steps(pilot):
        await pilot.press(*"/settings", "enter")
        await until(pilot, lambda: isinstance(app.screen, SettingsView) and "connections" in app.screen.rows)
        settings_view = app.screen
        settings_view.selected = settings_view.rows.index("connections")
        await manage_chatgpt(pilot)
        await pick(pilot, app, "Sign in with ChatGPT")
        await until(pilot, lambda: isinstance(app.screen, LoginView))
        first = app.screen.attempt
        assert shown(app.screen.query_one("#sign-in-link")) == first["auth_url"]

        await pilot.press("escape", "escape")
        await until(pilot, lambda: app.screen is settings_view)
        assert logins.pending_login()["login_id"] == first["login_id"]
        await manage_chatgpt(pilot)
        await until(pilot, lambda: isinstance(app.screen, LoginView))
        resumed = app.screen
        assert resumed.attempt["login_id"] == first["login_id"]
        assert resumed.attempt["auth_url"] == first["auth_url"]

        await pilot.click("#start-over")
        await until(pilot, lambda: resumed.attempt["login_id"] != first["login_id"])
        replacement = resumed.attempt
        assert shown(resumed.query_one("#sign-in-link")) == replacement["auth_url"]
        assert logins.find(first["login_id"]).listener.closed.is_set()
        assert logins.pending_login()["login_id"] == replacement["login_id"]
        await pilot.click("#cancel-sign-in")
        await until(pilot, lambda: isinstance(app.screen, ServersView))
        assert logins.pending_login() is None
        assert logins.find(replacement["login_id"]).status_reply()["status"] == "cancelled"
        external = wire.login_start(OPENAI_SIWC.server_name)
        await pilot.press("enter")
        await until(pilot, lambda: isinstance(app.screen, LoginView))
        assert app.screen.attempt["login_id"] == external["login_id"]
        await pilot.click("#paste-callback")
        field = app.screen.query_one("#answer")
        assert field.password
        attempt = logins.find(external["login_id"])
        field.value = callback_url(attempt, client_id=CLIENT_ID, code="synthetic-paste-code")
        await pilot.press("enter")
        await until(pilot, lambda: isinstance(app.screen, ServersView))
        assert field.value == ""
        assert wire.login_status(external["login_id"])["status"] == "completed"

    try:
        drive(app, steps)
    finally:
        runtime.stop()
        runtime.store.close()


@pytest.mark.parametrize("command", ["/model", "/settings"])
def test_tui_effort_picker_reads_live_models_without_inference(
    paths, tmp_path, monkeypatch, command,
):
    import httpx2

    from apps.tui.app import ZeroApp
    from apps.tui.dialogs import ChoiceView
    from apps.tui.settings_view import SettingsView

    identifier = "test/live"
    model = f"openrouter/{identifier}"
    levels = ["xhigh", "high", "medium"]
    endpoint_requests = []
    feature_requests = []

    def respond(request):
        endpoint_requests.append((request.method, str(request.url)))
        return httpx2.Response(200, json={"object": "list", "data": [{
            "id": identifier, "object": "model", "max_model_len": 65536,
            "reasoning": {"supported_efforts": levels},
        }]})

    def unexpected_inference(*args, **options):
        pytest.fail("Opening the picker made an inference client.")

    monkeypatch.setenv("OPENROUTER_API_KEY", "fixture-key")
    monkeypatch.setattr(httpx2.HTTPTransport, "handle_request", lambda self, r: respond(r))
    monkeypatch.setattr(servers, "make_client", unexpected_inference)
    where.config_file().write_text(f'model = "{model}"\n')
    runtime = build_runtime(paths, config=settings.Config())
    server = Server(runtime, paths)
    wire = Connection(paths)

    def call(request):
        feature_requests.append(request)
        return server.answer(request)

    monkeypatch.setattr(wire, "call", call)
    client = FakeZeroServer([row("s", model=model)], {})
    monkeypatch.setattr(client, "features", wire.features)
    app = ZeroApp(client, str(tmp_path), session="s",
                  defaults=server.answer({"message": "server/hello"}))

    async def steps(pilot):
        await pilot.press(*command, "enter")
        await until(pilot, lambda: isinstance(app.screen, SettingsView)
                    and app.screen.features.get(model))
        view = app.screen
        capability = view.features[model]["thinking_effort"]
        assert capability["values"] == levels and capability["source"] == "server"
        view.selected = next(i for i, setting in enumerate(view.rows)
                             if setting.name == "thinking_effort")
        await pilot.press("enter")
        await until(pilot, lambda: isinstance(app.screen, ChoiceView))
        assert app.screen.values == ["default", *levels]

    try:
        drive(app, steps)
        assert endpoint_requests == [("GET", "https://openrouter.ai/api/v1/models")]
        assert feature_requests and all(
            request["message"] == "model/features" and request["model"] == model
            and request.get("tools") and not request.get("test")
            and not request.get("cached_only") for request in feature_requests
        )
    finally:
        runtime.store.close()


def test_tui_context_window_row_edit_reset_and_resume(paths, tmp_path, monkeypatch):
    from apps.tui.app import ZeroApp
    from apps.tui.settings_view import ContextWindowRow, SettingsView

    with _GoogleLoopback() as google, FakeServer(models=["custom"]) as local:
        catalog = servers.catalog()
        monkeypatch.setitem(
            catalog, "google", {**catalog["google"], "url": google.url},
        )
        where.models_file().write_text(
            f'[mine]\nurl = "{local.url}"\n'
            f'[mine.context_windows."{local.url}"]\n'
            'custom = 65536\n'
        )
        seed_model_key("google", google.key, google.url)
        where.config_file().write_text('model = "google/aurora"\n')

        runtime = build_runtime(paths, config=settings.Config())
        server = Server(runtime, paths)
        ready = threading.Event()
        worker = threading.Thread(target=server.serve, kwargs={"ready": ready})
        worker.start()
        workspace = tmp_path / "work"
        workspace.mkdir()
        try:
            assert ready.wait(10)
            connection = Connection(paths)
            app = ZeroApp(
                connection, str(workspace), defaults=connection.hello(),
            )

            async def steps(pilot):
                await pilot.press(*"/model", "enter")
                await until(pilot, lambda: isinstance(app.screen, SettingsView)
                            and any(isinstance(r, ContextWindowRow)
                                    for r in app.screen.rows)
                            and app.screen.window is not None)
                view = app.screen
                cw_index = next(
                    i for i, r in enumerate(view.rows)
                    if isinstance(r, ContextWindowRow)
                )
                assert cw_index == 2
                assert "1,048,576 · automatic" in shown(view.query_one("#rows"))

                # Move to ContextWindowRow and press Del while already automatic.
                for _ in range(cw_index - view.selected):
                    await pilot.press("down")
                await pilot.press("delete")
                await pilot.pause(0.1)
                assert "1,048,576 · automatic" in shown(view.query_one("#rows"))
                assert "context_windows" not in _toml(where.models_file()).get(
                    "google", {},
                )

                # Press Enter to set custom override; clears features and shows bold.
                view.features["google/aurora"] = {"cached": True}
                await pilot.press("enter")
                await answer(pilot, app, "256,000")
                await until(
                    pilot,
                    lambda: "256,000 · custom" in shown(view.query_one("#rows")),
                )
                assert _toml(where.models_file())["google"]["context_windows"][
                    google.url
                ]["aurora"] == 256_000
                # Custom value is rendered bold.
                rendered = view.query_one("#rows").render()
                assert any(
                    "bold" in str(span.style)
                    and "256,000 · custom" in rendered.plain[span.start:span.end]
                    for span in rendered.spans
                )

                # Press Del to reset back to automatic.
                await pilot.press("delete")
                await until(
                    pilot,
                    lambda: "1,048,576 · automatic" in shown(
                        view.query_one("#rows"),
                    ),
                )
                assert "context_windows" not in _toml(where.models_file()).get(
                    "google", {},
                )

                # Switch to mine/custom (saved, automatic_window=None): Del keeps it.
                await pilot.press("escape")
                await until(pilot, lambda: app.screen is app.view)
                app.switch(model="mine/custom")
                await pilot.press(*"/model", "enter")
                await until(
                    pilot,
                    lambda: isinstance(app.screen, SettingsView)
                    and "65,536 · custom" in shown(app.screen.query_one("#rows")),
                )
                view = app.screen
                cw_index = next(
                    i for i, r in enumerate(view.rows)
                    if isinstance(r, ContextWindowRow)
                )
                for _ in range(cw_index - view.selected):
                    await pilot.press("down")
                await pilot.press("delete")
                await pilot.pause(0.1)
                assert "65,536 · custom" in shown(view.query_one("#rows"))
                assert _toml(where.models_file())["mine"]["context_windows"][
                    local.url
                ]["custom"] == 65_536

                # Open /settings -> Connections -> Esc clears features on resume.
                await pilot.press("escape")
                await until(pilot, lambda: app.screen is app.view)
                await pilot.press(*"/settings", "enter")
                await until(pilot, lambda: isinstance(app.screen, SettingsView)
                            and "connections" in app.screen.rows)
                settings_screen = app.screen
                settings_screen.features["sentinel"] = {"stale": True}
                models_index = settings_screen.rows.index("connections")
                for _ in range(models_index - settings_screen.selected):
                    await pilot.press("down")
                await pilot.press("enter")
                await until(pilot, lambda: is_view(app, "ServersView"))
                await pilot.press("escape")
                await until(pilot, lambda: app.screen is settings_screen)
                assert "sentinel" not in settings_screen.features
                await pilot.press("escape", "ctrl+d")

            drive(app, steps)
        finally:
            server.stop()
            worker.join(15)


def test_tui_servers_view_api_title_context_window_and_check_features(
    paths, tmp_path, monkeypatch,
):
    from apps.tui.app import ZeroApp
    from apps.tui.settings_view import SettingsView

    with _GoogleLoopback() as google:
        catalog = servers.catalog()
        monkeypatch.setitem(
            catalog, "google", {**catalog["google"], "url": google.url},
        )
        where.models_file().write_text("")
        seed_model_key("google", google.key, google.url)
        where.config_file().write_text('model = "google/aurora"\n')

        runtime = build_runtime(paths, config=settings.Config())
        server = Server(runtime, paths)
        ready = threading.Event()
        worker = threading.Thread(target=server.serve, kwargs={"ready": ready})
        worker.start()
        workspace = tmp_path / "work"
        workspace.mkdir()
        try:
            assert ready.wait(10)
            connection = Connection(paths)
            app = ZeroApp(
                connection, str(workspace), defaults=connection.hello(),
            )

            async def steps(pilot):
                await pilot.press(*"/settings", "enter")
                await until(pilot, lambda: isinstance(app.screen, SettingsView)
                            and "connections" in app.screen.rows)
                models_index = app.screen.rows.index("connections")
                for _ in range(models_index - app.screen.selected):
                    await pilot.press("down")
                await pilot.press("enter")
                await until(
                    pilot,
                    lambda: is_view(app, "ServersView")
                    and any(r and r["name"] == "google" for r in app.screen.rows),
                )
                servers_view = app.screen
                google_index = next(
                    i for i, r in enumerate(servers_view.rows)
                    if r and r["name"] == "google"
                )
                for _ in range(google_index - servers_view.selected):
                    await pilot.press("down")
                preview = shown(servers_view.query_one("#preview"))
                assert "Google Interactions" in preview
                assert google.url in preview

                # Context window edit then reset to automatic.
                await pilot.press("enter")
                await pick(pilot, app, "Context window")
                await pick(pilot, app, "aurora")
                await answer(pilot, app, "512000")
                await until(
                    pilot,
                    lambda: _toml(where.models_file()).get("google", {}).get(
                        "context_windows", {},
                    ).get(google.url, {}).get("aurora") == 512_000,
                )

                await pilot.press("enter")
                await pick(pilot, app, "Context window")
                await pick(pilot, app, "aurora")
                await pick(pilot, app, "Reset to automatic (1,048,576 tokens)")
                await until(
                    pilot,
                    lambda: "context_windows" not in _toml(
                        where.models_file(),
                    ).get("google", {}),
                )

                # Check features shows cost notice and opens TextView with results.
                await pilot.press("enter")
                await pick(pilot, app, "Check features")
                await until(pilot, lambda: is_view(app, "ChoiceView"))
                assert "The provider may charge for the check." in app.screen.label
                await pick(pilot, app, "aurora")
                await until(pilot, lambda: is_view(app, "TextView"), timeout=15)
                body = shown(app.screen.query_one("#help"))
                assert "google/aurora" in body
                assert "google_interactions" in body
                assert "Thinking effort ·" in body
                await pilot.press("escape", "escape", "escape", "ctrl+d")

            drive(app, steps)
        finally:
            server.stop()
            worker.join(15)
        assert any(path == "/v1beta/interactions" for _, path, _ in google.requests)
