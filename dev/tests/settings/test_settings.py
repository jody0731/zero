"""The settings: config.toml read and written, what a session takes from it
when made and what it reads at each use (its limits), and the settings and
key bindings views driven through Textual's pilot; every default in one
table."""

import ast
import tomllib
from pathlib import Path

import pytest

import assembly
import settings
from paths import config_file
from apps.tui import config, controller, keybindings
from core import tools
from dev.release_parity import source_paths
from server import runtime as rt
from server.main import build_runtime
from server.server import Server
from test_tui import MODES, FakeZeroServer, drive, row, shown, until
# A fixture the screen tests take by name
from test_tui import dark_desktop
from test_runtime import send


# ------------------------------------------------------------ one source


HARNESS = Path(__file__).resolve().parents[3]


def test_every_limit_has_its_row_and_the_assembly_takes_them_from_it():
    rows = {s.name for s in settings.SETTINGS if s.group == "Limits"}
    assert set(assembly.DEFAULT_LIMITS) == rows
    assert assembly.DEFAULT_LIMITS == settings.default_limits()
    # The view leaves out only the rows marked so
    assert [s for s in settings.SETTINGS if s.shown] == list(settings.SHOWN)
    assert {s.name for s in settings.SETTINGS if not s.shown} == set()


def test_each_setting_sits_in_its_section_of_the_views():
    """Default and TUI in the settings view, limits and server in Advanced."""
    groups = {}
    for setting in [*config.SETTINGS, *settings.SHOWN]:
        groups.setdefault(setting.group, []).append(setting.name)
    assert groups["Default"] == [
        "mode", "network", "model", "fallback_model", "thinking_effort",
        "stt_service", "tts_service", "image_service", "video_service",
        "time_or_tokens", "search_service", "auto_speak",
        "subagents", "subagent_model", "subagent_effort", "queue_messages",
    ]
    assert settings.DEFAULTS["queue_messages"] is False
    assert groups["TUI"] == ["theme", "mouse"]
    assert groups["Server"] == ["server_idle_minutes"]
    # Subagents depth sits with the limits, read at each use (subagents/)
    assert "max_subagent_depth" in groups["Limits"]
    assert groups["Updates"] == ["auto_check_updates"]
    assert settings.DEFAULTS["auto_check_updates"] is True
    assert set(groups) == {"Default", "TUI", "Limits", "Server", "Updates"}
    labels = {s.name: s.label for s in settings.SETTINGS}
    assert labels["thinking_effort"] == "Thinking effort"
    assert labels["model"] == "Model"


def test_no_harness_module_writes_a_default_the_table_holds():
    """A module-level number named after a setting (MODEL_TIMEOUT), or a
    parameter named after one with a number for its default, is a second
    home for that default."""
    names = set(settings.BY_NAME)
    found = []
    # Every shipping file, the components' folders and the faces too
    shipping = [HARNESS / path for path in sorted(source_paths(HARNESS)) if path.suffix == ".py"]
    assert len(shipping) > 60
    for path in shipping:
        tree = ast.parse(path.read_text())
        for node in tree.body:
            if isinstance(node, ast.Assign) and isinstance(
                node.value, ast.Constant
            ):
                for target in node.targets:
                    if getattr(target, "id", "").lower() in names:
                        found.append(f"{path.relative_to(HARNESS)}: {target.id}")
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            args = node.args
            pairs = zip(args.args[::-1], args.defaults[::-1])
            pairs = [*pairs, *zip(args.kwonlyargs, args.kw_defaults)]
            for arg, default in pairs:
                number = isinstance(default, ast.Constant) and isinstance(
                    default.value, (int, float)
                ) and not isinstance(default.value, bool)
                if arg.arg in names and number:
                    where = path.relative_to(HARNESS)
                    found.append(f"{where}: {node.name}({arg.arg}=)")
    assert found == []


# ------------------------------------------------------------ config.toml


def test_saving_writes_what_differs_from_the_defaults_and_reads_back(tmp_path):
    path = tmp_path / "config.toml"
    values = {
        **settings.DEFAULTS, "max_jobs": 80, "command_foreground_seconds": 2.5,
        "model": "orchid:9b",
    }
    mine = {**config.DEFAULTS, "theme": "light",
            "keys": {"leave": "ctrl+q", "sessions": "f2"}}
    settings.save(values, path)
    config.save(mine, path)
    text = path.read_text()
    assert text.startswith("# ZERO's settings.")
    # The server settings omit defaults. The TUI settings have their own table.
    saved = tomllib.loads(text)
    assert "mode" not in saved and "server_idle_minutes" not in saved
    assert saved["model"] == values["model"]
    assert "command_foreground_seconds = 2.5\n" in text
    assert '[tui]\ntheme = "light"\n' in text
    assert '[tui.keys]\nleave = "ctrl+q"\nsessions = "f2"\n' in text
    # Each writer keeps the other's part
    settings.save({**values, "max_jobs": 60}, path)
    assert config.load(path) == mine
    config.save({**mine, "mouse": "off"}, path)
    assert settings.load(path) == {**values, "max_jobs": 60}
    assert not list(tmp_path.glob("*.new"))


def test_retired_judge_settings_are_read_and_dropped_on_save(tmp_path):
    path = tmp_path / "config.toml"
    retired = {
        "judge_model": '"old/model"',
        "judge_thinking_effort": '"high"',
        "judge_effort": '"low"',
        "judge_silence_seconds": "10",
        "judge_timeout": "20",
        "judge_retries": "2",
        "judge_reply_tokens": "2048",
        "judge_output_chars": "200",
    }
    old = "".join(f"{name} = {value}\n" for name, value in retired.items())
    old += 'model = "current/model"\nmax_jobs = 20\n\n[tui]\ntheme = "light"\n'
    path.write_text(old)
    current = settings.Config(path)
    assert current.error is None and current.notes == []
    assert current()["model"] == "current/model"
    assert retired.keys().isdisjoint(current())
    assert path.read_text() == old
    assert current.set("max_jobs", 21) is None
    assert current()["max_jobs"] == 21
    assert current()["model"] == "current/model"
    assert config.load(path)["theme"] == "light"
    saved = path.read_text()
    assert all(name not in saved for name in retired)


def test_only_the_tui_table_and_current_action_names_control_the_terminal(tmp_path):
    path = tmp_path / "config.toml"
    unrelated = ('theme = "light"\nmax_jobs = 20\n[keys]\nsessions = "f2"\n'
                 '[cli]\ntheme = "nord"\n[cli.keys]\nfolds = "f3"\n')
    path.write_text(unrelated, encoding="utf-8")
    assert config.load(path) == config.DEFAULTS
    assert path.read_text(encoding="utf-8") == unrelated
    config.save({"theme": "dark", "keys": {"folds": "f4", "leave": "f8"}}, path)
    saved = path.read_text(encoding="utf-8")
    assert saved.startswith(unrelated)
    assert saved.count("[tui]") == saved.count("[tui.keys]") == 1
    loaded = config.load(path)
    assert loaded["theme"] == "dark"
    assert loaded["keys"] == {"folds": "f4", "leave": "f8"}
    assert keybindings.current_keys(loaded["keys"])["toggle_folds"] == ("ctrl+t",)
    assert settings.load(path)["max_jobs"] == 20


def test_tui_edits_preserve_commented_tables_unicode_and_embedded_headers(tmp_path):
    path = tmp_path / "config.toml"
    preface = ('title = """Café ☕\n[tui]\ntheme = "light"\n"""\n'
               'choices = [\n["東京", "mañana"],\n]\n')
    other = 'label = """Notes\n[tui.keys]\nleave = "f5"\n"""\n'
    nested = '[tui.future]\nvalue = 42 # preserve this\n'
    path.write_text(preface + '[tui] # window\ntheme = "dark"\n' + other + nested
                    + '["tui".keys] # short cuts\nleave = "f3"\n', encoding="utf-8")
    config.save({"theme": "light"}, path)
    assert config.load(path)["keys"] == {"leave": "f3"}
    config.save({"mouse": "off"}, path)
    next_keys = {"next.view": "f6", "leave": "f8"}
    assert config.save({"keys": next_keys}, path) == {
        "theme": "light", "mouse": "off", "keys": next_keys,
    }
    saved = path.read_text(encoding="utf-8")
    assert saved.startswith(preface) and other + nested in saved
    assert '[tui] # window' in saved and '["tui".keys] # short cuts' in saved
    assert tomllib.loads(saved)["tui"]["keys"] == next_keys
    config.save({"keys": {}, "theme": "auto"}, path)
    assert config.load(path) == {**config.DEFAULTS, "mouse": "off"}
    assert tomllib.loads(path.read_text(encoding="utf-8"))["tui"]["future"]["value"] == 42


@pytest.mark.parametrize("text", [
    '[tui\n', 'tui = 1\n', '[tui]\nkeys = 5\n', '[tui]\ntheme = "pink"',
    '[tui.keys]\nnext_needing_you = " , "\n',
])
def test_an_invalid_file_cannot_be_overwritten_by_a_late_tui_save(tmp_path, text):
    path = tmp_path / "config.toml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(settings.SettingsError):
        config.save({"theme": "light"}, path)
    assert path.read_text(encoding="utf-8") == text


def test_the_full_screens_table_is_checked():
    for text, error in [
        ('[tui]\ntheme = "pink"\n', "auto, dark, light"),
        ("[tui.keys]\nleave = 1\n", "keys"),
    ]:
        path = config_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        with pytest.raises(settings.SettingsError, match=error):
            config.load()


def test_each_setting_is_checked_for_its_kind():
    assert settings.check("compact_at_tokens", None) is None
    assert settings.check("max_jobs", None) is None
    assert "needs a value" in settings.check("model_retries", None)
    assert "0 or more" not in (settings.check("model_retries", 0) or "")
    assert "0 or more" not in (settings.check("max_jobs", 0) or "")
    assert "0 or more" in settings.check("max_jobs", -1)
    assert "16000 or more" in settings.check("compact_at_tokens", 15_999)
    assert "wrong type" in settings.check("model_silence_seconds", True)
    assert "above 0" in settings.check("server_idle_minutes", 0)
    assert settings.check("subagents", True) is None
    assert settings.check("subagents", False) is None
    assert "true or false" in settings.check("subagents", 1)
    assert "true or false" in settings.check("subagents", 0)
    assert "true or false" in settings.check("subagents", "true")
    assert "needs a value" in settings.check("subagents", None)


def test_utility_service_settings_aliases_and_defaults(tmp_path):
    search = settings.BY_NAME["search_service"]
    assert search.switchable and search.shown
    assert search.default == "auto"
    assert search.choices == ("auto", "off")
    assert search.aliases == ("web_search_service",)

    for name in ("stt_service", "tts_service", "image_service", "video_service"):
        row = settings.BY_NAME[name]
        assert row.switchable and row.shown
        assert row.default == "auto"
        assert row.choices == ("auto", "off")

    path = tmp_path / "config.toml"
    path.write_text('web_search_service = "deepseek"\n')
    assert settings.load(path)["search_service"] == "deepseek"

    cfg = settings.Config(path)
    assert cfg.set("web_search_service", "openai") is None
    assert cfg()["search_service"] == "openai"
    assert 'search_service = "openai"' in path.read_text()

    assert cfg.set("web_search_service", None) is None
    assert cfg()["search_service"] == "auto"
    assert "search_service" not in path.read_text()

    assert cfg.set("search_service", "off") is None
    assert cfg()["search_service"] == "off"
    assert cfg.set("search_service", None) is None
    assert cfg()["search_service"] == "auto"

    live_none = settings.LiveSettings(fixed={"web_search_service": None})
    assert live_none["search_service"] == "auto"
    live_pin = settings.LiveSettings(fixed={"web_search_service": "deepseek"})
    assert live_pin["search_service"] == "deepseek"
    assert live_pin["web_search_service"] == "deepseek"


def test_the_servers_reader_follows_the_file_and_keeps_the_last_good(
    tmp_path, capsys
):
    path = tmp_path / "config.toml"
    path.write_text("max_jobs = 20\n")
    config = settings.Config(path)
    assert config()["max_jobs"] == 20
    path.write_text("max_jobs = 30\n")
    assert config()["max_jobs"] == 30
    path.write_text("max_jobs = -1\n")
    assert config()["max_jobs"] == 30
    assert "keeping the settings it had" in capsys.readouterr().out
    # Broken at the first read: the server starts on the defaults, and says so
    path.write_text("[keys\n")
    broken = settings.Config(path)
    assert broken() == settings.DEFAULTS and "can't read" in broken.error
    assert "starting on the defaults" in capsys.readouterr().out


def test_the_theme_offers_zeros_own_then_each_of_textuals():
    from textual.theme import BUILTIN_THEMES

    theme = config.BY_NAME["theme"]
    assert theme.choices[:3] == ("auto", "dark", "light")
    assert set(theme.choices[3:]) == set(BUILTIN_THEMES)
    assert settings.check(theme, "nord") is None
    assert "one of" in settings.check(theme, "zero-dark")


def test_what_the_view_shows_and_takes_for_a_setting():
    steps = settings.BY_NAME["max_jobs"]
    cap = settings.BY_NAME["compact_at_tokens"]
    model = settings.BY_NAME["model"]
    assert controller.setting_text(cap, None) == "the model's context window"
    assert controller.setting_text(model, None, "flash") == "none set (flash)"
    bash_wait = settings.BY_NAME["command_foreground_seconds"]
    assert controller.setting_text(bash_wait, 2.5) == "2.5"
    assert controller.parse_setting(steps, " 80 ") == (80, None)
    assert controller.parse_setting(steps, "") == (0, None)
    assert controller.parse_setting(cap, "") == (None, None)
    assert controller.parse_setting(cap, "90000") == (90_000, None)
    assert controller.parse_setting(steps, "lots")[1].endswith("a whole number, please")
    assert "0 or more" in controller.parse_setting(steps, "-1")[1]
    assert controller.parse_setting(steps, "0") == (0, None)


# ------------------------------------------------------------ the server


def test_a_session_keeps_its_choices_and_reads_its_limits_live(paths, tmp_path):
    """A session's mode, model and thinking effort are its own, kept in its log; its
    limits are read from the config at each use, open sessions too."""
    values = {**settings.DEFAULTS, "model": "scripted",
              "max_jobs": 2,
              "command_foreground_seconds": 4,
              "compact_at_tokens": 50_000, "thinking_effort": "low"}
    runtime = build_runtime(paths, config=lambda: values)
    sid = send(runtime, "q", workspace=str(tmp_path))["session"]
    info = runtime.store.session(sid)
    # The mode and model come from the config when the message names none
    assert (info["mode"], info["model"]) == ("workspace", "scripted")
    session = runtime.harness(sid)
    told = {s["function"]["name"]: s for s in session.tool_schemas()}
    assert "After 4 seconds" in told["run_command"]["function"]["description"]
    # The log keeps no limits: they are read where they are used
    assert "compact_at_tokens" not in session.settings
    assert session.settings["thinking_effort"] == "low"
    assert session.tool_context["jobs"].limit == 2
    # The registry defaults match the shipped setting before live overrides.
    command = tools.TOOLS["run_command"]
    assert "{foreground_seconds}" in command["schema"]["function"]["description"]
    assert "After 30 seconds" in command["render"]({}, {})["function"]["description"]
    shipped = {s["function"]["name"]: s for s in tools.schemas(assembly.DEFAULT_LIMITS)}
    assert "After 30 seconds" in shipped["run_command"]["function"]["description"]
    session.write("session", **session.session_record())
    values.update(max_jobs=9, command_foreground_seconds=7,
                  mode="readOnly", thinking_effort="high")
    # The open session takes the new limits and keeps its thinking effort.
    told = {s["function"]["name"]: s for s in session.tool_schemas()}
    assert "After 7 seconds" in told["run_command"]["function"]["description"]
    assert session.tool_context["jobs"].limit == 9
    assert session.settings["thinking_effort"] == "low"
    runtime.live.clear()
    again = runtime.harness(sid)
    assert again.settings["thinking_effort"] == "low"
    assert again.tool_context["jobs"].limit == 9
    other = send(runtime, "q2", workspace=str(tmp_path))["session"]
    made = runtime.harness(other)
    assert made.tool_context["jobs"].limit == 9
    assert made.settings["mode"] == "readOnly"


def test_the_server_lists_zeros_settings_and_writes_a_change(paths):
    path = config_file()
    path.write_text('max_jobs = 20\n\n[tui]\ntheme = "nord"\n')
    zero = Server(build_runtime(paths, model="scripted",
                                config=settings.Config()), paths)
    reply = zero.answer({"message": "setting/list"})
    listed = {row["name"]: row for row in reply["settings"]}
    assert reply["ok"] and reply["error"] is None
    # ZERO's settings only: the CLI's table is its own
    assert "theme" not in listed and listed["max_jobs"]["value"] == 20
    assert listed["mode"]["kind"] == "mode" and listed["thinking_effort"]["kind"] == "effort"
    assert zero.answer({"message": "setting/set", "name": "max_jobs", "value": 30}) \
        == {"ok": True, "set": {"max_jobs": 30}}
    assert settings.load(path)["max_jobs"] == 30
    assert config.load(path)["theme"] == "nord"
    for name, value, error in [("max_jobs", -1, "0 or more"),
                               ("mode", "careful", "unknown mode"),
                               ("colour", 1, "no setting")]:
        reply = zero.answer({"message": "setting/set", "name": name, "value": value})
        assert not reply["ok"] and error in reply["error"]
    # A broken file is said, and changes wait until it's fixed
    path.write_text("max_jobs = -1\n")
    reply = zero.answer({"message": "setting/list"})
    assert "0 or more" in reply["error"]
    assert listed["max_jobs"]["value"] == 20
    reply = zero.answer({"message": "setting/set", "name": "max_jobs", "value": 5})
    assert "fix it first" in reply["error"]
    # The evals' server reads no config.toml
    bare = Server(build_runtime(paths, model="scripted"), paths)
    with pytest.raises(rt.Refused, match="no config.toml"):
        bare.answer({"message": "setting/list"})


def test_the_servers_idle_time_is_read_at_each_look(paths):
    values = {**settings.DEFAULTS, "server_idle_minutes": 5}
    zero = Server(build_runtime(paths, model="scripted", config=lambda: values), paths)
    assert zero.idle_seconds() == 300
    values["server_idle_minutes"] = 0.5
    assert zero.idle_seconds() == 30
    assert Server(zero.runtime, paths, server_idle_minutes=2).idle_seconds() == 120


def test_bash_takes_the_sessions_timeout(tmp_path):
    from components.shell.tool import run_command
    from components.sandbox.sandbox import Unsandboxed

    result = run_command("sleep 5", sandbox=Unsandboxed(tmp_path),
                  limits={**assembly.DEFAULT_LIMITS, "command_foreground_seconds": 0.3})
    assert result.text.startswith("Timed out after 0.3 s")


def test_evals_keep_the_shipped_limits():
    # agent.py's sessions (the evals') never read config.toml
    assert {name: assembly.DEFAULT_LIMITS[name] for name in (
        "max_jobs",
        "command_foreground_seconds", "compact_at_tokens",
    )} == {"max_jobs": 0, "command_foreground_seconds": 30,
           "compact_at_tokens": None}


# ------------------------------------------------------------ the keys


def test_keys_the_user_set_replace_the_defaults_and_clashes_are_found():
    mine = {"leave": "ctrl+q", "send": "ctrl+s"}
    now = keybindings.current_keys(mine)
    assert now["leave"] == ("ctrl+q",) and now["follow_up"] == ("ctrl+j", "alt+enter")
    # The input's own keys aren't bindings: the message box reads them
    assert keybindings.keymap(mine) == {"leave": "ctrl+q"}
    assert keybindings.clashes("leave", "ctrl+o") == ["sessions"]
    # The sessions view's keys don't meet the input's
    assert keybindings.clashes("rename", "enter") == []
    assert keybindings.clashes("send", "tab") == ["switch_view"]
    assert keybindings.pretty("ctrl+o") == "Ctrl+O"
    assert keybindings.pretty("pagedown") == "PgDn"
    shortcuts = dict(controller.help_topics(mine)["Shortcuts"])
    assert shortcuts["Ctrl+Q"] == keybindings.ACTIONS["leave"].what
    assert shortcuts["Ctrl+S"] == keybindings.ACTIONS["send"].what
    assert "/settings" in dict(controller.help_topics()["Commands"])


# ------------------------------------------------------------ the views


def test_the_settings_view_writes_a_change_and_applies_the_theme_at_once():
    from apps.tui.app import ZeroApp
    from apps.tui.dialogs import ChoiceView, PromptView
    from apps.tui.settings_view import SettingsView

    zero = FakeZeroServer([row("a", "here")], {"a": []})
    # The modes the server's hello names
    app = ZeroApp(zero, "/w", session="a", defaults={"modes": MODES})

    async def steps(pilot):
        await until(pilot, lambda: app.lists.sessions)
        await pilot.press(*"/settings", "enter")
        await until(pilot, lambda: isinstance(app.screen, SettingsView))
        view = app.screen
        assert "Theme" not in shown(view.query_one("#rows"))
        await pilot.press("right", "right")
        assert "Theme" in shown(view.query_one("#rows"))
        assert view.selected == view.rows.index(config.BY_NAME["theme"])
        await pilot.press("enter")
        await until(pilot, lambda: isinstance(app.screen, ChoiceView))
        # auto, dark, light: the list starts on auto
        await pilot.press("down", "down", "enter")
        await until(pilot, lambda: app.screen is view and app.theme == "zero-light")
        assert config.load()["theme"] == "light"
        # Advanced, the last row, then down to the jobs' limit, a number typed
        view.selected = len(view.rows) - 1
        await pilot.press("enter")
        await until(pilot, lambda: isinstance(app.screen, SettingsView)
                    and app.screen is not view)
        view = app.screen
        index = view.rows.index(settings.BY_NAME["max_jobs"])
        await pilot.press(*["down"] * index, "enter")
        await until(pilot, lambda: isinstance(app.screen, PromptView))
        app.screen.query_one("#answer").value = "-1"
        await pilot.press("enter")
        await until(pilot, lambda: app.screen is view)
        assert settings.load()["max_jobs"] == 0
        await pilot.press("enter")
        await until(pilot, lambda: isinstance(app.screen, PromptView))
        answer = app.screen.query_one("#answer")
        answer.value = "80"
        await pilot.press("enter")
        await until(pilot, lambda: app.screen is view
                    and settings.load()["max_jobs"] == 80)
        assert "to every session, open ones too" in shown(
            view.query_one("#preview"))
        await pilot.press("delete")
        await until(pilot, lambda: "max_jobs" not in config_file().read_text())
        await pilot.press("escape", "escape")
        await until(pilot, lambda: app.screen is app.view)
        await pilot.press("ctrl+d")

    drive(app, steps)


def test_a_key_is_rebound_by_pressing_it_and_takes_effect_at_once():
    from apps.tui.app import ZeroApp
    from apps.tui.dialogs import KeyCaptureView
    from apps.tui.session_list_view import SessionListView
    from apps.tui.settings_view import KeyBindingsView, SettingsView

    zero = FakeZeroServer([row("a", "here")], {"a": []})
    # The modes the server's hello names
    app = ZeroApp(zero, "/w", session="a", defaults={"modes": MODES})

    async def steps(pilot):
        await until(pilot, lambda: app.lists.sessions)
        await pilot.press(*"/settings", "enter")
        await until(pilot, lambda: isinstance(app.screen, SettingsView))
        # Key bindings is the row before Advanced, the last
        await pilot.press("up", "up", "enter")
        await until(pilot, lambda: isinstance(app.screen, KeyBindingsView))
        view = app.screen
        view.selected = view.ids.index("sessions")
        await pilot.press("enter")
        await until(pilot, lambda: isinstance(app.screen, KeyCaptureView))
        # A plain letter isn't taken; the app's own keys are off meanwhile
        await pilot.press("x", "up", "backspace")
        assert isinstance(app.screen, KeyCaptureView)
        assert "stays theirs" in shown(app.screen.query_one("Static"))
        await pilot.press("ctrl+d")
        # Ctrl+D leaves, and has no other key: it isn't taken from it
        await until(pilot, lambda: app.screen is view)
        assert app.is_running and config.load()["keys"] == {}
        await pilot.press("enter")
        await until(pilot, lambda: isinstance(app.screen, KeyCaptureView))
        await pilot.press("f2")
        await until(pilot, lambda: app.screen is view)
        assert config.load()["keys"] == {"sessions": "f2"}
        assert "F2" in shown(view.query_one("#rows"))
        await pilot.press("escape", "escape")
        await until(pilot, lambda: app.screen is app.view)
        await pilot.press("ctrl+o")
        await pilot.pause(0.1)
        assert app.screen is app.view
        await pilot.press("f2")
        await until(pilot, lambda: isinstance(app.screen, SessionListView))
        assert "F2 archived" in shown(app.screen.query_one("#sessions-keys"))
        await pilot.press("ctrl+d")

    drive(app, steps)


def test_a_clashing_key_moves_only_when_asked_and_new_line_follows_its_key():
    from apps.tui.app import ZeroApp
    from apps.tui.dialogs import KeyCaptureView, ChoiceView
    from apps.tui.settings_view import KeyBindingsView, SettingsView
    from apps.tui.widgets import MessageBox

    zero = FakeZeroServer([row("a", "here")], {"a": []})
    # The modes the server's hello names
    app = ZeroApp(zero, "/w", session="a", defaults={"modes": MODES})

    async def steps(pilot):
        await until(pilot, lambda: app.lists.sessions)
        await pilot.press(*"/settings", "enter")
        await until(pilot, lambda: isinstance(app.screen, SettingsView))
        # Key bindings is the row before Advanced, the last
        await pilot.press("up", "up", "enter")
        await until(pilot, lambda: isinstance(app.screen, KeyBindingsView))
        view = app.screen
        view.selected = view.ids.index("new_line")
        await pilot.press("enter")
        await until(pilot, lambda: isinstance(app.screen, KeyCaptureView))
        # Ctrl+J is the follow-up's first key, and it has Alt+Enter too
        await pilot.press("ctrl+j")
        await until(pilot, lambda: isinstance(app.screen, ChoiceView))
        await pilot.press("enter")
        await until(pilot, lambda: app.screen is view)
        assert config.load()["keys"] == {"new_line": "ctrl+j",
                                         "follow_up": "alt+enter"}
        # Del puts the default back
        await pilot.press("delete")
        assert config.load()["keys"] == {"follow_up": "alt+enter"}
        view.selected = view.ids.index("new_line")
        await pilot.press("enter")
        await until(pilot, lambda: isinstance(app.screen, KeyCaptureView))
        # Free now: taken with no question
        await pilot.press("ctrl+j")
        await until(pilot, lambda: app.screen is view)
        assert config.load()["keys"] == {"new_line": "ctrl+j",
                                         "follow_up": "alt+enter"}
        await pilot.press("escape", "escape")
        await until(pilot, lambda: app.screen is app.view)
        field = app.view.query_one("#message", MessageBox)
        await pilot.press(*"one", "ctrl+j", *"two")
        assert field.value == "one\ntwo" and not zero.sent
        assert "Ctrl+J new line" in field.placeholder
        await pilot.press("ctrl+d")

    drive(app, steps)


def test_the_main_view_fits_a_screen_and_advanced_holds_the_limits():
    from apps.tui.app import ZeroApp
    from apps.tui.settings_view import SettingsView

    zero = FakeZeroServer([row("a", "here")], {"a": []})
    # The modes the server's hello names
    app = ZeroApp(zero, "/w", session="a", defaults={"modes": MODES})

    async def steps(pilot):
        await until(pilot, lambda: app.lists.sessions)
        await pilot.press(*"/settings", "enter")
        await until(pilot, lambda: isinstance(app.screen, SettingsView))
        main = app.screen
        assert shown(main.query_one("#sections")).split() == ["Session", "Defaults", "Terminal", "More"]
        sections = []
        for _ in range(4):
            sections.append(shown(main.query_one("#rows")).strip("\n"))
            if len(sections) == 2:
                assert sections[-1].splitlines()[0].split() == "Queue messages during a turn Off".split()
                assert "Del resets to Off." in shown(main.query_one("#preview"))
            await pilot.press("right")
        assert shown(main.query_one("#rows")).strip("\n") == sections[0]
        assert sections[1].startswith("Queue messages during a turn")
        assert "Queue messages" not in sections[0] and "Theme" not in sections[1]
        assert "Theme" in sections[2] and "Connections…" in sections[3]
        for screen in sections[:2]:
            assert screen.count("Subagent model") == screen.count("Subagent effort") == 1
            assert "Mode" in screen and "Thinking effort" in screen
            assert screen.count("Services & media") == screen.count("Delegation") == 1
            assert screen.index("Services & media") < screen.index("Web search") < screen.index("Delegation")
        rows = "\n".join(sections)
        destinations = ("Status", "System Health", "Updates", "About ZERO", "Connections", "System Prompts", "Key bindings", "Advanced")
        assert tuple(line.partition("…")[0] for line in sections[3].splitlines()) == destinations
        assert "Core & extensions" in sections[3] and "Models, accounts & MCP" in sections[3]
        assert "Subagents depth" not in rows
        # Count controls independently of the new headings and their margins.
        controls = [line for section in sections[:3] for line in section.splitlines()
                    if line.strip() not in ("", "Services & media", "Delegation")]
        assert len(controls) <= 32
        assert max(len(screen.splitlines()) for screen in sections) <= 20
        await pilot.press("up", "enter")
        await until(pilot, lambda: app.screen is not main
                    and isinstance(app.screen, SettingsView) and app.screen.rows)
        assert shown(app.screen.query_one("#sections")).split() == ["Limits", "Server"]
        assert "Subagents depth" in shown(app.screen.query_one("#rows"))
        await pilot.press("right")
        assert "Minutes idle before the server leaves" in shown(app.screen.query_one("#rows"))
        await pilot.press("escape", "escape")
        await until(pilot, lambda: app.screen is app.view)
        await pilot.press("ctrl+d")

    drive(app, steps)


def test_this_sessions_rows_change_it_and_the_defaults_rows_new_ones():
    from apps.tui.app import ZeroApp
    from apps.tui.dialogs import ChoiceView
    from apps.tui.settings_view import SettingsView

    zero = FakeZeroServer([row("a", "here")], {"a": []})

    # The modes the server's hello names
    app = ZeroApp(zero, "/w", session="a", defaults={"modes": MODES})

    async def steps(pilot):
        await until(pilot, lambda: app.lists.sessions)
        await pilot.press(*"/settings", "enter")
        await until(pilot, lambda: isinstance(app.screen, SettingsView))
        main = app.screen
        # The first row is this session's mode
        await pilot.press("enter")
        await until(pilot, lambda: isinstance(app.screen, ChoiceView))
        await pilot.press("up", "enter")
        await until(pilot, lambda: app.screen is main)
        assert zero.sets[-1] == ("a", {"mode": "readOnly"})
        assert "from this session's next turn" in shown(
            main.query_one("#preview"))
        # The default's mode writes config.toml, not the session
        main.selected = main.rows.index(settings.BY_NAME["mode"])
        await pilot.press("enter")
        await until(pilot, lambda: isinstance(app.screen, ChoiceView))
        await pilot.press("up", "enter")
        await until(pilot, lambda: app.screen is main
                    and settings.load()["mode"] == "readOnly")
        assert len(zero.sets) == 1
        await pilot.press("escape")
        await until(pilot, lambda: app.screen is app.view)
        await pilot.press("ctrl+d")

    drive(app, steps)


def test_the_list_scrolls_with_the_selection():
    """Up and down keep the selected row on screen, in the settings views
    and the key bindings."""
    from textual.containers import VerticalScroll

    from apps.tui.app import ZeroApp
    from apps.tui.settings_view import KeyBindingsView, SettingsView

    zero = FakeZeroServer([row("a", "here")], {"a": []})
    # The modes the server's hello names
    app = ZeroApp(zero, "/w", session="a", defaults={"modes": MODES})

    def on_screen(view):
        scroll = view.query_one(VerticalScroll)
        lines = view.lines[view.selected]
        top = round(scroll.scroll_y)
        return top <= lines.start < lines.stop <= top + scroll.scrollable_content_region.height

    async def steps(pilot):
        await until(pilot, lambda: app.lists.sessions)
        await pilot.press(*"/settings", "enter")
        await until(pilot, lambda: isinstance(app.screen, SettingsView))
        main = app.screen
        await pilot.press("up", "enter")
        await until(pilot, lambda: app.screen is not main
                    and isinstance(app.screen, SettingsView))
        dev = app.screen
        moved = 0
        for _ in range(len(dev.rows)):
            await pilot.press("down")
            await pilot.pause()
            assert on_screen(dev), dev.selected
            moved = max(moved, round(dev.query_one(VerticalScroll).scroll_y))
        assert moved > 0
        # Up from the first row is the last, at the bottom
        dev.selected = 0
        await pilot.press("up")
        await pilot.pause()
        assert dev.selected == len(dev.rows) - 1 and on_screen(dev)
        await pilot.press("escape")
        await until(pilot, lambda: app.screen is main)
        await pilot.press("up", "enter")
        await until(pilot, lambda: isinstance(app.screen, KeyBindingsView))
        keys = app.screen
        for _ in range(len(keys.ids)):
            await pilot.press("down")
            await pilot.pause()
            assert on_screen(keys), keys.selected
        await pilot.press("escape", "escape")
        await until(pilot, lambda: app.screen is app.view)
        await pilot.press("ctrl+d")

    drive(app, steps, size=(100, 16))


def test_a_value_its_model_doesnt_honour_shows_unavailable_on_its_row():
    from apps.tui.app import ZeroApp
    from apps.tui.settings_view import SettingsView

    zero = FakeZeroServer([row("a", "here")], {"a": []})
    zero.now["a"] = {"thinking_effort": "off"}
    zero.effort_support = {("deepseek/swift", True): {"off": False, "high": True}}
    # The modes the server's hello names
    app = ZeroApp(zero, "/w", session="a", defaults={"modes": MODES})

    async def steps(pilot):
        await until(pilot, lambda: app.lists.sessions)
        await pilot.press(*"/settings", "enter")
        await until(pilot, lambda: isinstance(app.screen, SettingsView))
        main = app.screen
        await until(pilot, lambda: "off (unavailable)" in
                    shown(main.query_one("#rows")))
        main.selected = main.rows.index(next(
            row for row in main.rows if getattr(row, "name", "") == "thinking_effort"))
        main.draw()
        assert "Choose a supported thinking effort" in shown(main.query_one("#preview"))

    drive(app, steps)


def test_boolean_setting_across_cli_tui_web_and_session_set(paths, tmp_path):
    """kind == 'boolean' handles true/false/unset and rejects 0/1 across settings.check,
    CLI parsing, TUI controller + SettingsView, Web UI scripts, and session/set."""
    from apps.cli.commands import parse_cli_boolean
    from apps.tui.app import ZeroApp
    from apps.tui.settings_view import SettingsView

    subagents_setting = settings.BY_NAME["subagents"]
    assert subagents_setting.kind == "boolean"
    assert subagents_setting.default is True

    # 1. settings.check
    assert settings.check("subagents", True) is None
    assert settings.check("subagents", False) is None
    for invalid in (0, 1, "true", "false", "yes"):
        assert "true or false" in settings.check("subagents", invalid)
    assert "needs a value" in settings.check("subagents", None)

    # 2. CLI boolean parser
    assert parse_cli_boolean("true", name="subagents") is True
    assert parse_cli_boolean("FALSE", name="subagents") is False
    for invalid in ("0", "1", "yes", "no", ""):
        with pytest.raises(ValueError, match="true or false"):
            parse_cli_boolean(invalid, name="subagents")

    # 3. TUI controller parse_setting & setting_text
    assert controller.setting_text(subagents_setting, True) == "true"
    assert controller.setting_text(subagents_setting, False) == "false"
    assert controller.parse_setting(subagents_setting, "true") == (True, None)
    assert controller.parse_setting(subagents_setting, "false") == (False, None)
    assert controller.parse_setting(subagents_setting, "") == (True, None)
    for invalid in ("0", "1", "yes"):
        val, err = controller.parse_setting(subagents_setting, invalid)
        assert val is None and err is not None and "true or false" in err

    # 4. session/set & setting/set via Server
    ws = tmp_path / "ws_bool"
    ws.mkdir()
    zero = Server(build_runtime(paths, model="scripted", config=settings.Config()), paths)
    sid = zero.answer({
        "message": "session/start",
        "title": "bool-test",
        "source": "cli",
        "workspace": str(ws),
    })["session"]
    ok_false = zero.answer({"message": "session/set", "session": sid, "subagents": False})
    assert ok_false["ok"] is True and ok_false["set"]["subagents"] is False
    ok_true = zero.answer({"message": "session/set", "session": sid, "subagents": True})
    assert ok_true["ok"] is True and ok_true["set"]["subagents"] is True
    for bad in (0, 1, "true", "false"):
        bad_reply = zero.answer({"message": "session/set", "session": sid, "subagents": bad})
        assert bad_reply["ok"] is False and "true or false" in bad_reply["error"]
    assert zero.answer({"message": "setting/set", "name": "subagents", "value": False}) == {
        "ok": True, "set": {"subagents": False},
    }
    assert zero.answer({"message": "setting/set", "name": "subagents", "value": True}) == {
        "ok": True, "set": {"subagents": True},
    }
    for bad in (0, 1, "false"):
        bad_setting = zero.answer({"message": "setting/set", "name": "subagents", "value": bad})
        assert bad_setting["ok"] is False and "true or false" in bad_setting["error"]

    # 5. TUI SettingsView toggles boolean setting in place on Enter
    tui_server = FakeZeroServer([row("a", "here")], {"a": []})
    app = ZeroApp(tui_server, "/w", session="a", defaults={"modes": MODES})

    async def steps(pilot):
        await until(pilot, lambda: app.lists.sessions)
        await pilot.press(*"/settings", "enter")
        await until(pilot, lambda: isinstance(app.screen, SettingsView))
        view = app.screen
        await until(pilot, lambda: subagents_setting in view.rows and "subagents" in view.values)
        view.selected = view.rows.index(subagents_setting)
        view.draw()
        await pilot.press("enter")
        await until(pilot, lambda: settings.load()["subagents"] is False)
        await pilot.press("enter")
        await until(pilot, lambda: settings.load()["subagents"] is True)
        await pilot.press("escape")
        await until(pilot, lambda: app.screen is app.view)
        await pilot.press("ctrl+d")

    drive(app, steps)

    # 6. Web UI details.js & settings.js boolean checkbox + strict parsing
    details_js = (HARNESS / "apps/web_ui/details.js").read_text()
    settings_js = (HARNESS / "apps/web_ui/settings.js").read_text()
    assert 'setting.kind === "boolean"' in details_js
    assert 'input.type = "checkbox"' in details_js
    assert 'setting.kind === "boolean"' in settings_js
    assert 'Choose true or false' in settings_js
