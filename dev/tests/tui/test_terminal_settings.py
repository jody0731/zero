"""Exercise delayed responses through the real Textual event loop."""

import threading

from apps.tui import config
from apps.tui.app import ZeroApp
from apps.tui.settings_view import SettingsView
from operating_system import home_lock
from test_tui import FakeZeroServer, dark_desktop, drive, row, until


def test_a_busy_home_cannot_hold_the_keyboard_or_apply_a_failed_edit(monkeypatch):
    app = ZeroApp(FakeZeroServer([row("a")], {}), "/w", session="a")
    started = threading.Event()
    release = threading.Event()
    writes = []
    notices = []
    original = home_lock.acquire_app_write_lock

    def busy(home, wait_seconds):
        writes.append((threading.get_ident(), wait_seconds))
        started.set()
        assert release.wait(5)
        raise home_lock.HomeLockBusy("updating")

    async def steps(pilot):
        monkeypatch.setattr(home_lock, "acquire_app_write_lock", busy)
        monkeypatch.setattr(app, "notify", lambda text, **kwargs: notices.append(text))
        old = dict(app.config)
        app.save_settings(theme="light")
        try:
            await until(pilot, started.is_set)
            assert writes == [(writes[0][0], 0)]
            assert writes[0][0] != threading.get_ident()
            await pilot.press("x")
            assert app.view.query_one("#message").value == "x"
        finally:
            release.set()
        await until(pilot, lambda: any("Home is busy" in note for note in notices))
        assert app.config == old == config.load()
        monkeypatch.setattr(home_lock, "acquire_app_write_lock", original)
        app.save_settings(theme="light")
        app.save_settings(mouse="off")
        await until(pilot, lambda: app.theme == "zero-light" and app.config["mouse"] == "off")
        assert app.config == config.load()

    drive(app, steps, size=(58, 18))


def test_a_delayed_features_reply_is_owned_by_its_view_and_the_ui_thread():
    started = threading.Event()
    release = threading.Event()
    seen = []

    class Delayed(FakeZeroServer):
        def features(self, model, **options):
            if not started.is_set():
                started.set()
                assert release.wait(5)
                return {"tag": "late"}
            return {"tag": "current"}

    app = ZeroApp(Delayed([row("a")], {}), "/w", session="a")

    class Observed(SettingsView):
        def draw(self):
            if any(self.features.values()):
                seen.append((threading.get_ident(), self))
            super().draw()

    async def steps(pilot):
        old = Observed(app)
        app.push_screen(old)
        try:
            await until(pilot, started.is_set)
            await pilot.press("escape")
            await until(pilot, lambda: old not in app.screen_stack)
            new = Observed(app)
            app.push_screen(new)
            await until(pilot, lambda: new.rows)
        finally:
            release.set()
        await until(pilot, lambda: seen and not app.requests.open)
        assert old.features == {}
        assert all(item == (threading.get_ident(), new) for item in seen)
        assert set(reply["tag"] for reply in new.features.values()) == {"current"}
        await pilot.press("escape")
        assert app.screen is app.view

    drive(app, steps)


def test_quick_key_edits_do_not_drop_each_other_or_assign_a_key_twice(monkeypatch):
    app = ZeroApp(FakeZeroServer([row("a")], {}), "/w", session="a")
    notices = []

    async def steps(pilot):
        monkeypatch.setattr(app, "notify", lambda text, **kwargs: notices.append(text))
        # Both changes were made against the same view before its first callback.
        app.save_settings(keys={"rail": "f6"})
        app.save_settings(keys={"find": "f7"})
        await until(pilot, lambda: app.keys["find"] == ("f7",))
        assert app.config == config.load()
        assert app.config["keys"] == {"rail": "f6", "find": "f7"}
        app.save_settings(keys={"find": "f7"})
        app.save_settings(keys={**app.config["keys"], "send": "f9"})
        app.save_settings(keys={**app.config["keys"], "leave": "f9"})
        await until(pilot, lambda: notices)
        assert "F9" in notices[-1]
        assert app.config == config.load()
        assert app.config["keys"] == {"find": "f7", "send": "f9"}

    drive(app, steps)
