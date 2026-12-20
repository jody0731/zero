"""Textual inspection across actual session, subagent, job and board updates."""

import threading

from textual.widgets import Input, OptionList

from apps.tui.activity_view import ActivityView
from apps.tui.app import WorkFromThread, ZeroApp
from apps.tui.controller import completions
from apps.tui.dialogs import PromptView
from client.connection import Connection
from client.session_list import agent_tree
from client.zero_client import ZeroClient
from helpers import server_process
from test_tui import FakeZeroServer, dark_desktop, drive, row, shown, until


def test_agent_tree_excludes_conversation_forks_and_bounds_cycles():
    rows = [
        row("fork", parent="root"), row("leaf", started_by="zero", parent="reader"),
        row("reader", started_by="zero", parent="root"), row("root"), row("writer"),
    ]
    assert [(item["id"], depth) for item, depth in agent_tree(rows, "leaf")] == [
        ("root", 0), ("reader", 1), ("leaf", 2),
    ]
    assert [item["id"] for item, _ in agent_tree(rows, "fork")] == ["fork"]
    assert agent_tree(rows, "deleted") == []
    group = row("council", "Council")
    for child in rows[-2:]:
        child.update(started_by="zero", parent="council")
    assert [(item["id"], depth) for item, depth in agent_tree([group, *rows], "reader")] == [
        ("council", 0), ("root", 1), ("reader", 2), ("leaf", 3), ("writer", 1),
    ]
    group["parent"] = "leaf"
    group["started_by"] = "zero"
    assert len(agent_tree([group, *rows], "reader")) == 5
    assert [name for name, _ in completions("/boa")] == ["/boards"]
    assert [name for name, _ in completions("/ag")] == ["/agents"]
    skills = [dict(name=name, description=name, collides_with_command=False)
              for name in ("orch-beta", "orchestration")]
    reserved = [{"name": "skill", "description": "Example", "collides_with_command": False}]
    assert completions("/skill", reserved) == [("/skill skill", "Example")]
    assert [name for name, _ in completions("/orch", skills)] == ["/orchestration", "/orch-beta"]
    assert [name for name, _ in completions("/skill orch", skills)] == [
        "/skill orch-beta", "/skill orchestration",
    ]


def test_agent_inspector_opens_a_child_session_and_shows_its_frame():
    rows = [row("a", "Release"), row("b", "Reader", started_by="zero", parent="a",
                                         frame="Check [red] notes"), row("c", "Fork", parent="a")]
    server = FakeZeroServer(rows, {item["id"]: [] for item in rows})
    app = ZeroApp(server, "/w", session="a")

    async def steps(pilot):
        await until(pilot, lambda: app.lists.sessions)
        app.fill_input("/agents")
        await pilot.press("enter")
        assert isinstance(app.screen, ActivityView)
        assert app.screen.query_one(OptionList).option_count == 2
        await pilot.press("down")
        preview = shown(app.screen.query_one("#activity-detail"))
        assert all(text in preview for text in ("Subagent", "@b", "Check [red] notes", "deepseek"))
        await pilot.press("enter")
        await until(pilot, lambda: app.client.session == "b")
        assert "Subagent · Reader" in shown(app.view.query_one("#title"))
        assert app.screen is app.view

    drive(app, steps, size=(60, 22))


def test_watch_callbacks_end_with_the_last_screen():
    app = ZeroApp(FakeZeroServer([row("a", "Current")], {"a": []}), "/w", session="a")
    delivered = []

    async def steps(pilot):
        app.run_on_screen(delivered.append, "mounted")
        await until(pilot, lambda: delivered == ["mounted"])

    drive(app, steps)
    assert not app.screen_stack
    app.on_work_from_thread(WorkFromThread(app.listed))
    app.on_work_from_thread(WorkFromThread(delivered.append, "closed"))
    assert delivered == ["mounted"]


def test_a_late_read_cannot_redraw_a_closed_activity_screen():
    app = ZeroApp(FakeZeroServer([row("a", "Current")], {"a": []}), "/w", session="a")
    waiting, release = threading.Event(), threading.Event()
    received = []

    def blocked():
        waiting.set()
        assert release.wait(5)
        return "stale"

    async def steps(pilot):
        await until(pilot, lambda: app.lists.sessions)
        app.fill_input("/agents")
        await pilot.press("enter")
        view = app.screen
        assert isinstance(view, ActivityView)
        view.fetch(blocked, received.append)
        await until(pilot, waiting.is_set)
        await pilot.press("escape")
        assert app.screen is app.view
        release.set()
        await until(pilot, lambda: not view.pending)
        assert not received

    drive(app, steps)


def test_an_old_board_reply_cannot_replace_a_different_tab():
    waiting = threading.Event()
    release = threading.Event()

    class Server(FakeZeroServer):
        def board_feed(self, *args, **kwargs):
            waiting.set()
            assert release.wait(5)
            return {"boards": [], "can_post": False, "has_earlier": False}

    app = ZeroApp(Server([row("a", "Current agent")], {"a": []}), "/w", session="a")

    async def steps(pilot):
        await until(pilot, lambda: app.lists.sessions)
        app.fill_input("/boards")
        await pilot.press("enter")
        try:
            await until(pilot, waiting.is_set)
            await pilot.press("1")
        finally:
            release.set()
        await until(pilot, lambda: not app.requests.open)
        assert "Current agent" in shown(app.screen.query_one("#activity-detail"))

    drive(app, steps)


def test_board_paging_posting_and_live_task_output(paths, tmp_path):
    workspace = tmp_path / "work"
    script = [
        {"tools": [("run_command", {
            "command": "printf 'ready [green]\\n'; sleep 60", "background": True,
        })]},
        {"content": "Watching."}, {"content": "Job settled."},
    ]
    with server_process(paths, tmp_path, script, shared_script=True):
        connection = Connection(paths)
        client = ZeroClient(connection=connection)
        sid = connection.start("Notes", mode="full", network="off", workspace=str(workspace))["session"]
        board = client.board("open", name="Proof", members=[sid])["board_id"]
        for number in range(42):
            client.board("post", board_id=board, message=f"Item {number} @all")
        connection.send("Start the job.", session=sid)
        app = ZeroApp(connection, str(workspace), session=sid, defaults=connection.hello())

        async def steps(pilot):
            await until(pilot, lambda: app.row() and app.row().get("jobs"))
            app.fill_input("/boards")
            await pilot.press("enter")
            view = app.screen

            def detail():
                return shown(view.query_one("#activity-detail"))

            await until(pilot, lambda: "#42" in detail())
            assert "Item 41 @all" in detail() and "Item 0 @all" not in detail()
            await pilot.press("left_square_bracket")
            await until(pilot, lambda: "Item 0 @all" in detail())
            assert "#42" not in detail()
            await pilot.press("right_square_bracket")
            await until(pilot, lambda: "#42" in detail())
            await pilot.press("p")
            assert isinstance(app.screen, PromptView)
            app.screen.query_one(Input).value = "Review @all"
            await pilot.press("enter")
            await until(pilot, lambda: "#43" in detail())
            assert "Review @all" in detail()
            await pilot.press("3")
            await until(pilot, lambda: "ready [green]" in detail() and "elapsed" in detail())
            assert view.tab == "Tasks"
            await pilot.press("x")
            assert isinstance(app.screen, PromptView)
            await pilot.press("y", "enter")
            await until(pilot, lambda: not app.row().get("jobs"))
            await pilot.press("escape")
            assert app.screen is app.view

        drive(app, steps)
        assert connection.jobs(sid)[0]["stopped_by"] == "user"
        feed = connection.board_feed(sid)
        assert feed["posts"][-1]["mentions"] == ["all"]


def test_an_active_deep_tree_keeps_focus_across_refresh_resize_and_tab_switches():
    class Server(FakeZeroServer):
        def board_feed(self, *args, **kwargs):
            return {
                "boards": [{"board_id": "proof", "name": "Proof [one]", "seq": 20, "members": ["0"]}],
                "posts": [{"seq": i, "author": "0", "text": f"Update {i}"} for i in range(1, 21)],
                "board_id": "proof", "can_post": False, "has_earlier": False,
            }

    rows = [row("0", "Parent")]
    for i in range(1, 561):
        rows.append(row(str(i), f"Review {i}", parent=str(i - 1), started_by="zero"))
    rows[-2]["frame"] = "Review the evidence."
    app = ZeroApp(Server(rows, {"560": []}), "/w", session="560")

    async def steps(pilot):
        await until(pilot, lambda: app.lists.sessions)
        app.command("/agents", "")
        view = app.screen
        await until(pilot, lambda: len(view.choices) == 561)
        menu = view.query_one(OptionList)
        pane = view.query_one("#activity-scroll")
        assert menu.region.right <= pane.region.x
        assert view.selected == "560" and menu.highlighted == 560
        await pilot.press("up")
        assert "Review 559" in str(menu.get_option_at_index(559).prompt)
        detail = view.query_one("#activity-detail")
        assert "Review 559" in shown(detail) and "Review the evidence." in shown(detail)
        same = menu.get_option_at_index(559)
        view.listed()
        assert menu.get_option_at_index(559) is same
        await pilot.resize_terminal(50, 16)
        assert menu.region.bottom <= pane.region.y and menu.highlighted == 559
        assert "Review 559" in str(menu.get_option_at_index(559).prompt)
        tabs = view.query_one("#activity-tabs")
        await pilot.click(tabs, offset=(shown(tabs).index("Boards") + 1, 0))
        await until(pilot, lambda: "Update 20" in shown(detail))
        assert "Read only" in str(menu.get_option_at_index(0).prompt)
        assert "P post" not in shown(view.query_one("#activity-keys"))
        await pilot.press("p")
        assert app.screen is view
        await pilot.press("left")
        assert view.tab == "Agents" and view.selected == "560"

    drive(app, steps, size=(125, 35))
