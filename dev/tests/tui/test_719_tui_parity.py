"""Integration tests for Z.E.R.O. 7.19 TUI parity:
(1) Projects (+), grouping, rename, remove, Unassigned,
(2) Button-free shared live stdio MCP caller session (via badge, speaker tags, direct typing),
(3) Unified /accounts (Model + MCP write-only secrets, 0 raw secret leaks),
(5) Monotonic summary_revision guard and strictly non-blocking draw() invariant."""

import asyncio
import json
import os
import select
import subprocess
import sys
import threading
import time
from pathlib import Path
from xml.etree import ElementTree

from rich.cells import cell_len

from apps.tui.accounts_view import AccountsView
from apps.tui.app import ZeroApp
from apps.tui.orchestration_view import EditOrchestrationSkill, OrchestrationView
from apps.tui.connect_view import ServersView
from apps.tui.dialogs import ChoiceView, PromptView, TextView
from apps.tui.session_list_view import SessionListView
from apps.tui.settings_view import SettingsView
from apps.tui.panels import Menu
from client import render, session_list
from client.connection import Connection, NotRunning
from components.mcp_servers import listed as mcp_listed
import components.model.servers as servers
from fake_server import FakeServer
import paths as home_paths

HERE = Path(__file__).parent

LAUNCH_SERVER = """
import sys
sys.path.insert(0, sys.argv[1])
from components.model import servers
from paths import Paths
from server.main import run

catalog = servers.catalog()
catalog["openai"] = {**catalog["openai"], "url": sys.argv[2]}
run(Paths())
"""

def _terminal_text(app):
    # This includes what Textual actually painted, even under a loading overlay.
    document = ElementTree.fromstring(app.export_screenshot())
    return " ".join("".join(document.itertext()).split())


def _shown(widget):
    rendered = widget.render()
    return rendered.plain if hasattr(rendered, "plain") else str(rendered)


async def _until(pilot, predicate, timeout=15.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await pilot.pause(0.05)
    raise AssertionError("Timed out waiting for condition in TUI test")


def _mcp_call(proc, method, params):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
    print(body, file=proc.stdin, flush=True)
    assert select.select([proc.stdout], [], [], 20)[0], method
    payload = json.loads(proc.stdout.readline())
    assert "error" not in payload, payload
    result = payload["result"]
    assert not result.get("isError"), result
    return result


def _call_mcp_tool(proc, name, args):
    result = _mcp_call(proc, "tools/call", {"name": name, "arguments": args})
    return result["structuredContent"]


def test_719_session_list_monotonic_revision_and_tree_order():
    """apply_list_event enforces monotonic summary_revision and stable session positions.
    nested trees and via badges format cleanly."""
    by_id = {}
    rows = session_list.apply_list_event(by_id, {
        "sessions": [
            {
                "id": "s1", "title": "Main", "workspace": "/repo", "state": "idle",
                "updated_at": 10, "created_at": 1, "summary_revision": 5, "ask": None,
                "commissioned_by": {"kind": "caller", "id": "one", "label": "O.N.E."},
            },
            {
                "id": "s2", "title": "Child", "workspace": "/repo", "state": "idle",
                "updated_at": 20, "created_at": 2, "summary_revision": 3, "ask": None,
                "parent": "s1", "started_by": "zero",
            },
            {
                "id": "s3", "title": "Approval", "workspace": "/other", "state": "waiting",
                "updated_at": 5, "created_at": 3, "summary_revision": 2,
                "ask": {"id": "a1", "command": "rm", "created_at": 1},
            },
        ],
    })
    assert rows is not None
    # Newest creation first despite oldest updated_at.
    assert rows[0]["id"] == "s3"

    # Stale lower summary_revision upsert is rejected and returns None.
    stale = session_list.apply_list_event(by_id, {
        "upsert": [
            {
                "id": "s1", "title": "Stale Title", "workspace": "/repo", "state": "idle",
                "updated_at": 99, "created_at": 1, "summary_revision": 4, "ask": None,
            },
        ],
    })
    assert stale is None
    assert by_id["s1"]["title"] == "Main"
    assert by_id["s1"]["summary_revision"] == 5

    # Equal/higher summary_revision updates cleanly.
    fresher = session_list.apply_list_event(by_id, {
        "upsert": [
            {
                "id": "s1", "title": "Fresh Title", "workspace": "/repo", "state": "idle",
                "updated_at": 30, "created_at": 1, "summary_revision": 6, "ask": None,
                "commissioned_by": {"kind": "caller", "id": "one", "label": "O.N.E."},
            },
        ],
    })
    assert fresher is not None
    assert by_id["s1"]["title"] == "Fresh Title"

    # Badges & nested tree order.
    assert "via O.N.E." in session_list.row_title(by_id["s1"])
    assert "Approval" in session_list.row_title(by_id["s3"])
    nested = session_list.nested_rows(fresher)
    ids_and_depths = [(r["id"], d) for r, d in nested]
    assert ids_and_depths[0] == ("s3", 0)
    assert ("s1", 0) in ids_and_depths
    assert ("s2", 1) in ids_and_depths
    assert ids_and_depths.index(("s1", 0)) < ids_and_depths.index(("s2", 1))


def test_719_session_list_child_moved_to_another_project():
    """A child session explicitly moved to Project B renders as a root inside B
    (not nested under its parent in Project A) and leaves Project B in place when waiting."""
    projects = [
        {"project_id": "proj_a", "name": "Project A", "root": "/proj-a"},
        {"project_id": "proj_b", "name": "Project B", "root": "/proj-b"},
    ]
    sessions = [
        {
            "id": "parent-a", "title": "Parent A", "workspace": "/proj-a",
            "project_id": "proj_a", "state": "idle", "updated_at": 10, "created_at": 1,
            "ask": None,
        },
        {
            "id": "child-b", "title": "Moved Child", "workspace": "/proj-a",
            "parent": "parent-a", "project_id": "proj_b", "state": "waiting",
            "ask": {"id": "ask-b", "command": "run", "created_at": 2},
            "updated_at": 20, "created_at": 2,
        },
    ]
    sections = session_list.project_groups(sessions, projects)
    assert [r["id"] for r in session_list.needs_you(sessions)] == ["child-b"]
    assert sections[0][0]["project_id"] == "proj_a"
    assert sections[1][0]["project_id"] == "proj_b"
    assert [(r["id"], depth) for r, depth in sections[0][1]] == [("parent-a", 0)]
    assert [(r["id"], depth) for r, depth in sections[1][1]] == [("child-b", 0)]


def test_picker_line_keeps_wide_names_and_multiline_account_labels_on_one_line():
    for width in (44, 54, 60, 65, 80, 132):
        name = "Lab 🔭 " * 12
        menu = Menu(width - 4, selected=0)
        menu.item(name, "Research" * 8 + "\nSecond", kind="OAuth")
        line = menu.render().plain
        assert len(line.splitlines()) == 1
        assert cell_len(line) <= width - 4
        assert line.startswith("Lab 🔭") and "…" in line
        assert "Research" in line and ("OAuth" in line) == (width >= 60)
    menu = Menu(56, selected=0)
    menu.item("Review", "Approval required", kind="Project")
    assert "Project" in menu.render().plain and "Approval required" in menu.render().plain


def test_719_tui_accounts_mcp_oauth_pending_and_honest_status():
    """TUI AccountsView persists pending MCP OAuth login_id across Escape/reopen,
    guards against stale replies for replaced attempts, and reports honest
    declined-login and pending_remote_confirmation logout status."""
    mcp_calls = []
    stale_status_started = threading.Event()
    stale_status_release = threading.Event()

    class _Stream:
        bye = "stopped"

        def __iter__(self):
            yield {"sessions": []}

        def close(self):
            pass

    class _OAuthConn:
        source = "terminal-1"

        def watch_list(self, *, archived):
            assert archived is None
            return _Stream()

        def call(self, req):
            return {"ok": True, "skills": []}

        def projects(self):
            return []

        def credentials_status(self):
            return {"ok": True, "status": "Credential store: 0 saved."}

        def credentials_list(self, **kwargs):
            return {"ok": True, "entries": []}

        def servers(self):
            return {
                "ok": True,
                "servers": [{
                    "name": "chatgpt",
                    "title": "ChatGPT (research and development)",
                    "auth": "oauth",
                    "pending_login": {"login_id": "model-login-1"},
                    "accounts": [],
                }],
            }

        def mcp_servers(self):
            return ([{"name": "oauth_mcp", "auth": "oauth", "transport": "http"}], [])

        def login_complete(self, name, login_id, callback_url):
            return {"ok": True, "status": "failed", "login_error": "Provider declined"}

        def mcp_login_start(self, name):
            mcp_calls.append(("start", name))
            return {
                "ok": True, "login_id": "mcp-login-99", "status": "pending",
                "auth_url": "https://mcp.example/auth",
            }

        def mcp_login_status(self, name, login_id):
            mcp_calls.append(("status", name, login_id))
            if login_id == "mcp-login-old":
                stale_status_started.set()
                assert stale_status_release.wait(10)
                return {"ok": True, "login_id": login_id, "status": "failed", "login_error": "Old failed"}
            return {"ok": True, "login_id": login_id, "status": "pending"}

        def mcp_login_complete(self, name, login_id, callback_url):
            mcp_calls.append(("complete", name, login_id, callback_url))
            return {"ok": True, "login_id": login_id, "status": "failed", "login_error": "Access denied"}

        def mcp_logout(self, name):
            mcp_calls.append(("logout", name))
            return {"ok": True, "revocation": "pending_remote_confirmation"}

    conn = _OAuthConn()
    app = ZeroApp(conn, "/tmp", mode="workspace", model="local/m", defaults={"mode": "workspace", "model": "local/m"})

    async def drive():
        async with app.run_test(size=(120, 40)) as pilot:
            app.command("/accounts", "")
            await _until(
                pilot,
                lambda: isinstance(app.screen, AccountsView) and not app.screen.fetching,
            )
            view = app.screen
            await _until(pilot, lambda: "Connections · Accounts & MCP" in _terminal_text(app))
            assert "Esc back" in _terminal_text(app)
            wide = _shown(view.query_one("#rows"))
            assert "ChatGPT (research and development)" in wide and "Sign-in pending" in wide
            await pilot.resize_terminal(54, 18)
            await _until(pilot, lambda: "…" in _shown(view.query_one("#rows")))
            narrow = _shown(view.query_one("#rows"))
            assert len(narrow.splitlines()) == len(wide.splitlines())
            assert "Sign-in pending" in narrow and "oauth_mcp" in _terminal_text(app)
            await pilot.resize_terminal(120, 40)
            await _until(pilot, lambda: _shown(view.query_one("#rows")) == wide)

            # 1. Model login_complete returning ok:True, status:"failed" must NOT say "Signed in".
            model_idx = next(i for i, r in enumerate(view.rows) if r.owner == "model" and r.name == "chatgpt")
            view.selected = model_idx
            view.action_manage()
            await _until(pilot, lambda: isinstance(app.screen, ChoiceView) and app.screen.is_mounted)
            await pilot.pause(0.05)
            app.screen.dismiss(("oauth_complete", "model-login-1"))
            await _until(pilot, lambda: isinstance(app.screen, PromptView) and app.screen.is_mounted)
            assert app.screen.secret is True
            await pilot.pause(0.05)
            app.screen.dismiss("http://localhost/cb?error=access_denied")
            # The sign-in callback shows a notice before refreshing. Manage
            # is unavailable until the account rows have been rebuilt.
            await _until(pilot, lambda: "Provider declined" in view.last_notice and not view.fetching)
            assert "Signed in" not in view.last_notice

            # 2. MCP OAuth login_start -> Escape and reopen /accounts -> login_id MUST survive!
            mcp_idx = next(i for i, r in enumerate(view.rows) if r.owner == "mcp" and r.name == "oauth_mcp")
            view.selected = mcp_idx
            view.action_manage()
            await _until(pilot, lambda: isinstance(app.screen, ChoiceView) and app.screen.is_mounted)
            await pilot.pause(0.05)
            app.screen.dismiss("mcp_login_start")
            await _until(pilot, lambda: "oauth_mcp" in app.mcp_pending_logins)
            assert app.mcp_pending_logins["oauth_mcp"]["login_id"] == "mcp-login-99"

            # Close AccountsView with Escape and reopen a fresh /accounts screen.
            await pilot.press("escape")
            await _until(pilot, lambda: app.screen is app.view)
            app.command("/accounts", "")
            await _until(
                pilot,
                lambda: isinstance(app.screen, AccountsView) and not app.screen.fetching,
            )
            view = app.screen
            mcp_idx = next(i for i, r in enumerate(view.rows) if r.owner == "mcp" and r.name == "oauth_mcp")
            view.selected = mcp_idx

            # Re-open manage menu on the fresh screen: Check/Finish/Cancel must still be offered!
            view.action_manage()
            await _until(pilot, lambda: isinstance(app.screen, ChoiceView) and app.screen.is_mounted)
            assert "Check sign-in status" in app.screen.choices
            assert "Finish sign-in (paste callback URL)" in app.screen.choices
            assert "Cancel pending sign-in" in app.screen.choices
            await pilot.pause(0.05)
            app.screen.dismiss("mcp_login_status")
            await _until(pilot, lambda: view.last_notice == "oauth_mcp sign-in pending." and not view.fetching)
            assert ("status", "oauth_mcp", "mcp-login-99") in mcp_calls
            assert app.mcp_pending_logins.get("oauth_mcp", {}).get("login_id") == "mcp-login-99"

            # Finish sign-in with declined status -> reports failure honestly (NEVER "Signed in") and clears pending.
            view.action_manage()
            await _until(pilot, lambda: isinstance(app.screen, ChoiceView) and app.screen.is_mounted)
            await pilot.pause(0.05)
            app.screen.dismiss("mcp_login_complete")
            await _until(pilot, lambda: isinstance(app.screen, PromptView) and app.screen.is_mounted)
            assert app.screen.secret is True
            await pilot.pause(0.05)
            app.screen.dismiss("http://localhost/cb?error=denied")
            await _until(pilot, lambda: "Access denied" in view.last_notice and not view.fetching)
            assert "Signed in" not in view.last_notice
            assert "oauth_mcp" not in app.mcp_pending_logins

            # Stale-reply guard: delayed status reply for old attempt must NOT clobber replacement attempt!
            app.mcp_pending_logins["oauth_mcp"] = {"login_id": "mcp-login-old", "status": "pending"}
            view._run_mcp_action(view.rows[mcp_idx], "mcp_login_status")
            await _until(pilot, lambda: stale_status_started.is_set())
            app.mcp_pending_logins["oauth_mcp"] = {"login_id": "mcp-login-new", "status": "pending"}
            stale_status_release.set()
            await _until(pilot, lambda: app.requests.open == 0)
            await pilot.pause(0.05)
            assert app.mcp_pending_logins.get("oauth_mcp", {}).get("login_id") == "mcp-login-new"

            # 3. MCP logout with pending_remote_confirmation must NOT say "Signed out".
            view.action_manage()
            await _until(pilot, lambda: isinstance(app.screen, ChoiceView) and app.screen.is_mounted)
            await pilot.pause(0.05)
            app.screen.dismiss("mcp_logout")
            await _until(pilot, lambda: "Disconnect pending remote confirmation." in view.last_notice)
            assert "Signed out" not in view.last_notice

            await pilot.press("escape", "ctrl+d")

    asyncio.run(drive())


def test_719_tui_draw_never_makes_synchronous_socket_calls():
    """Every project and account fetch runs off the UI thread on Requests."""
    ui_thread = threading.current_thread()
    sync_violations = []
    bg_calls = []

    class _Stream:
        bye = "stopped"

        def __iter__(self):
            yield {"sessions": []}

        def close(self):
            pass

    class _ThreadCheckingConnection:
        paths = None
        source = "terminal-1"

        def _record(self, name):
            if threading.current_thread() is ui_thread:
                sync_violations.append(name)
            else:
                bg_calls.append(name)

        def watch_list(self, *, archived):
            assert archived is None
            self._record("watch_list")
            return _Stream()

        def call(self, req):
            self._record(req.get("message", "call"))
            return {"ok": True, "skills": []}

        def projects(self):
            self._record("projects")
            return {"ok": True, "projects": []}

        def credentials_status(self):
            self._record("credentials_status")
            return {"ok": True, "status": "Credential store: 0 saved."}

        def credentials_list(self, **kwargs):
            self._record("credentials_list")
            return {"ok": True, "entries": []}

        def servers(self):
            self._record("servers")
            return {"ok": True, "servers": []}

        def mcp_servers(self):
            self._record("mcp_servers")
            return {"ok": True, "servers": []}

    conn = _ThreadCheckingConnection()
    app = ZeroApp(conn, "/tmp", mode="workspace", model="local/demo", defaults={"mode": "workspace", "model": "local/demo"})

    async def drive():
        async with app.run_test(size=(120, 40)) as pilot:
            await _until(pilot, lambda: "projects" in bg_calls)
            app.draw()

            # Open SessionListView and draw.
            await pilot.press("ctrl+o")
            await _until(pilot, lambda: isinstance(app.screen, SessionListView))
            app.screen.draw()
            await pilot.press("escape")

            # Open AccountsView via /accounts.
            app.command("/accounts", "")
            await _until(pilot, lambda: isinstance(app.screen, AccountsView) and not app.screen.fetching)
            app.screen.draw()
            await pilot.press("escape")

            await pilot.press("ctrl+d")

    asyncio.run(drive())
    assert sync_violations == [], f"Synchronous UI-thread calls detected: {sync_violations}"
    for expected in ("projects", "credentials_status", "credentials_list", "servers", "mcp_servers"):
        assert expected in bg_calls, f"Missing background call {expected}; got {bg_calls}"


def test_719_tui_parity_live_server(paths, tmp_path, monkeypatch):
    """End-to-end TUI parity against a live ZERO server covering Projects (+),
    live stdio MCP caller shared timeline and /accounts (Model + MCP)."""
    for name in servers.key_envs():
        monkeypatch.delenv(name, raising=False)

    project_dir = tmp_path / "alpha_tui_repo"
    project_dir.mkdir()

    temp_project_dir = tmp_path / "temp_tui_repo"
    temp_project_dir.mkdir()

    unassigned_dir = tmp_path / "unassigned_tui"
    unassigned_dir.mkdir()

    mcp_listed.add(
        mcp_listed.Entry(
            name="demo_mcp",
            command=sys.executable,
            args=("-c", "pass"),
            env={"DEMO_MCP_SECRET": "${DEMO_MCP_SECRET}"},
            outside_sandbox=True,
        ),
        home_paths.mcp_servers_file(),
    )

    model_secret = "fixture-719-tui-model-secret"
    mcp_secret = "mcp-synthetic-719-tui-token-secret"

    caller_turn_entered = threading.Event()
    caller_turn_release = threading.Event()
    caller_barrier_lock = threading.Lock()
    caller_barrier_status = {"entered": False, "released": False}

    def hold_tui_caller_turn(handler, body):
        raw = json.dumps(body)
        if "Caller active turn for 7.19 TUI" in raw:
            with caller_barrier_lock:
                first_time = not caller_barrier_status["entered"]
                if first_time:
                    caller_barrier_status["entered"] = True
            if first_time:
                caller_turn_entered.set()
                if caller_turn_release.wait(timeout=25.0):
                    with caller_barrier_lock:
                        caller_barrier_status["released"] = True
        return False

    with (
        FakeServer(
            models=["demo-model"],
            reply="Fake TUI reply from server",
            windows={"demo-model": 200000},
            answer_model=hold_tui_caller_turn,
        ) as local_model,
        FakeServer(
            models=["prism-standard"],
            reply="OpenAI fake reply",
            key=model_secret,
        ) as openai_model,
    ):
        home_paths.models_file().write_text(
            '[openai]\napi = "chat_completions"\n'
            f'[local]\nurl = "{local_model.url}"\n'
            '[local.models."demo-model"]\ncontext_window = 200000\n',
            encoding="utf-8",
        )
        home_paths.config_file().write_text(
            'model = "local/demo-model"\nmode = "workspace"\nnetwork = "on"\n',
            encoding="utf-8",
        )

        command = [
            sys.executable, "-c", LAUNCH_SERVER,
            str(HERE.parents[2]), openai_model.url,
        ]
        server = subprocess.Popen(
            command,
            cwd=tmp_path,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            conn = Connection(paths)
            deadline = time.monotonic() + 20
            while True:
                try:
                    conn.hello()
                    break
                except NotRunning:
                    assert server.poll() is None and time.monotonic() < deadline
                    time.sleep(0.05)

            conn.models()

            # Seed one unassigned session.
            seeded = conn.send(
                "Unassigned TUI seed",
                workspace=str(unassigned_dir),
                model="local/demo-model",
                mode="workspace",
            )
            assert seeded.get("ok"), seeded

            caller = subprocess.Popen(
                [sys.executable, str(HERE.parents[2] / "apps/cli/main.py"), "mcp", "serve"],
                cwd=project_dir, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
            )
            try:
                hello = _mcp_call(caller, "initialize", {"clientInfo": {"name": "Test caller"}})
                assert hello["serverInfo"]["name"] == "zero"
                app = ZeroApp(
                    conn,
                    str(unassigned_dir),
                    mode="workspace",
                    model="local/demo-model",
                    defaults={"mode": "workspace", "model": "local/demo-model"},
                )

                async def drive():
                    async with app.run_test(size=(120, 42)) as pilot:
                        await _until(pilot, lambda: len(app.lists.sessions) >= 1)

                        # 1. Projects: /project add, + new session in project.root, rename, remove, Unassigned.
                        app.command("/project", f"add {project_dir} AlphaTui")
                        await _until(pilot, lambda: any(p["name"] == "AlphaTui" for p in app.projects))

                        app.command("/project", f"add {temp_project_dir} TempTui")
                        await _until(pilot, lambda: any(p["name"] == "TempTui" for p in app.projects))

                        await pilot.press("ctrl+o")
                        await _until(pilot, lambda: isinstance(app.screen, SessionListView))
                        list_text = _shown(app.screen.query_one("#rows"))
                        assert "Project: AlphaTui" in list_text
                        assert "+ New session in AlphaTui" in list_text
                        assert "Unassigned" in list_text

                        # Project moves retain selection and survive a fresh server read.
                        await pilot.press("ctrl+down")
                        await _until(pilot, lambda: app.projects[-1]["name"] == "AlphaTui")
                        assert app.screen.chosen()[1]["name"] == "AlphaTui"
                        assert (await asyncio.to_thread(conn.projects))[-1]["name"] == "AlphaTui"
                        await pilot.press("ctrl+up")
                        await _until(pilot, lambda: app.projects[0]["name"] == "AlphaTui")

                        # Pick "+ New session in AlphaTui" and start a session in project_dir.
                        entries = app.screen.entries()
                        alpha_idx = next(
                            i for i, (kind, item, _) in enumerate(entries)
                            if kind == "project_new" and item["name"] == "AlphaTui"
                        )
                        app.screen.selected = alpha_idx
                        app.screen.open_selected()
                        await _until(pilot, lambda: app.screen is app.view)
                        assert app.client.workspace == str(project_dir)
                        assert app.client.project_id is not None

                        app.send("Hello from AlphaTui project")
                        await _until(
                            pilot,
                            lambda: app.client.session is not None and not app.client.running,
                        )
                        proj_sid = app.client.session
                        await _until(
                            pilot,
                            lambda: any(r["id"] == proj_sid and r.get("project_id") for r in app.lists.sessions),
                        )

                        other = (await asyncio.to_thread(
                            conn.start, "Second session", workspace=str(project_dir), model="local/demo-model",
                        ))["session"]
                        await _until(pilot, lambda: app.row(other))
                        await pilot.press("ctrl+o")
                        await _until(pilot, lambda: isinstance(app.screen, SessionListView))
                        await pilot.resize_terminal(56, 20)
                        await pilot.press("down")
                        assert app.screen.chosen()[1]["id"] == other
                        await pilot.press("ctrl+down")
                        await _until(pilot, lambda: app.row(other)["sort_order"] < app.row(proj_sid)["sort_order"])
                        assert app.screen.chosen()[1]["id"] == other
                        await pilot.press("alt+p")
                        await _until(pilot, lambda: app.row(other)["pinned"])
                        assert "◆ Second session" in _shown(app.screen.query_one("#rows"))
                        assert app.screen.selected == 3
                        assert app.screen.chosen()[0] == "row"
                        await pilot.press("alt+l")
                        assert app.screen.selected == 0
                        assert app.screen.chosen()[0] == "shortcut"
                        assert app.screen.chosen()[1]["id"] == other
                        await pilot.press("alt+p")
                        await _until(pilot, lambda: not app.row(other)["pinned"])
                        assert app.screen.selected == 2
                        assert app.screen.chosen()[1]["id"] == other
                        await pilot.press("escape")
                        await pilot.resize_terminal(120, 42)

                        # Rename & remove TempTui.
                        app.command("/project", "rename AlphaTui AlphaRenamed")
                        await _until(pilot, lambda: any(p["name"] == "AlphaRenamed" for p in app.projects))
                        app.command("/project", "remove TempTui")
                        await _until(pilot, lambda: all(p["name"] != "TempTui" for p in app.projects))

                        # 2. Live stdio MCP caller session: start with wait=False so the turn stays
                        # actively running on the barrier, type human input mid-turn in the visible
                        # TUI composer, release barrier, and verify continued stdio MCP caller access.
                        caller_res = await asyncio.to_thread(
                            _call_mcp_tool,
                            caller,
                            "start_agent",
                            {
                                "message": "Caller active turn for 7.19 TUI",
                                "workspace": str(project_dir),
                                "wait_seconds": 0,
                            },
                        )
                        caller_sid = caller_res["agent_id"]
                        await _until(pilot, lambda: caller_turn_entered.is_set())
                        await _until(
                            pilot,
                            lambda: any(
                                r["id"] == caller_sid and r.get("state") == "running"
                                for r in app.lists.sessions
                            ),
                        )
                        caller_row = next(r for r in app.lists.sessions if r["id"] == caller_sid)
                        assert session_list.via_badges(caller_row), caller_row

                        app.open(caller_sid)
                        await _until(
                            pilot,
                            lambda: app.client.session == caller_sid
                            and app.client.running
                            and any(
                                "Caller active turn for 7.19 TUI" in _shown(w)
                                for w in app.view.query(".external .words")
                            ),
                        )
                        title_text = _shown(app.view.query_one("#title"))
                        assert "via " in title_text
                        assert "takeover mode" not in title_text.lower()

                        # Verify caller speaker tag rendered on caller's message.
                        caller_words = [
                            w for w in app.view.query(".external .words")
                            if "Caller active turn for 7.19 TUI" in w.said
                        ]
                        assert caller_words and caller_words[0].label

                        # Type directly in the visible #message composer WHILE caller turn is actively running!
                        assert not caller_turn_release.is_set()
                        assert app.client.running is True
                        mid_turn_receipts = []
                        orig_send = conn.send

                        def capture_mid_turn_send(text, *args, **kwargs):
                            reply = orig_send(text, *args, **kwargs)
                            if text == "Human mid-turn TUI input":
                                mid_turn_receipts.append(reply)
                            return reply

                        conn.send = capture_mid_turn_send
                        try:
                            msg_box = app.view.query_one("#message")
                            msg_box.value = "Human mid-turn TUI input"
                            app.submit(msg_box)
                            # Wait until the request thread has received the mid-turn busy receipt while barrier is held.
                            await _until(
                                pilot,
                                lambda: len(mid_turn_receipts) == 1
                                and app.requests.open == 0
                                and any(
                                    "Human mid-turn TUI input" in w.said
                                    for w in app.view.query(".you .words")
                                ),
                            )
                        finally:
                            conn.send = orig_send
                        assert mid_turn_receipts[0].get("handled_as") in ("steered", "queued"), (
                            f"Expected busy mid-turn receipt, got: {mid_turn_receipts[0]}"
                        )
                        # Release the caller turn barrier AFTER human mid-turn input was accepted!
                        caller_turn_release.set()
                        await _until(
                            pilot,
                            lambda: not app.client.running and len(app.view.query(".zero")) >= 1,
                        )
                        assert caller_barrier_status["entered"] is True
                        assert caller_barrier_status["released"] is True

                        # Confirm stdio MCP caller retains full read + continue access AND actor.kind == "user"!
                        read_after = await asyncio.to_thread(
                            _call_mcp_tool,
                            caller,
                            "agents",
                            {"action": "read", "agent_id": caller_sid},
                        )
                        human_events = [
                            ev for ev in (read_after.get("events") or ())
                            if (ev.get("entry") or {}).get("fields", {}).get("text") == "Human mid-turn TUI input"
                        ]
                        assert human_events, f"Missing human event in agents read: {read_after}"
                        assert human_events[0]["entry"]["fields"]["actor"]["kind"] == "user", human_events[0]
                        follow_res = await asyncio.to_thread(
                            _call_mcp_tool,
                            caller,
                            "message",
                            {
                                "agent_id": caller_sid,
                                "message": "Caller follow-up after human mid-turn TUI input",
                            },
                        )
                        assert follow_res["agent_id"] == caller_sid
                        assert follow_res["from_user"] == []
                        assert [row["message"] for row in read_after["from_user"]] == ["Human mid-turn TUI input"]
                        await _until(
                            pilot,
                            lambda: any(
                                "Caller follow-up after human mid-turn TUI input" in w.said
                                for w in app.view.query(".external .words")
                            ),
                        )

                        # Both routes reach the same account controls.
                        app.command("/settings", "")
                        await _until(
                            pilot, lambda: isinstance(app.screen, SettingsView) and "connections" in app.screen.rows,
                        )
                        app.screen.selected = app.screen.rows.index("connections")
                        await pilot.press("enter")
                        await _until(pilot, lambda: isinstance(app.screen, ServersView))
                        await pilot.press("a")
                        await _until(pilot, lambda: isinstance(app.screen, AccountsView) and not app.screen.fetching)
                        assert "demo_mcp" in _shown(app.screen.query_one("#rows"))
                        await pilot.press("escape", "escape", "escape")
                        await _until(pilot, lambda: app.screen is app.view)

                        app.command("/accounts", "")
                        await _until(
                            pilot,
                            lambda: isinstance(app.screen, AccountsView) and not app.screen.fetching,
                        )
                        acct_view = app.screen
                        acct_text = _shown(acct_view.query_one("#rows"))
                        assert "Model accounts" in acct_text
                        assert "MCP accounts & secrets" in acct_text
                        assert "demo_mcp" in acct_text

                        # Set OpenAI model API key via AccountsView.
                        openai_idx = next(
                            i for i, r in enumerate(acct_view.rows)
                            if r.owner == "model" and r.name == "openai"
                        )
                        acct_view.selected = openai_idx
                        acct_view.action_manage()
                        await _until(
                            pilot,
                            lambda: isinstance(app.screen, ChoiceView) and app.screen.is_mounted,
                        )
                        await pilot.pause(0.05)
                        app.screen.dismiss("set_key")
                        await _until(
                            pilot,
                            lambda: isinstance(app.screen, PromptView) and app.screen.is_mounted,
                        )
                        assert app.screen.secret is True
                        await pilot.pause(0.05)
                        app.screen.dismiss(model_secret)
                        await _until(
                            pilot,
                            lambda: isinstance(app.screen, AccountsView)
                            and any(c.get("ref_id") == "model:openai" for c in app.screen.credentials),
                        )

                        # Set MCP ${DEMO_MCP_SECRET} via AccountsView.
                        mcp_idx = next(
                            i for i, r in enumerate(acct_view.rows)
                            if r.owner == "mcp" and r.name == "demo_mcp"
                        )
                        acct_view.selected = mcp_idx
                        acct_view.action_manage()
                        await _until(
                            pilot,
                            lambda: isinstance(app.screen, ChoiceView) and app.screen.is_mounted,
                        )
                        await pilot.pause(0.05)
                        app.screen.dismiss("set_secret")
                        await _until(
                            pilot,
                            lambda: isinstance(app.screen, PromptView) and app.screen.is_mounted,
                        )
                        await pilot.pause(0.05)
                        app.screen.dismiss("DEMO_MCP_SECRET")
                        await _until(
                            pilot,
                            lambda: isinstance(app.screen, PromptView)
                            and app.screen.is_mounted
                            and app.screen.secret,
                        )
                        await pilot.pause(0.05)
                        app.screen.dismiss(mcp_secret)
                        await _until(
                            pilot,
                            lambda: isinstance(app.screen, AccountsView)
                            and any(c.get("ref_id") == "mcp:demo_mcp" for c in app.screen.credentials),
                        )

                        # Verify 0 raw secret values in rendered Accounts screen.
                        rendered_accounts = _shown(acct_view.query_one("#rows")) + _shown(acct_view.query_one("#preview"))
                        assert model_secret not in rendered_accounts
                        assert mcp_secret not in rendered_accounts
                        await pilot.press("escape")

                        # Fork a built-in, then use it in a new steerable session.
                        app.command("/orchestration", "")
                        await _until(pilot, lambda: isinstance(app.screen, OrchestrationView) and app.screen.item)
                        launcher = app.screen
                        assert launcher.item["found_in"] == "builtin"
                        assert {"build-review", "council", "investigate"} <= {item["name"] for item in launcher.items}
                        assert "Orchestration" in _terminal_text(app)
                        assert "Built in" in _terminal_text(app)
                        await pilot.press("down")
                        await _until(pilot, lambda: launcher.item and launcher.item["name"] == "council")
                        await pilot.press("e")
                        await _until(pilot, lambda: isinstance(app.screen, EditOrchestrationSkill))
                        await _until(pilot, lambda: "Edit orchestration skill" in _terminal_text(app))
                        original = launcher.item
                        assert len(original["revision"]) == 64
                        assert "independent" in original["description"]
                        assert app.screen.query_one("#name").value == "council"
                        assert app.screen.query_one("#description").value == original["description"]
                        assert app.screen.query_one("#instructions").text == original["instructions"]
                        app.screen.query_one("#name").value = "pair-read"
                        await pilot.press("ctrl+s")
                        await _until(pilot, lambda: launcher.item and launcher.item["name"] == "pair-read")
                        assert launcher.item["found_in"] == "zero"
                        assert "My skills" in _terminal_text(app)
                        mine = launcher.item
                        assert mine["revision"] != original["revision"]
                        assert mine["instructions"] == original["instructions"]
                        assert Path(mine["path"]).name == "SKILL.md"
                        assert Path(mine["path"]).parent.name == "pair-read"
                        assert (Path(original["path"]).read_text(encoding="utf-8")
                                .endswith(original["instructions"].strip() + "\n"))
                        await pilot.press("e", "f6")
                        assert app.screen.project
                        app.screen.query_one("#instructions").load_text("Compare readings independently.")
                        await pilot.press("ctrl+s")
                        await _until(pilot, lambda: launcher.item and launcher.item["found_in"] == "project")
                        assert launcher.item["revision"] != mine["revision"]
                        assert "Compare readings independently." in launcher.item["instructions"]
                        assert Path(launcher.item["path"]).is_relative_to(launcher.workspace)
                        assert "Compare readings independently." not in Path(mine["path"]).read_text(encoding="utf-8")
                        before = app.client.session
                        await pilot.press("enter")
                        await _until(pilot, lambda: isinstance(app.screen, PromptView))
                        app.screen.dismiss("Compare these readings")
                        await _until(pilot, lambda: app.client.session and app.client.session != before)
                        await _until(pilot, lambda: not app.client.running and len(app.view.query(".zero")) >= 1)
                        assert any("/pair-read Compare these readings" in w.said for w in app.view.query(".you .words"))
                        assert "Fake TUI reply from server" in _terminal_text(app)
                        assert app.client.workspace == launcher.workspace
                        assert app.client.ask is None
                        await pilot.press("ctrl+d")

                asyncio.run(drive())
            finally:
                caller_turn_release.set()
                caller.stdin.close()
                caller.wait(timeout=10)
        finally:
            server.terminate()
            try:
                server.wait(timeout=15)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait(timeout=5)


def test_session_list_view_draw_200_single_pass_and_nested_projects(monkeypatch):
    """SessionListView.draw() with 200 sessions runs a single layout pass without
    copying session dicts, hoists expanduser once, and preserves nesting/projects."""
    now = time.time()
    flat_rows = [
        {
            "id": f"s-{i:03d}",
            "title": f"Session {i:03d}",
            "workspace": f"/tmp/work/repo-{i % 5}",
            "state": "idle",
            "mode": "workspace",
            "model": "local/demo-model",
            "updated_at": now - i,
            "created_at": now - i - 10,
            "summary_revision": 1,
        }
        for i in range(200)
    ]

    # Fast-path unit checks on session_list helpers.
    plain_title = session_list.row_title(flat_rows[0])
    assert plain_title == "Session 000"
    fast_nested = session_list.nested_rows(flat_rows, pre_sorted=True)
    assert len(fast_nested) == 200
    assert fast_nested[0] == (flat_rows[0], 0)
    assert fast_nested[0][0] is flat_rows[0]

    class _Lists:
        def __init__(self, sessions):
            self.sessions = sessions

    class _ZeroStub:
        def __init__(self, sessions, projects=()):
            self.cwd = "/tmp/work"
            self.lists = _Lists(sessions)
            self.projects = list(projects)

        def first_key(self, name):
            return name

    class _FakeWidget:
        def __init__(self, value=""):
            self.value = value
            self.rendered = None

        def update(self, content):
            self.rendered = content

    from unittest.mock import Mock

    from textual.geometry import Size

    widgets = {
        "#detail": Mock(),
        "#selection": _FakeWidget(),
        "#filter": _FakeWidget(""),
        "#rows": _FakeWidget(),
        "#sessions-title": _FakeWidget(),
        "#sessions-keys": _FakeWidget(),
        "#preview": _FakeWidget(),
    }

    widgets["#rows"].size = Size(60, 20)
    zero = _ZeroStub(flat_rows)
    monkeypatch.setattr(SessionListView, "size", Size(100, 30))
    view = SessionListView(zero)
    monkeypatch.setattr(view, "query_one", lambda selector, *_args: widgets[selector])

    layout_calls = 0
    orig_layout = view._layout_entries

    def counted_layout(*args, **kwargs):
        nonlocal layout_calls
        layout_calls += 1
        return orig_layout(*args, **kwargs)

    monkeypatch.setattr(view, "_layout_entries", counted_layout)

    expanduser_calls = 0
    orig_expanduser = os.path.expanduser

    def counted_expanduser(path):
        nonlocal expanduser_calls
        expanduser_calls += 1
        return orig_expanduser(path)

    monkeypatch.setattr(os.path, "expanduser", counted_expanduser)

    view.draw()
    assert layout_calls == 1
    assert expanduser_calls == 1
    widgets["#detail"].scroll_home.assert_called_once_with(animate=False)
    # Ensure entries() exposes the 3-tuple contract without copying/mutating row dicts.
    raw_entries = view.entries()
    row_items = [item for kind, item, _ in raw_entries if kind == "row"]
    assert len(row_items) == 200
    assert row_items[0] is flat_rows[0]
    assert "_depth" not in row_items[0]

    # Verify nested child depths and project grouping remain intact.
    proj_rows = [
        {
            "id": "p-parent",
            "title": "Project Parent",
            "workspace": "/tmp/alpha",
            "project_id": "proj-alpha",
            "state": "idle",
            "mode": "workspace",
            "model": "local/demo-model",
            "updated_at": now - 5,
            "created_at": now - 20,
        },
        {
            "id": "p-child",
            "title": "Project Child",
            "workspace": "/tmp/alpha",
            "project_id": "proj-alpha",
            "parent": "p-parent",
            "started_by": "zero",
            "state": "idle",
            "mode": "workspace",
            "model": "local/demo-model",
            "updated_at": now - 4,
            "created_at": now - 15,
        },
        {
            "id": "u-free",
            "title": "Unassigned Row",
            "workspace": "/tmp/other",
            "state": "idle",
            "mode": "workspace",
            "model": "local/demo-model",
            "updated_at": now - 1,
            "created_at": now - 10,
        },
    ]
    zero.lists.sessions = proj_rows
    zero.projects = [{"project_id": "proj-alpha", "name": "Alpha", "root": "/tmp/alpha"}]
    layout_calls = 0
    expanduser_calls = 0
    view.draw()
    assert layout_calls == 1
    assert expanduser_calls == 1
    rendered = str(widgets["#rows"].rendered)
    assert "Project: Alpha" in rendered
    assert "Unassigned" in rendered
    assert "└─ Project Child (subagent)" in rendered
    assert "_depth" not in proj_rows[1]
