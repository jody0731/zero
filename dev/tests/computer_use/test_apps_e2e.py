"""Private sign-in through the four apps and the real computer-use service."""

import json
import subprocess
import threading
from functools import partial
from pathlib import Path
from urllib.parse import urlencode
from unittest.mock import Mock

import pytest

from apps.cli.main import main as zero
from apps.http_door.door import Door
from apps.http_door.guard import sign_in_code
from apps.tui import app as tui
from browser_env import node_env
from client.connection import Connection, read_token
from dev.tests.computer_use.support import simulated_chrome
from helpers import in_process_server, server_process
from paths import write_whole
from protocol import entries
from test_control import wait_for
from test_mcp import call as call_mcp
from test_tui import drive, shown, until


TASK = "Open the private sign-in window."
REASON = "Sign in to the test page"
INSTRUCTIONS = "Finish signing in in the browser window."
ANSWER = "The turn resumed after private sign-in."
PRIVACY = "Screen capture and automated input are paused while you sign in."
BROWSER_TEST = Path(__file__).resolve().parents[1] / "http_door" / "browser_sign_in.mjs"


def sign_in_script(reason=REASON, *, reopen_browser=False):
    arguments = {"action": "pause_for_sign_in", "instructions": INSTRUCTIONS,
                 "url": "http://127.0.0.1:1234/login"}
    if reason:
        arguments["reason"] = reason
    script = [{"tools": [("browser", arguments)]}]
    if reopen_browser:
        script.append({"tools": [("browser", {"action": "snapshot"})]})
    return [*script, {"content": ANSWER}]


def sign_in_outcome(cancel):
    return "Private sign-in cancelled." if cancel else "Private sign-in completed."


@pytest.fixture
def private_browser(monkeypatch, simulated_chrome):
    monkeypatch.setenv("DISPLAY", ":injected-sign-in")
    return simulated_chrome


@pytest.fixture
def sign_in_server(paths, tmp_path, monkeypatch, private_browser):
    from components.computer_use import controller as computer_controller
    from components.computer_use import service as computer_service

    monkeypatch.setattr(
        computer_service,
        "ComputerUse",
        partial(computer_controller.ComputerUse, lock_dir=tmp_path / "display-locks"),
    )

    def serve(**options):
        return in_process_server(
            paths, sign_in_script(**options), monkeypatch,
            computer_browser_factory=private_browser.browser,
        )

    return serve


def computer_status(connection, sid):
    return connection.call({"message": "computer/status", "session": sid})


def park_sign_in(connection, workspace):
    started = connection.send(TASK, workspace=str(workspace), mode="full", network="on")
    sid = started["session"]
    wait_for(lambda: any(row["id"] == sid and (row["ask"] or {}).get("kind") == "sign_in"
                         for row in connection.sessions()))
    assert computer_status(connection, sid)["paused"] == [sid]
    return sid


def assert_resumed(connection, sid, cancel):
    assert computer_status(connection, sid)["paused"] == []
    records, _ = connection.history(sid, limit=None)
    answer, = [record for record in records if entries.entry_type(record) == "sessions/answer"]
    assert entries.field(answer, "text") == sign_in_outcome(cancel)
    turn, = [record for record in records if entries.entry_type(record) == "sessions/turn_end"]
    assert entries.field(turn, "outcome") == "answered"
    assert entries.field(turn, "answer") == ANSWER


@pytest.mark.parametrize("cancel", [False, True], ids=["done", "cancel"])
def test_web_private_sign_in(paths, tmp_path, cancel):
    reason = REASON if cancel else None
    with (Door(paths, 0, ensure=lambda: None) as door,
          server_process(paths, tmp_path, sign_in_script(reason), simulate_chrome=True)):
        thread = threading.Thread(target=door.serve, daemon=True)
        thread.start()
        try:
            connection = Connection(paths)
            sid = park_sign_in(connection, tmp_path / "work")
            query = urlencode({"sign_in": sign_in_code(read_token(paths.app_token)), "session": sid})
            entry = tmp_path / "sign-in-browser.json"
            write_whole(entry, json.dumps({
                "url": f"http://zero.localhost:{door.port}/?{query}",
                "session": sid, "title": reason or "Private sign-in", "instructions": INSTRUCTIONS,
                "privacy": f"{PRIVACY} Nothing typed during this pause is recorded.",
                "cancel": cancel, "outcome": sign_in_outcome(cancel), "answer": ANSWER,
            }), mode=0o600)
            result = subprocess.run(
                ["node", str(BROWSER_TEST), str(entry)], cwd=tmp_path,
                env=node_env(), capture_output=True, text=True, timeout=90,
            )
            assert result.returncode == 0, result.stdout + result.stderr
            assert_resumed(connection, sid, cancel)
        finally:
            door.stop()
            thread.join(10)


@pytest.mark.parametrize(("keys", "cancel"), [
    (("1",), False), (("2",), True), (("enter",), False), (("down", "enter"), True),
], ids=["1", "2", "enter", "down-enter"])
def test_tui_private_sign_in(paths, tmp_path, monkeypatch, sign_in_server, keys, cancel):
    monkeypatch.setattr(tui, "desktop_theme", lambda: "zero-dark")
    with sign_in_server() as server:
        connection = Connection(paths)
        sid = park_sign_in(connection, tmp_path)
        ask = server.runtime.store.open_ask(sid)
        calls = []
        call = connection.call

        def record_call(payload, *args, **kwargs):
            if payload["message"] in ("computer/sign_in_done", "session/send", "session/submit"):
                calls.append(payload)
            return call(payload, *args, **kwargs)

        monkeypatch.setattr(connection, "call", record_call)
        app = tui.ZeroApp(connection, str(tmp_path), session=sid, model="scripted",
                          defaults=connection.hello())

        async def steps(pilot):
            reply = app.view.query_one("#reply")
            head = app.view.query_one("#askbox .head")
            await until(pilot, lambda: app.focused is reply and reply.read_only)
            text = shown(head)
            assert text.startswith(f"{REASON}\n{INSTRUCTIONS}")
            assert "The private browser window uses" in text
            assert PRIVACY in text and "↑/↓ and Enter, or 1/2" in text
            assert "› 1. Done signing in" in text and "  2. Cancel" in text
            assert "Do you want to proceed?" not in text and "$ " not in text
            assert app.screen is app.view
            await pilot.press("t", "e", "x", "t", "shift+enter")
            assert reply.value == "" and calls == []
            await pilot.press("down")
            assert "› 2. Cancel" in shown(head)
            await pilot.press("up")
            assert "› 1. Done signing in" in shown(head)
            await pilot.press(*keys)
            await until(pilot, lambda: app.client.last_reply == ANSWER
                        and not app.view.query_one("#askbox").display)
            await pilot.press("ctrl+d")

        drive(app, steps)
        assert calls == [{"message": "computer/sign_in_done", "session": sid,
                          "ask": ask["id"], "cancel": cancel}]
        assert_resumed(connection, sid, cancel)


@pytest.mark.parametrize("cancel", [False, True], ids=["done-and-close-session", "cancel-and-close-all"])
def test_cli_private_sign_in_and_close(paths, tmp_path, capsys, sign_in_server, private_browser, cancel):
    with sign_in_server(reopen_browser=True) as server:
        connection = Connection(paths)
        sid = park_sign_in(connection, tmp_path)
        private, = private_browser.children
        assert private.poll() is None
        assert zero(["computer", "status"]) == 0
        assert f"{sid} — sign-in window, private sign-in paused" in capsys.readouterr().out

        assert zero(["computer", "resume", sid, *(["--cancel"] if cancel else [])]) == 0
        assert capsys.readouterr().out.strip() == sign_in_outcome(cancel)
        assert private.poll() == 0
        assert server.runtime.wait(timeout=5)
        assert_resumed(connection, sid, cancel)

        assert computer_status(connection, sid)["sessions"] == [
            {"session": sid, "browser": True, "virtual": False, "visible_sign_in": False},
        ]
        isolated = private_browser.children[-1]
        assert isolated.poll() is None
        assert zero(["computer", "close", *([] if cancel else [sid])]) == 0
        assert capsys.readouterr().out.strip() == f"Closed computer-use workers for {sid}."
        assert isolated.poll() == 0
        assert computer_status(connection, sid)["sessions"] == []


def test_mcp_cannot_answer_private_sign_in(paths, tmp_path, sign_in_server, private_browser):
    from client.connection import ProtocolError
    from client.zero_client import ZeroClient

    with sign_in_server():
        user = Connection(paths)
        mcp_conn = Connection(paths, source="mcp")
        tools = ZeroClient(connection=mcp_conn)
        error, started = call_mcp(tools, "start_agent", {
            "message": TASK, "workspace": str(tmp_path), "mode": "full",
            "network": "on", "wait_seconds": 0,
        })
        assert not error, started
        sid = started["agent_id"]
        error, waited = call_mcp(tools, "wait", {
            "agent_ids": [sid], "wait_seconds": 5,
        })
        assert not error, waited
        waiting = waited["receipts"][0]
        assert waiting["state"] == "waiting_for_user" and waiting["ask"]["kind"] == "sign_in"
        ask_id = waiting["ask"]["id"]
        private, = private_browser.children

        mcp_client = ZeroClient(connection=mcp_conn)
        for reply_kwargs in ({"choice": "done"}, {"prompt": "Done signing in"}):
            with pytest.raises(ProtocolError, match="through the sign-in prompt"):
                mcp_client.message(
                    sid, reply_kwargs.get("prompt") or reply_kwargs.get("choice") or "",
                    ask_id=ask_id,
                    choice=reply_kwargs.get("choice"),
                )
            assert computer_status(user, sid)["paused"] == [sid]
            assert private.poll() is None

        assert user.call({"message": "computer/sign_in_done", "session": sid,
                          "ask": ask_id, "cancel": False}) == {"ok": True, "completed": True}
        error, waited_done = call_mcp(tools, "wait", {
            "agent_ids": [sid], "wait_seconds": 5,
        })
        assert not error, waited_done
        done = waited_done["receipts"][0]
        assert done["state"] == "idle" and done["ask"] is None and done["reply"]["answer"] == ANSWER
        assert_resumed(user, sid, False)


def test_mcp_zero_reply_cannot_approve_computer_crossings(paths, tmp_path, monkeypatch, simulated_chrome):
    from client.connection import ProtocolError
    from client.zero_client import ZeroClient

    desktop = Mock()
    desktop.list_windows.return_value = []
    request = ("desktop", {"action": "list_windows", "surface": "live"})
    script = [{"tools": [request]}, {"content": "Crossing complete."}]
    with in_process_server(paths, script, monkeypatch, computer_browser_factory=simulated_chrome.browser,
                           computer_desktop_factory=lambda *_: desktop):
        human = Connection(paths)
        mcp_conn = Connection(paths, source="mcp")
        mcp = ZeroClient(connection=mcp_conn)
        private = human.start("Private", workspace=str(tmp_path), mode="readOnly")["session"]
        error, reason = call_mcp(mcp, "agents", {"action": "read", "agent_id": private})
        assert error and "contacts" in reason
        parked = mcp.start_agent("Open the approved surface.", workspace=str(tmp_path),
                                 mode="workspace", ask_policy="park_for_user")
        sid = parked["agent_id"]
        assert parked["state"] == "waiting_for_user", parked
        ask = parked["ask"]["id"]
        with pytest.raises(ProtocolError, match="answer from the user"):
            mcp.message(
                sid, "Approve.", ask_id=ask, choice="yes",
            )
        assert not simulated_chrome.children
        desktop.list_windows.assert_not_called()
        receipt = human.send("Approve.", session=sid, reply_to=ask, choice="yes")
        assert receipt["ok"], receipt
        error, waited_done = call_mcp(mcp, "wait", {
            "agent_ids": [sid], "wait_seconds": 5,
        })
        assert not error and waited_done["receipts"][0]["reply"]["answer"] == "Crossing complete."
        assert not simulated_chrome.children
        desktop.list_windows.assert_called_once()
