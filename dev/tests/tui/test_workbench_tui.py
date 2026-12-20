"""Layout, routing and scrolling through a real headless Textual driver."""

import asyncio
from copy import deepcopy
import os
from pathlib import Path
import threading
import time

import pytest

from apps.tui import design
from apps.tui.app import ZeroApp
from apps.tui.dialogs import PromptView
from apps.tui.session_list_view import SessionListView
from client.connection import ProtocolError
from test_tui import ASK_LOG, FakeZeroServer, ask, dark_desktop, drive, row, shown, until


def test_markdown_spacing_does_not_restyle_previous_transcript_rows(monkeypatch):
    from textual.app import App
    from textual.containers import VerticalScroll
    from textual.dom import DOMNode
    from textual.widgets import Markdown

    from apps.tui import widgets

    class Chat(App):
        CSS = design.CSS

        def compose(self):
            yield VerticalScroll(id="transcript")

    async def append():
        app = Chat()
        async with app.run_test(size=(120, 40)) as pilot:
            transcript = app.query_one(VerticalScroll)
            reply = Markdown("**One**\n\nTwo.")
            await transcript.mount(
                widgets.yours("Inspect"), widgets.Fold("List", classes="tool"),
                widgets.message("●", reply, "zero"),
            )
            await pilot.pause()
            first, last = reply.children
            assert first.styles.margin.bottom == 1 and last.styles.margin.bottom == 0
            rows = list(transcript.children)
            geometry = {node: (node.region, node.styles.margin) for node in transcript.walk_children()}
            restyled = []
            update = DOMNode.update_node_styles

            def track(node, *args, **kwargs):
                if node in rows:
                    restyled.append(node)
                return update(node, *args, **kwargs)

            monkeypatch.setattr(DOMNode, "update_node_styles", track)
            await transcript.mount(widgets.yours("Next"))
            await transcript.mount(widgets.message("●", Markdown("Done."), "zero"))
            await pilot.pause()
            assert all((node.region, node.styles.margin) == before for node, before in geometry.items())
            assert restyled == []

    asyncio.run(append())


def test_the_rail_is_a_live_session_switcher_and_keeps_each_draft_with_its_recipient():
    rows = [
        row("parent", "Reports"), row("run", "Proof", parent="parent", started_by="zero"),
        row("reader", "Review tables", parent="run", started_by="zero", state="running"),
        row("previous", "Notes", unseen=True), row("other", "Images", state="failed"),
    ]
    server = FakeZeroServer(rows, {})
    app = ZeroApp(server, "/w", session="parent")

    async def steps(pilot):
        rail = app.view.query_one("#rail-sessions")
        await until(pilot, lambda: "Review tables" in shown(rail))
        original = rail.content.spans
        hover = next(i for i, line in enumerate(shown(rail).splitlines()) if "Review tables" in line)
        await pilot.hover(rail, offset=(4, hover))
        assert original != rail.content.spans
        await pilot.hover(app.view.query_one("#title"))
        assert original == rail.content.spans
        assert design.badge(rows[1]) == ("○", "$secondary")
        assert design.badge({**rows[1], "unseen": True}) == ("●", "$accent")
        assert design.badge({**rows[4], "unseen": True}) == ("✗", "$error")
        assert design.badge(rows[2]) == ("●", "$success")
        assert design.badge(rows[3]) == ("●", "$accent")
        assert design.badge(rows[4]) == ("✗", "$error")
        for state in ("stopping", "queued", "waiting"):
            assert design.badge(row("busy", state=state))[1] == "$warning"
        await pilot.press("ctrl+b")
        assert app.view.query_one("#rail").region.width == 0
        await pilot.press("ctrl+b")
        assert rail.region.width > 0
        app.fill_input("Private draft for Reports")
        app.staged_attachments = [{"attachment_id": "paper", "name": "test.txt"}]

        async def visit(title, sid):
            index = next(i for i, line in enumerate(shown(rail).splitlines()) if title in line)
            await pilot.click(rail, offset=(5, index))
            await until(pilot, lambda: app.client.session == sid)
            await pilot.pause()
            field = app.view.query_one("#message")
            assert app.focused is field
            return field.value

        assert await visit("Review tables", "reader") == ""
        assert not app.staged_attachments
        app.fill_input("For the reader")
        assert await visit("Reports", "parent") == "Private draft for Reports"
        assert app.staged_attachments[0]["attachment_id"] == "paper"
        await pilot.resize_terminal(58, 18)
        assert app.view.query_one("#rail").region.width == 0
        await pilot.press("tab")
        assert isinstance(app.screen, SessionListView)
        await pilot.press("escape")
        await pilot.resize_terminal(121, 28)
        assert await visit("Review tables", "reader") == "For the reader"
        assert not app.staged_attachments and not server.sent

    drive(app, steps, size=(132, 36))


@pytest.mark.parametrize("size", [(52, 16), (87, 26), (136, 31)])
def test_menu_never_displaces_the_composer_and_markdown_follows_reflow(size):
    replies = [{"seq": i, "type": "assistant", "message": {
        "content": "A two-paragraph response. " * 4 + "\n\n**Final line**",
    }} for i in range(1, 6)]
    app = ZeroApp(FakeZeroServer([row("a")], {"a": replies}), "/w", session="a")

    async def steps(pilot):
        field = app.view.query_one("#message")
        transcript = app.transcript
        await until(pilot, lambda: transcript.max_scroll_y > 0 and transcript.scroll_y == transcript.max_scroll_y)
        original = field.region
        await pilot.press("/")
        menu = app.view.query_one("#command-menu")
        assert menu.region.height > 0 and menu.region.bottom <= field.region.y
        assert field.region == original and field.region.bottom >= size[1] - 2
        await pilot.click(app.view.query_one("#commands"), offset=(3, 0))
        assert app.focused is field and field.value == "/new " and not app.connection.sent
        app.fill_input("/")
        await until(pilot, lambda: menu.display)
        await pilot.press("up")
        assert app.view.chosen() == "/orchestration"
        assert menu.scroll_y == menu.max_scroll_y
        await pilot.press("backspace")
        await pilot.resize_terminal(49, 18)
        await until(pilot, lambda: transcript.scroll_y == transcript.max_scroll_y)
        assert app.focused is field and not menu.display
        assert field.placeholder.endswith("new line")

    drive(app, steps, size=size)


def test_a_long_diff_can_be_read_to_the_last_line_with_the_choice_still_visible():
    log = deepcopy(ASK_LOG)
    log[-1]["about"] = "\n".join(f"+ Detail {i}" for i in range(80)) + "\n+ END"
    server = FakeZeroServer([row("a", state="waiting", ask=ask(1))], {"a": log})
    app = ZeroApp(server, "/w", session="a")

    async def steps(pilot):
        box = app.view.query_one("#askbox")
        selection = app.view.query_one("#decision")
        reply = app.view.query_one("#reply")
        await until(pilot, lambda: selection.display)
        assert "+ END" in shown(box.query_one(".head"))
        assert 0 < box.region.height < 10 and box.max_scroll_y > 70
        assert reply.region.bottom < app.size.height and app.focused is reply
        assert "Yes" in shown(selection)
        await pilot.press("down")
        assert "No" in shown(selection)
        await pilot.press("pagedown")
        await until(pilot, lambda: box.scroll_y > 0)
        for _ in range(18):
            app.view.action_page(1)
        await until(pilot, lambda: box.scroll_y == box.max_scroll_y)
        assert app.focused is reply and not server.sent
        assert selection.region.y >= box.region.bottom and "No" in shown(selection)

    drive(app, steps, size=(54, 17))


def test_pinned_shortcut_reorders_across_parents_and_reveals_the_original_at_both_widths():
    now = time.time()
    rows = [
        row("root", "Review release notes", sort_order="4", updated_at=now - 120),
        row("child", "Check the examples", parent="root", sort_order="3", updated_at=now - 15,
            started_by="zero", state="running", pinned=True, pin_order="2"),
        row("other", "Compare the drafts", sort_order="2", pinned=True, pin_order="1", updated_at=now - 3600),
        row("past", "Previous review", archived=True, pinned=True, pin_order="3"),
    ]
    server = FakeZeroServer(rows, {"root": [], "child": []})
    calls = []
    server.reorder_session = lambda *args, **kwargs: calls.append((args, kwargs))
    app = ZeroApp(server, "/w", session="root")

    async def steps(pilot):
        rail = app.view.query_one("#rail-sessions")
        await until(pilot, lambda: "PINNED" in shown(rail))
        assert shown(rail).index("PINNED") < shown(rail).index("WORKFLOW")
        assert "Previous review" not in shown(rail)
        await pilot.press("ctrl+o", "down")
        view = app.screen
        menu = view.query_one("#rows")
        assert view.selected_identity == ("shortcut", "child")
        assert shown(menu).count("Check the examples") == 2
        assert shown(menu).index("Pinned") < shown(menu).index("Sessions")
        for width, height in ((124, 30), (56, 20)):
            await pilot.resize_terminal(width, height)
            await pilot.pause()
            assert "Alt+L original" in shown(view.query_one("#sessions-keys"))
            assert "Review release notes" in shown(view.query_one("#preview"))
            if folder := os.environ.get("ZERO_TUI_SHOTS"):
                (Path(folder) / f"tui-pinned-{width}.svg").write_text(
                    app.export_screenshot(title="ZERO"), encoding="utf-8",
                )
            await pilot.press("alt+l")
            assert view.selected_identity == ("row", "child")
            assert "└─ ◆ Check the examples" in shown(menu)
            await pilot.press("alt+l")
            assert view.selected_identity == ("shortcut", "child")
        await pilot.press("ctrl+down")
        await until(pilot, lambda: calls)
        assert calls == [(("child", "other", "after"), {"section": "pinned"})]
        app.row("child")["pin_order"] = "0"
        app.listed()
        assert view.selected_identity == ("shortcut", "child") and view.selected == 2
        await pilot.press("e", "x", "a")
        assert shown(menu).count("Check the examples") == 1 and "Pinned" not in shown(menu)
        await pilot.press("backspace", "backspace", "backspace", "down", "down", "enter")
        await until(pilot, lambda: app.client.session == "child")

    drive(app, steps, size=(124, 30))


def test_picker_keeps_the_selected_recipient_across_resizes_and_live_reordering():
    rows = [row("a", "Proofs", sort_order="1", updated_at=1),
            row("b", "Catalog", sort_order="2", updated_at=2)]
    app = ZeroApp(FakeZeroServer(rows, {"a": []}), "/w", session="a")

    async def steps(pilot):
        await until(pilot, lambda: app.lists.sessions)
        await pilot.press("ctrl+o")
        view = app.screen
        menu = view.query_one("#rows")
        detail = view.query_one("#detail")
        options = view.query_one("#options")
        index = next(i for i, line in enumerate(shown(menu).splitlines()) if "Catalog" in line)
        await pilot.click(menu, offset=(5, index))
        assert view.chosen()[1]["id"] == "b"
        assert detail.region.x >= options.region.right
        await pilot.resize_terminal(56, 18)
        assert detail.region.y >= options.region.bottom and detail.region.height > 0
        other = next(item for item in app.lists.sessions if item["id"] == "a")
        other.update(updated_at=5, state="waiting")
        app.listed()
        await pilot.pause()
        assert shown(menu).index("Catalog") < shown(menu).index("Proofs")
        other["pinned"] = True
        app.listed()
        await pilot.pause()
        assert shown(menu).index("Proofs") < shown(menu).index("Catalog")
        assert shown(menu).rindex("Proofs") > shown(menu).index("Catalog")
        assert view.chosen()[1]["id"] == "b" and "Catalog" in shown(view.query_one("#preview"))
        await pilot.press("ctrl+r")
        assert app.screen.query_one("#answer").value == "Catalog"
        await pilot.press("escape", "escape")
        app.command("/settings", "")
        await until(pilot, lambda: getattr(app.screen, "rows", []))
        sections = app.screen.query_one("#sections")
        def highlighted():
            label, = [sections.content.plain[span.start:span.end] for span in sections.content.spans
                      if "on $panel" in span.style]
            return label.strip()

        assert highlighted() == "Session"
        x = shown(sections).index("Terminal")
        await pilot.click(sections, offset=(x + 2, 0))
        assert "Theme" in shown(app.screen.query_one("#rows"))
        assert highlighted() == "Terminal"
        await pilot.resize_terminal(108, 28)
        assert "Theme" in shown(app.screen.query_one("#rows"))
        await pilot.press("left")
        assert highlighted() == "Defaults"
        assert "Queue messages" in shown(app.screen.query_one("#rows"))

    drive(app, steps, size=(127, 32))


def test_narrow_sign_in_prompt_keeps_the_masked_field_and_cancel_keys_visible():
    app = ZeroApp(FakeZeroServer([row("a")], {"a": []}), "/w", session="a")
    submitted = []

    async def steps(pilot):
        app.push_screen(PromptView("Open the account settings.\n" * 50 + "Final instruction",
                                   secret=True, submit="Save"), submitted.append)
        await pilot.pause()
        prompt = app.screen
        field = prompt.query_one("#answer")
        instructions = prompt.query_one("#prompt-instructions")
        hint = prompt.query_one(".dialog-keys")
        assert instructions.max_scroll_y > 40 and instructions.region.y >= 0
        assert field.password and field.region.y >= instructions.region.bottom
        assert prompt.query_one("#submit").region.bottom <= hint.region.y
        assert hint.region.bottom <= 16 and "Esc cancel" in shown(hint)
        field.value = "synthetic value"
        await pilot.press("escape")
        assert submitted == [None] and not app.connection.sent
        assert app.screen is app.view

    drive(app, steps, size=(50, 16))


@pytest.mark.parametrize("interrupt", ["ready", "failed", "switch"])
def test_typing_during_first_history_fetch_belongs_to_the_requested_session(interrupt):
    started = threading.Event()
    release = threading.Event()

    class Slow(FakeZeroServer):
        def history(self, sid, **options):
            if not started.is_set():
                started.set()
                assert release.wait(5)
                if interrupt == "failed":
                    raise ProtocolError("Unavailable")
            return super().history(sid, **options)

    server = Slow([row("a"), row("b")], {})
    app = ZeroApp(server, "/w", session="a")

    async def run():
        async with app.run_test(size=(63, 19)) as pilot:
            await until(pilot, started.is_set)
            field = app.view.query_one("#message")
            try:
                app.staged_attachments = [{"attachment_id": "chart", "name": "chart.png"}]
                field.value = "Only for A"
                await pilot.press("enter")
                assert field.value == "Only for A"
                if interrupt == "switch":
                    app.open("b")
            finally:
                release.set()
            await until(pilot, lambda: app.opening is None)
            if interrupt != "ready":
                assert not field.value and not app.staged_attachments
                app.open("a")
                await until(pilot, lambda: app.client.session == "a")
            assert field.value == "Only for A"
            assert app.staged_attachments[0]["attachment_id"] == "chart"
            app.new_session("/w")
            assert not field.value and not app.staged_attachments and not server.sent

    asyncio.run(run())


def test_rejected_send_and_delayed_attachment_restore_to_the_sender_after_leaving():
    sending = threading.Event()
    uploading = threading.Event()
    release = threading.Event()

    class Slow(FakeZeroServer):
        def send(self, text, **options):
            sending.set()
            assert release.wait(5)
            raise ProtocolError("Not accepted")

        def add_attachment(self, path, **options):
            uploading.set()
            assert release.wait(5)
            return {"attachment_id": "new", "name": "notes"}

    app = ZeroApp(Slow([row("a")], {}), "/w", session="a")

    async def steps(pilot):
        field = app.view.query_one("#message")
        app.staged_attachments = [{"attachment_id": "first", "name": "report"}]
        field.value = "Original"
        try:
            await pilot.press("enter")
            await until(pilot, sending.is_set)
            field.value = "Next paragraph"
            app.stage_file("notes")
            await until(pilot, uploading.is_set)
            app.new_session("/w")
            assert not field.value and not app.staged_attachments
            field.value = "Separate"
        finally:
            release.set()
        await until(pilot, lambda: not app.requests.open)
        await pilot.pause()
        assert field.value == "Separate" and not app.staged_attachments
        app.open("a")
        await until(pilot, lambda: app.client.session == "a")
        assert field.value == "Original\n\nNext paragraph"
        assert [item["attachment_id"] for item in app.staged_attachments] == ["first", "new"]

    drive(app, steps)


@pytest.mark.parametrize("size", [(120, 40), (44, 16)])
def test_health_and_about_present_local_details_but_copy_only_the_safe_report(size, monkeypatch):
    from apps.tui.system_view import SystemView
    from apps.tui.settings_view import SettingsView
    import os
    from pathlib import Path

    server = FakeZeroServer([], {})
    server.health = lambda path: {
        "checks": [{"title": "Sandbox", "status": "blocked", "detail": "local-only",
                    "remedy": "Check this folder."}],
        "diagnostics": "safe",
    }
    server.about = lambda: {
        "version": "0.8.0", "build": "a1b2c3", "engine": "/engine", "home": "/home-fixture",
        "development": False, "owners": {"cli": True, "desktop": False},
        "license": "License text", "notices": "Notices text",
    }
    app = ZeroApp(server, "/w")
    copied = []
    monkeypatch.setattr(app, "copy", copied.append)

    async def steps(pilot):
        await app.push_screen(SettingsView(app))
        for key in ("health", "about"):
            await until(pilot, lambda: isinstance(app.screen, SettingsView) and key in app.screen.rows)
            app.screen.selected = app.screen.rows.index(key)
            await pilot.press("enter")
            await until(pilot, lambda: isinstance(app.screen, SystemView) and not app.screen.checking)
            await pilot.pause()
            body = shown(app.screen.query_one("#help"))
            if key == "health":
                assert "local-only" in body and "Check this folder" in body
                await pilot.click("#doctor-copy")
                assert copied == ["safe"]
                await pilot.press("r")
                await until(pilot, lambda: app.screen.diagnostics == "safe")
            else:
                for value in ("0.8.0", "a1b2c3", "/engine", "/home-fixture",
                              "Command line", "License text", "Notices text"):
                    assert value in body
            if folder := os.environ.get("ZERO_WELCOME_SHOTS"):
                (Path(folder) / f"{key}-{size[0]}.svg").write_text(app.export_screenshot(), encoding="utf-8")
            await pilot.press("escape")
        await pilot.press("escape", "ctrl+d")

    drive(app, steps, size=size)


@pytest.mark.parametrize("size", [(120, 38), (44, 16), (32, 14)])
def test_updates_preview_both_tracks_and_rejoin_the_same_session_after_restart(size):
    from apps.tui.updates_view import UpdatesView
    from apps.tui.settings_view import SettingsView
    import os
    from pathlib import Path

    server = FakeZeroServer([row("s", "Project notes")], {"s": []})
    engine = dict(current="0.8.0", latest="0.8.1", digest="a" * 64, available=True)
    shell = dict(current="0.8.0", latest="0.8.1", available=True, installed=True, kind="dmg")
    checks, applied, changes = [], [], []
    owner = threading.get_ident()
    listed = server.settings

    def updates(*, check=False):
        assert threading.get_ident() != owner
        checks.append(check)
        return dict(installed=True, engine=engine.copy(), shell=shell.copy(), last_checked_at=1,
                    changes="## 0.8.1\n\nRetain open questions across restarts.\n[literal]" if engine["available"] else "")

    def settings():
        values, error = listed()
        setting = next(row for row in values if row["name"] == "auto_check_updates")
        setting["value"] = changes[-1] if changes else False
        return values, error

    def apply(selected):
        assert threading.get_ident() != owner
        applied.append(selected)
        if len(applied) == 1:
            raise ProtocolError("Finish active work before updating (1 terminal).")
        engine.update(current="0.8.1", available=False)
        return {"target_version": "0.8.1", "phase": "complete"}

    server.updates = updates
    server.update_engine = apply
    server.settings = settings
    server.set_setting = lambda name, value: changes.append(value)
    app = ZeroApp(server, "/work", session="s", defaults={"updates": True})

    async def steps(pilot):
        await until(pilot, lambda: app.update_available)
        app.draw()
        if size[0] >= 118:
            assert "Update available" in shown(app.view.query_one("#rail-shortcuts"))
        await pilot.press(*"/update", "enter")
        await until(pilot, lambda: isinstance(app.screen, UpdatesView) and app.screen.result)
        await pilot.pause()
        view = app.screen
        summary = view.query_one("#update-summary")
        assert checks[:2] == [False, True]
        for text in ("0.8.0", "0.8.1", "Desktop", "[literal]", "Retain open questions"):
            assert text in shown(summary)
        if folder := os.environ.get("ZERO_WELCOME_SHOTS"):
            (Path(folder) / f"updates-{size[0]}.svg").write_text(app.export_screenshot(), encoding="utf-8")
        assert view.query_one("#apply").region.right <= size[0]
        await pilot.press("a")
        await until(pilot, lambda: not view.working and view.automatic)
        assert changes == [True]
        await pilot.press("u")
        await until(pilot, lambda: "Finish active work" in shown(summary))
        await pilot.press("c")
        await until(pilot, lambda: not view.working and not view.query_one("#apply").disabled)
        await pilot.press("u")
        await until(pilot, lambda: "Engine 0.8.1 is running" in shown(summary))
        assert applied[0] == applied[1] and applied[0]["digest"] == "a" * 64
        assert not view.query_one("#apply").display and app.update_available
        await pilot.press("escape")
        assert app.client.session == "s"
        await app.push_screen(SettingsView(app))
        await until(pilot, lambda: "updates" in app.screen.rows)
        app.screen.selected = app.screen.rows.index("updates")
        await pilot.press("enter")
        await until(pilot, lambda: isinstance(app.screen, UpdatesView) and app.screen.result)
        assert not checks[-1]
        await pilot.press("escape", "escape", "ctrl+d")

    drive(app, steps, size=size)


def test_a_late_release_check_cannot_replace_the_view_above_it():
    from apps.tui.updates_view import UpdatesView

    server = FakeZeroServer([], {})
    gate = threading.Event()

    def waiting(*, check):
        assert gate.wait(5)
        return dict(installed=False, engine=dict(current="0.8.0", available=False),
                    shell=dict(installed=False, available=False))

    server.updates = waiting
    app = ZeroApp(server, "/work")

    async def steps(pilot):
        await app.push_screen(UpdatesView(app))
        await pilot.press("escape")
        gate.set()
        await until(pilot, lambda: not app.requests.open)
        assert app.screen is app.view
        await pilot.press("ctrl+d")

    drive(app, steps)
