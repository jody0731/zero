"""Exercise the real Studio at both window sizes through Textual and the local door."""

import pytest
from textual.widgets import TextArea

from apps.tui.app import ZeroApp
from apps.tui.dialogs import TextView
from apps.tui.settings_view import SettingsView
from apps.tui.system_prompts import EditPrompt, SystemPromptsView
from test_status_hub import capture, connected, settled
from test_tui import drive, shown, until


@pytest.mark.parametrize("size", [(116, 36), (45, 19)])
def test_studio_approval_preview_and_reset(paths, tmp_path, size):
    with connected(paths, tmp_path) as client:
        app = ZeroApp(client, str(tmp_path), defaults=client.hello())

        async def steps(pilot):
            app.command("/settings", "")
            settings = await settled(pilot, SettingsView)
            settings.selected = settings.rows.index("system-prompts")
            settings.action_change()
            studio = await settled(pilot, SystemPromptsView)
            await until(pilot, lambda: studio.item)
            assert studio.item["id"] == "prompt.identity"
            await capture(pilot, "system-prompts")
            await pilot.press("enter")
            edit = await settled(pilot, EditPrompt)
            editor = edit.query_one(TextArea)
            editor.text = "Unknown {missing}"
            await until(pilot, lambda: edit.query_one("#feedback").has_class("problem"))
            editor.text = "A careful editor on {model}"
            await pilot.press("f6")
            diff = await settled(pilot, TextView)
            assert "+A careful editor" in diff.body
            await pilot.press("escape", "ctrl+s")
            await settled(pilot, SystemPromptsView)
            await until(pilot, lambda: studio.item and studio.item["customized"])
            assert studio.item["source"] == editor.text
            await pilot.press("p")
            await until(pilot, lambda: "A careful editor on scripted" in shown(studio.query_one("#prompt-detail")))
            await pilot.press("left", "left", "left")
            await until(pilot, lambda: studio.item)
            assert studio.zone == "System"
            studio.load()
            await until(pilot, lambda: studio.item and studio.item["id"] == "prompt.identity")
            await pilot.press("r", "y", "enter")
            await until(pilot, lambda: studio.item and not studio.item["customized"])
            assert not (paths.home / "system_prompts" / "prompt.md").exists()
            await pilot.press("escape", "escape")
            app.command("/system-prompts", "")
            studio = await settled(pilot, SystemPromptsView)
            await pilot.press("left")
            await until(pilot, lambda: studio.item and studio.zone == "Files")
            assert studio.item["path"].endswith("SOUL.md")
            await pilot.press("right", "right")
            await until(pilot, lambda: studio.item and studio.zone == "Tools")
            assert "action" in studio.item["source"] or "required" in studio.item["source"]

        drive(app, steps, size=size)
