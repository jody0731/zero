"""Private sign-in through the Server, Runtime and durable question protocol."""

import json
import os
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import assembly
import paths as home_paths
from components.computer_use import controller
from components.computer_use.controller import LIVE_SIGN_IN_REQUIRED, ComputerUse, SignInPause
from operating_system.display_lock import (
    DISPLAY_RESERVED, PAUSED, DisplayLock, DisplayReserved,
    display_lock_directory, physical_display_key,
)
from components.computer_use.hooks import ComputerUseHook
from operating_system.computer_processes import stop_process, wait_for
from core import entries, tools
from dev.evalkit.scripted import ScriptedModel
from dev.tests.computer_use.support import computer_server, request_server, simulated_chrome


SIGN_IN_CHILD = """
import json
import os
import sys

import assembly
from components.computer_use.controller import ComputerUse
from operating_system.display_lock import display_lock_directory
from paths import Paths

pool = ComputerUse(Paths().state / "computer_use", lock_dir=sys.argv[1])
lock = pool.display_lock
print(json.dumps([str(display_lock_directory(os.getuid())), str(lock.directory),
                  lock.signin_name, lock.live_name]), flush=True)
try:
    if sys.stdin.readline():
        pool.begin_sign_in_pause(
            "private", surface="live", url=None, instructions=None,
            limits=assembly.DEFAULT_LIMITS, mode="full", network="on",
        )
        sys.stdin.read()
finally:
    pool.shutdown()
"""


@pytest.fixture(autouse=True)
def display_runtime(tmp_path, monkeypatch):
    runtime = tmp_path / "display-runtime"
    runtime.mkdir(mode=0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    return runtime


@contextmanager
def sign_in_child(tmp_path, monkeypatch, *, display=":0.0"):
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    child_runtime = tmp_path / "child-display-runtime"
    child_runtime.mkdir(mode=0o700)
    child_home = tmp_path / "child-home"
    source = Path(__file__).resolve().parents[3]
    env = {**os.environ, "DISPLAY": display, "XDG_RUNTIME_DIR": str(child_runtime),
           "ZERO_HOME": str(child_home), "PYTHONPATH": str(source)}
    env.pop("WAYLAND_DISPLAY", None)
    with subprocess.Popen([sys.executable, "-B", "-c", SIGN_IN_CHILD, str(tmp_path / "display-locks")],
                          cwd=tmp_path, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
        try:
            yield child, child_home / "state" / "computer_use" / "pauses" / "private.json"
        finally:
            child.stdin.close()
            try:
                child.wait(timeout=4)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
                raise


@pytest.mark.parametrize("child_display", [":0.0", "unix:0"])
def test_separate_home_refuses_live_work_and_sign_in_until_the_owner_is_killed(
    tmp_path, monkeypatch, child_display,
):
    monkeypatch.setenv("ZERO_HOME", str(tmp_path / "parent-home"))
    desktop = Mock()
    desktop.list_windows.return_value = []
    options = {"limits": assembly.DEFAULT_LIMITS, "mode": "full", "network": "on"}
    with sign_in_child(tmp_path, monkeypatch, display=child_display) as (child, barrier):
        pool = ComputerUse(home_paths.Paths().state / "computer_use", desktop_factory=lambda *_: desktop,
                           lock_dir=tmp_path / "display-locks")

        def live_desktop(action, **arguments):
            return pool.desktop_action("reader", {"surface": "live", "action": action, **arguments},
                                       sandbox=None, outside=None, attachments=None, **options)

        def sign_in():
            pool.begin_sign_in_pause("other", surface="live", url=None, instructions=None, **options)

        try:
            child.stdin.write(b"\n")
            child.stdin.flush()
            wait_for(child, barrier.is_file, "Child's sign-in pause", timeout_seconds=4)
            lock = pool.display_lock
            assert json.loads(child.stdout.readline()) == [
                str(display_lock_directory(os.getuid())), str(lock.directory),
                lock.signin_name, lock.live_name,
            ]
            assert lock.signin_name == "local-display.signin.lock"
            assert pool.is_display_reserved()
            with pytest.raises(ValueError, match=PAUSED):
                live_desktop("capture")
            with pytest.raises(ValueError, match=PAUSED):
                live_desktop("click", coordinate=[1, 2])
            desktop.start.assert_not_called()
            desktop.capture_raw.assert_not_called()
            desktop.click.assert_not_called()
            with pytest.raises(ValueError, match=DISPLAY_RESERVED):
                sign_in()
            assert not pool.is_paused("other")
            child.kill()
            assert child.wait(timeout=4) == -signal.SIGKILL
            assert not pool.is_display_reserved()
            assert live_desktop("list_windows").fields["windows"] == ()
            live_desktop("click", coordinate=[1, 2])
            desktop.click.assert_called_once_with((1, 2), expected_bounds=None)
            sign_in()
            assert pool.is_paused("other") and pool.is_display_reserved()
            pool.discard_pause("other")
            assert not pool.is_display_reserved()
        finally:
            pool.shutdown()


def test_sign_in_drains_a_live_operation_in_a_separate_process(tmp_path, monkeypatch):
    monkeypatch.setenv("ZERO_HOME", str(tmp_path / "parent-home"))
    with sign_in_child(tmp_path, monkeypatch) as (child, barrier):
        pool = ComputerUse(home_paths.Paths().state / "computer_use", lock_dir=tmp_path / "display-locks")
        try:
            with pool.operation("reader", live=True):
                child.stdin.write(b"\n")
                child.stdin.flush()
                wait_for(child, pool.is_display_reserved, "Child's display reservation", timeout_seconds=4)
                assert not barrier.exists()
                with pytest.raises(ValueError, match=PAUSED):
                    with pool.operation("other", live=True):
                        pytest.fail("A live operation joined while sign-in was draining.")
            wait_for(child, barrier.is_file, "Child's exclusive display lock", timeout_seconds=4)
            assert pool.is_display_reserved()
        finally:
            pool.shutdown()
    assert child.returncode == 0
    assert not pool.is_display_reserved()


def test_recovered_pause_without_a_lease_clears_only_its_own_ask(tmp_path):
    directory = tmp_path / "display-locks"
    pool = ComputerUse(tmp_path / "computer", lock_dir=directory)
    observer = DisplayLock(lock_dir=directory)
    try:
        assert pool.restore_pause("one", "live", None) is True
        assert pool.restore_pause("two", "browser", None) is False
        assert pool.display_pauses == {"one"}
        assert not pool.is_paused("two")
        assert observer.is_reserved()
        pool.clear_pause("one")
        assert not observer.is_reserved()
        assert pool.restore_pause("three", "live", None) is True
        assert observer.is_reserved()
    finally:
        pool.shutdown()
    assert not observer.is_reserved()
    with observer.live_operation():
        assert not observer.is_reserved()


@pytest.mark.parametrize("recovered", [False, True])
def test_failed_close_keeps_the_pause_barrier_and_display_lease(
    tmp_path, simulated_chrome, monkeypatch, recovered,
):
    monkeypatch.setenv("WAYLAND_DISPLAY", "injected")
    directory = tmp_path / "display-locks"
    pool = ComputerUse(tmp_path / "computer", browser_factory=simulated_chrome.browser, lock_dir=directory)
    observer = DisplayLock(lock_dir=directory)
    sid = "private"
    path = pool.pause_path(sid)
    try:
        if recovered:
            pause = SignInPause("browser", "about:blank", 123)
            home_paths.write_whole(path, json.dumps(asdict(pause)), mode=0o600)
            pool.restore_pause(sid, pause.surface, pause.url, barrier=pause)
            close = Mock()
            monkeypatch.setattr(controller, "stop_profile_process", close)
        else:
            pool.begin_sign_in_pause(
                sid, surface="browser", url=None, instructions=None,
                limits=assembly.DEFAULT_LIMITS, mode="full", network="on",
            )
            browser = pool.sessions[sid].browser
            close = Mock(wraps=browser.close_visible)
            monkeypatch.setattr(browser, "close_visible", close)

        saved = path.read_bytes()
        lease = pool.sign_in_lease
        close.side_effect = TimeoutError("The private browser did not exit.")
        try:
            with pytest.raises(TimeoutError, match="did not exit"):
                pool.clear_pause(sid)
            assert pool.is_paused(sid) and path.read_bytes() == saved
            assert pool.is_display_reserved() and pool.display_pauses == {sid}
            assert pool.sign_in_lease is lease
            with pytest.raises(ValueError, match=PAUSED):
                with observer.live_operation():
                    pytest.fail("Live input would reach the private window.")
            with pytest.raises(ValueError, match=DISPLAY_RESERVED):
                observer.acquire_sign_in()
        finally:
            close.side_effect = None

        pool.clear_pause(sid)
        assert close.call_count == 2
        assert not path.exists() and not pool.is_paused(sid)
        assert not pool.display_pauses and pool.sign_in_lease is None
        with observer.live_operation():
            assert not observer.is_reserved()
    finally:
        pool.shutdown()


def test_display_lock_uses_a_fixed_private_directory_and_rejects_unsafe_modes(tmp_path, display_runtime, monkeypatch):
    monkeypatch.setattr("operating_system.display_lock.FALLBACK_LOCK_ROOT", tmp_path)
    monkeypatch.setenv("TMPDIR", str(tmp_path / "ignored-tmpdir"))
    uid = os.getuid()
    directory = display_lock_directory(uid)
    assert directory == tmp_path / f"zero-display-{uid}"
    lock = DisplayLock(lock_dir=directory)
    with lock.live_operation():
        assert lock.directory.stat().st_mode & 0o777 == 0o700
    for mode in (0o750, 0o755, 0o777):
        directory.chmod(mode)
        with pytest.raises(OSError, match="private 0700 directory"):
            lock.acquire_sign_in()
    directory.chmod(0o700)
    real_lstat = Path.lstat
    foreign = SimpleNamespace(st_mode=stat.S_IFDIR | 0o700, st_uid=uid + 1, st_dev=0, st_ino=0)
    with monkeypatch.context() as spoof:
        spoof.setattr(Path, "lstat", lambda path: foreign if path == directory else real_lstat(path))
        with pytest.raises(OSError, match="private 0700 directory"):
            lock.acquire_sign_in()
    link = tmp_path / "runtime-link"
    link.symlink_to(display_runtime, target_is_directory=True)
    with pytest.raises(OSError):
        DisplayLock(lock_dir=link).acquire_sign_in()
    assert not list(display_runtime.iterdir())


def test_local_display_aliases_share_a_key_and_remote_screens_share_their_own():
    for display in (":0", ":0.0", "unix:0", "unix/:1.2", "localhost:0",
                    "127.0.0.1:0.0", f"{socket.gethostname().upper()}:0.1"):
        assert physical_display_key({"DISPLAY": display}) == "local-display"
    assert physical_display_key({}) == "local-display"
    assert physical_display_key({"WAYLAND_DISPLAY": "wayland-0"}) == "local-display"
    assert physical_display_key({"XDG_SESSION_TYPE": "wayland", "DISPLAY": "otherhost:10"}) == "local-display"
    remote = physical_display_key({"DISPLAY": "otherhost:10"})
    assert remote != "local-display"
    assert physical_display_key({"DISPLAY": "OTHERHOST:10.0"}) == remote
    assert physical_display_key({"DISPLAY": "otherhost:11"}) != remote


def test_stop_profile_process_propagates_proc_read_error_and_retains_lease(tmp_path, monkeypatch):
    directory = tmp_path / "display-locks"
    pool = ComputerUse(tmp_path / "computer", lock_dir=directory)
    observer = DisplayLock(lock_dir=directory)
    child = subprocess.Popen(
        [sys.executable, "-B", "-c", "import time; time.sleep(30)",
         f"--user-data-dir={pool.profile('private')}"], cwd=tmp_path,
    )
    try:
        pause = SignInPause("browser", "about:blank", child.pid)
        path = pool.pause_path("private")
        home_paths.write_whole(path, json.dumps(asdict(pause)), mode=0o600)
        assert pool.restore_pause("private", pause.surface, pause.url, barrier=pause) is True
        real_read_bytes = Path.read_bytes

        def deny_cmdline(self):
            if self == Path(f"/proc/{child.pid}/cmdline"):
                raise PermissionError("proc unreadable")
            return real_read_bytes(self)

        with monkeypatch.context() as denied:
            denied.setattr(Path, "read_bytes", deny_cmdline)
            with pytest.raises(PermissionError, match="proc unreadable"):
                pool.clear_pause("private")
            assert pool.is_paused("private") and path.exists()
            assert pool.is_display_reserved() and observer.is_reserved()
            assert child.poll() is None

        pool.clear_pause("private")
        assert child.wait(timeout=2) < 0
        assert not pool.is_paused("private") and not path.exists()
        assert not observer.is_reserved()
    finally:
        stop_process(child)
        pool.shutdown()


def test_a_failed_live_lock_open_clears_the_sign_in_marker(tmp_path):
    directory = tmp_path / "locks"
    directory.mkdir(mode=0o700)
    lock = DisplayLock({}, lock_dir=directory)
    target = tmp_path / "unrelated"
    target.write_text("kept")
    live = directory / lock.live_name
    live.symlink_to(target)
    with pytest.raises(OSError):
        lock.acquire_sign_in()
    marker = directory / lock.signin_name
    assert not lock.is_reserved() and marker.read_bytes() == b""
    assert target.read_text() == "kept"
    live.unlink()
    lease = lock.acquire_sign_in()
    try:
        assert marker.read_text() == f"{os.getpid()}\n"
        assert marker.stat().st_mode & 0o777 == live.stat().st_mode & 0o777 == 0o600
    finally:
        lock.release_sign_in(lease)
    assert marker.read_bytes() == b""


@pytest.mark.parametrize("surface", [{}, {"surface": "virtual"}])
def test_virtual_desktop_cannot_start_private_sign_in(tmp_path, surface):
    pool = ComputerUse(tmp_path / "computer", lock_dir=tmp_path / "display-locks")
    options = {"url": None, "instructions": None, "limits": assembly.DEFAULT_LIMITS,
               "mode": "full", "network": "on"}
    try:
        with pytest.raises(ValueError, match="Private sign-in requires surface='live'"):
            pool.begin_sign_in_pause("virtual", **surface, **options)
        context = {"computer_use": pool, "computer_session": "virtual", "mode": "full",
                   "network": "on", "on_a_server": True}
        call = SimpleNamespace(name="desktop", args={"action": "pause_for_sign_in", **surface},
                               turn=SimpleNamespace(session=SimpleNamespace(tool_context=context)))
        assert ComputerUseHook().before_tool(call).reason == LIVE_SIGN_IN_REQUIRED
        assert ComputerUseHook().approve(call).reason == LIVE_SIGN_IN_REQUIRED
        assert not pool.is_display_reserved() and not pool.sessions
    finally:
        pool.shutdown()


def assert_paused(server, sid, request_server):
    runtime = server.runtime
    session = runtime.harness(sid)
    status = request_server(server, "computer/status", session=sid)
    assert status["ok"] and status["paused"] == [sid]
    for surface in ("browser", "virtual", "live"):
        preview = request_server(server, "computer/preview", session=sid, source="web", surface=surface)
        assert not preview["ok"] and "frame" not in preview
    hook = ComputerUseHook()
    for name, args in (
        ("browser", {"action": "open", "url": "http://127.0.0.1/"}),
        ("browser", {"action": "screenshot"}),
        ("desktop", {"action": "capture"}),
        ("desktop", {"action": "click", "coordinate": [1, 2]}),
        ("desktop", {"action": "type", "text": "Agent input while paused"}),
    ):
        call = SimpleNamespace(name=name, args=args, turn=SimpleNamespace(session=session))
        assert hook.before_tool(call).reason == PAUSED
        result = tools.run(name, args, session.tool_context)
        assert result.failed and result.text == PAUSED
    assert tools.run("browser", {"action": "close"}, session.tool_context).text == "The isolated browser is closed."


@pytest.mark.parametrize(("surface", "mode", "cancelled"), [
    ("browser", "readOnly", False), ("browser", "full", True),
    ("live", "workspace", True), ("live", "workspace", False),
])
def test_sign_in_survives_server_restart_and_only_resumes_with_the_outcome(
    computer_server, request_server, simulated_chrome, monkeypatch, surface, mode, cancelled,
):
    monkeypatch.setenv("DISPLAY", ":injected-sign-in")
    url = "http://127.0.0.1:1234/login"
    tool = "browser" if surface == "browser" else "desktop"
    args = {"action": "pause_for_sign_in", "reason": "Sign in to the test page",
            "instructions": "Finish the private sign-in and choose Done."}
    initial = []
    if tool == "browser":
        initial.append({"tools": [("browser", {"action": "open", "url": url})]})
    else:
        args["surface"] = surface
    initial.append({"tools": [(tool, args)]})
    before = ScriptedModel(initial)
    options = {"computer_browser_factory": simulated_chrome.browser}
    first = computer_server({"sign-in": before}, **options)
    first.runtime.start()
    ack = request_server(first, "session/send", text="sign-in", mode=mode, network="on", source="cli")
    assert ack["ok"], ack
    sid = ack["session"]
    assert first.runtime.wait(timeout=4)
    ask = first.runtime.store.open_ask(sid)
    assert ask is not None and ask["kind"] == "sign_in" and ask["requires_user"]
    assert json.loads(ask["choice_labels"]) == {"done": "Done signing in", "cancel": "Cancel"}
    ask_id = ask["id"]
    pool = first.runtime.services["computer_use"].pool
    barrier = pool.pause_path(sid)
    assert barrier.stat().st_mode & 0o777 == 0o600
    assert_paused(first, sid, request_server)
    assert pool.is_display_reserved() == (surface in ("browser", "live"))
    if tool == "browser":
        automated, private = simulated_chrome.children
        assert automated.poll() is not None
        assert simulated_chrome.connections[0].closed
        assert "--remote-debugging-pipe" in automated.argv
        assert all(not arg.startswith("--remote-debugging") for arg in private.argv)
        assert private.argv[-1] == url
        assert ({arg for arg in automated.argv if arg.startswith("--user-data-dir=")}
                == {arg for arg in private.argv if arg.startswith("--user-data-dir=")})
        assert private.poll() is None
        assert json.loads(barrier.read_text())["visible_pid"] == private.pid
        desktop = Mock()
        other = {"id": "other", "pid": private.pid + 1}
        desktop.list_windows.side_effect = [[other], [{"id": "private", "pid": private.pid}, other]]
        with monkeypatch.context() as patch:
            patch.setattr(pool, "desktop_factory", lambda surface, size: desktop)
            for source, target in (("mcp", ask_id), ("web", "stale")):
                refusal = request_server(first, "computer/focus_sign_in", session=sid,
                                         source=source, ask=target)
                assert not refusal["ok"] and not desktop.focus_window.called
            result = request_server(first, "computer/focus_sign_in", session=sid,
                                    source="web", ask=ask_id)
            assert result["ok"] and result["focused"]
            assert desktop.list_windows.call_count == 2
            desktop.focus_window.assert_called_once_with("private")
            desktop.capture_raw.assert_not_called()
            desktop.close.assert_called_once()
            assert pool.is_paused(sid) and private.poll() is None
    else:
        assert simulated_chrome.children == []

    generic = request_server(first, "session/submit", session=sid, text="Generic reply",
                             source="cli", reply_to=ask_id, choice="done")
    assert not generic["ok"] and "sign-in prompt" in generic["error"]
    ordinary_source = request_server(first, "computer/sign_in_done", session=sid, ask=ask_id, source="mcp")
    assert not ordinary_source["ok"] and "user" in ordinary_source["error"]
    sender_missing = request_server(first, "computer/sign_in_done", session=sid, ask=ask_id)
    assert not sender_missing["ok"] and "come from the user" in sender_missing["error"]

    assert first.runtime.stop()
    assert all(process.poll() is not None for process in simulated_chrome.children)
    after = ScriptedModel([{"content": "The private input ended."}])
    restarted = computer_server({"sign-in": after}, **options)
    restarted.runtime.start()
    assert restarted.runtime.wait(timeout=4)
    assert restarted.runtime.store.open_ask(sid)["id"] == ask_id
    assert_paused(restarted, sid, request_server)
    assert restarted.runtime.services["computer_use"].pool.is_display_reserved() == (surface in ("browser", "live"))
    assert barrier.is_file()
    assert after.calls == []

    receipt = request_server(restarted, "computer/sign_in_done", session=sid, ask=ask_id,
                             source="cli", cancel=cancelled)
    assert receipt == {"ok": True, "completed": not cancelled}
    assert restarted.runtime.wait(timeout=4)
    assert request_server(restarted, "computer/status", session=sid)["paused"] == []
    assert not barrier.exists()
    assert not restarted.runtime.services["computer_use"].pool.is_display_reserved()
    retry = request_server(restarted, "computer/sign_in_done", session=sid, ask=ask_id,
                           source="cli", cancel=not cancelled)
    assert retry == receipt
    assert restarted.runtime.store.open_ask(sid) is None
    assert len(after.calls) == 1
    text = "Private sign-in cancelled." if cancelled else "Private sign-in completed."
    rows = restarted.runtime.store.query("SELECT id, payload FROM inbox WHERE session = ?", sid)
    reply, = [json.loads(row["payload"]) for row in rows if row["id"] == "computer-sign-in-" + ask_id]
    assert reply["text"] == text
    assert reply["choice"] == ("cancel" if cancelled else "done")
    assert reply["reply_kind"] == "sign_in" and reply["sign_in_completed"] is not cancelled
    records = restarted.runtime.log(sid).records()
    answers = [row.entry for row in records if entries.has(row.entry, "answer")]
    assert len(answers) == 1 and answers[0].get("text") == text
    outcomes = [row.entry.get("result") for row in records
                if entries.has(row.entry, "tool_result") and row.entry.get("tool") == tool]
    assert outcomes[-1] == text
    assert "Agent input while paused" not in repr(records)
    assert not restarted.runtime.services["attachments"].list({"session": sid})["attachments"]
    assert all("Page.captureScreenshot" not in connection.calls
               and not any(call.startswith("Input.") for call in connection.calls)
               for connection in simulated_chrome.connections)
    if tool == "browser":
        session = restarted.runtime.harness(sid)
        snapshot = tools.run("browser", {"action": "snapshot"}, session.tool_context)
        assert snapshot.fields["url"] == url
        assert "--remote-debugging-pipe" in simulated_chrome.children[-1].argv


@pytest.mark.parametrize("surface", ["browser", "live"])
def test_startup_cancels_contended_sign_in_while_another_home_owns_the_display(
    computer_server, request_server, simulated_chrome, tmp_path, monkeypatch, surface,
):
    call = (
        ("browser", {"action": "pause_for_sign_in"})
        if surface == "browser"
        else ("desktop", {"action": "pause_for_sign_in", "surface": "live"})
    )
    before = ScriptedModel([{"tools": [call]}])
    options = {"computer_browser_factory": simulated_chrome.browser}
    first = computer_server({"private": before}, **options)
    first.runtime.start()
    ack = request_server(first, "session/send", text="private", mode="full", network="on", source="cli")
    assert ack["ok"], ack
    sid = ack["session"]
    assert first.runtime.wait(timeout=4)
    assert first.runtime.store.open_ask(sid) is not None
    first_pool = first.runtime.services["computer_use"].pool
    barrier = first_pool.pause_path(sid)
    assert first.runtime.stop()

    stale_window = subprocess.Popen(
        [sys.executable, "-B", "-c", "import time; time.sleep(30)",
         f"--user-data-dir={first_pool.profile(sid)}"], cwd=tmp_path,
    )
    try:
        saved = json.loads(barrier.read_text())
        home_paths.write_whole(barrier, json.dumps({**saved, "visible_pid": stale_window.pid}), mode=0o600)
        with sign_in_child(tmp_path, monkeypatch) as (child, child_barrier):
            child.stdin.write(b"\n")
            child.stdin.flush()
            wait_for(child, child_barrier.is_file, "Child's sign-in pause", timeout_seconds=4)
            restarted = computer_server({"private": ScriptedModel([])}, **options)
            pool = restarted.runtime.services["computer_use"].pool
            restarted.runtime.start()
            assert restarted.runtime.wait(timeout=4)
            assert stale_window.wait(timeout=2) < 0
            assert not barrier.exists()
            assert not pool.is_paused(sid)
            assert pool.sign_in_lease is None and sid not in pool.display_pauses
            assert restarted.runtime.store.open_ask(sid) is None
            assert pool.is_display_reserved() and child.poll() is None
            marker = pool.display_lock.directory / pool.display_lock.signin_name
            assert marker.read_text() == f"{child.pid}\n"
            with pytest.raises(ValueError, match=PAUSED):
                with pool.operation("live-after-cancel", live=True):
                    pytest.fail("The other home still owns the display.")
    finally:
        stop_process(stale_window)


def test_contended_startup_cleanup_error_cancels_ask_and_blocks_live_display(
    computer_server, request_server, simulated_chrome, tmp_path, monkeypatch,
):
    before = ScriptedModel([{"tools": [("browser", {"action": "pause_for_sign_in"})]}])
    options = {"computer_browser_factory": simulated_chrome.browser}
    first = computer_server({"private": before}, **options)
    first.runtime.start()
    ack = request_server(first, "session/send", text="private", mode="full", network="on", source="cli")
    assert ack["ok"], ack
    sid = ack["session"]
    assert first.runtime.wait(timeout=4)
    first_pool = first.runtime.services["computer_use"].pool
    barrier_path = first_pool.pause_path(sid)
    assert first.runtime.stop()

    stale_window = subprocess.Popen(
        [sys.executable, "-B", "-c", "import time; time.sleep(30)",
         f"--user-data-dir={first_pool.profile(sid)}"], cwd=tmp_path,
    )
    try:
        saved = json.loads(barrier_path.read_text())
        barrier = SignInPause(saved["surface"], saved["url"], stale_window.pid)
        home_paths.write_whole(barrier_path, json.dumps(asdict(barrier)), mode=0o600)
        real_read_bytes = Path.read_bytes

        def deny_cmdline(self):
            if self == Path(f"/proc/{stale_window.pid}/cmdline"):
                raise PermissionError("proc unreadable")
            return real_read_bytes(self)

        with sign_in_child(tmp_path, monkeypatch) as (child, child_barrier):
            child.stdin.write(b"\n")
            child.stdin.flush()
            wait_for(child, child_barrier.is_file, "Child's sign-in pause", timeout_seconds=4)
            restarted = computer_server({"private": ScriptedModel([])}, **options)
            pool = restarted.runtime.services["computer_use"].pool
            with monkeypatch.context() as denied:
                denied.setattr(Path, "read_bytes", deny_cmdline)
                restarted.runtime.start()
                assert restarted.runtime.wait(timeout=4)
        assert restarted.runtime.store.open_ask(sid) is None
        assert barrier_path.exists()
        assert pool.has_cleanup_block() and pool.is_display_reserved()
        with pytest.raises(ValueError, match=PAUSED):
            with pool.operation("live-blocked", live=True):
                pytest.fail("A stale unclosed sign-in window must block live access.")
        with pytest.raises(DisplayReserved):
            pool.begin_sign_in_pause("other", surface="live", url=None, instructions=None,
                                     limits=assembly.DEFAULT_LIMITS, mode="full", network="on")
        probe = (
            "import json, sys; "
            "from operating_system.display_lock import DisplayLock, DisplayReserved, PAUSED; "
            "lock = DisplayLock({}, lock_dir=sys.argv[1]); "
            "out = {'reserved': lock.is_reserved(), 'live': 'ok', 'sign_in': 'ok'}; "
            "\ntry:\n"
            "    with lock.live_operation(): pass\n"
            "except ValueError as err: out['live'] = str(err)\n"
            "try:\n"
            "    lease = lock.acquire_sign_in()\n"
            "    lock.release_sign_in(lease)\n"
            "except DisplayReserved: out['sign_in'] = 'reserved'\n"
            "print(json.dumps(out))"
        )
        env = {**os.environ, "PYTHONPATH": str(Path(controller.__file__).resolve().parents[2])}
        blocked = json.loads(subprocess.check_output(
            [sys.executable, "-B", "-c", probe, str(pool.display_lock.directory)],
            cwd=tmp_path, env=env, text=True,
        ))
        assert blocked == {"reserved": True, "live": PAUSED, "sign_in": "reserved"}
        cleanup_lock = pool.display_lock.directory / pool.display_lock.cleanup_name
        assert cleanup_lock.exists()
        pool.discard_barrier(sid, barrier)
        assert stale_window.wait(timeout=2) < 0
        assert not barrier_path.exists()
        assert cleanup_lock.exists()
        assert not pool.has_cleanup_block() and not pool.is_display_reserved()
        cleared = json.loads(subprocess.check_output(
            [sys.executable, "-B", "-c", probe, str(pool.display_lock.directory)],
            cwd=tmp_path, env=env, text=True,
        ))
        assert cleared == {"reserved": False, "live": "ok", "sign_in": "ok"}
        restarted.runtime.stop()
    finally:
        stop_process(stale_window)


def test_headless_sign_in_parks_and_completes_without_a_visible_process(
    computer_server, request_server, simulated_chrome, monkeypatch,
):
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    model = ScriptedModel([
        {"tools": [("browser", {"action": "pause_for_sign_in", "url": "http://127.0.0.1/"})]},
        {"content": "Done."},
    ])
    server = computer_server({"headless": model}, computer_browser_factory=simulated_chrome.browser)
    server.runtime.start()
    ack = request_server(server, "session/send", text="headless", mode="full", network="on", source="cli")
    assert ack["ok"], ack
    assert server.runtime.wait(timeout=4)
    sid = ack["session"]
    ask = server.runtime.store.open_ask(sid)
    assert "No desktop display is available" in ask["why"]
    assert str(server.runtime.services["computer_use"].pool.profile(sid)) in ask["why"]
    assert simulated_chrome.children == []
    assert request_server(server, "computer/sign_in_done", session=sid, ask=ask["id"],
                          source="cli", cancel=True) == {"ok": True, "completed": False}
    assert server.runtime.wait(timeout=4)


@pytest.mark.parametrize("cancelled", [False, True])
def test_completion_closes_visible_browser_before_admitting_the_receipt(
    computer_server, request_server, simulated_chrome, monkeypatch, cancelled,
):
    monkeypatch.setenv("WAYLAND_DISPLAY", "injected")
    model = ScriptedModel([
        {"tools": [("browser", {"action": "pause_for_sign_in", "url": "http://127.0.0.1/"})]},
        {"content": "Done."},
    ])
    server = computer_server({"visible": model}, computer_browser_factory=simulated_chrome.browser)
    runtime = server.runtime
    runtime.start()
    ack = request_server(server, "session/send", text="visible", mode="full", network="on", source="cli")
    assert ack["ok"], ack
    sid = ack["session"]
    assert runtime.wait(timeout=4)
    ask = runtime.store.open_ask(sid)
    private, = simulated_chrome.children
    assert private.poll() is None
    assert not runtime.close_if_idle()
    browser = runtime.services["computer_use"].pool.sessions[sid].browser
    assert browser.visible_session_snapshot is None
    close_visible = Mock(wraps=browser.close_visible)
    monkeypatch.setattr(browser, "close_visible", close_visible)
    admit = runtime.admit

    def checked_admission(*args, **kwargs):
        assert private.poll() is not None
        assert runtime.services["computer_use"].pool.is_paused(sid)
        return admit(*args, **kwargs)

    monkeypatch.setattr(runtime, "admit", checked_admission)
    assert request_server(server, "computer/sign_in_done", session=sid, ask=ask["id"],
                          source="cli", cancel=cancelled) == {
        "ok": True, "completed": not cancelled,
    }
    assert runtime.wait(timeout=4)
    close_visible.assert_called_once_with(preserve_session=not cancelled)


@pytest.mark.parametrize("surface", ["browser", "live"])
def test_physical_sign_in_drains_live_operations_and_blocks_every_session(tmp_path, simulated_chrome,
                                                                  monkeypatch, surface):
    monkeypatch.setenv("DISPLAY", ":injected")
    entered, release = threading.Event(), threading.Event()
    live = Mock()

    def list_windows():
        entered.set()
        assert release.wait(4)
        return []

    live.list_windows.side_effect = list_windows
    pool = ComputerUse(tmp_path / "computer", browser_factory=simulated_chrome.browser,
                       desktop_factory=lambda *_: live, lock_dir=tmp_path / "display-locks")
    limits = assembly.DEFAULT_LIMITS
    launch = simulated_chrome.launch

    def guarded_launch(argv, **options):
        pause = json.loads(pool.pause_path("sign-in").read_text())
        assert pause["visible_pid"] is None
        assert release.is_set()
        return launch(argv, **options)

    monkeypatch.setattr(simulated_chrome, "launch", guarded_launch)

    def desktop(sid, mode, args):
        return pool.desktop_action(sid, {"surface": "live", **args}, limits=limits,
                                   mode=mode, network="on", sandbox=None, outside=None, attachments=None)

    try:
        with ThreadPoolExecutor(max_workers=2) as workers:
            capture = workers.submit(desktop, "already-running", "full", {"action": "list_windows"})
            try:
                assert entered.wait(2)
                paused = workers.submit(
                    pool.begin_sign_in_pause, "sign-in", surface=surface, url=None, instructions=None,
                    limits=limits, network="on", mode="full",
                )
                wait_for(None, pool.is_display_reserved, "The display reservation", timeout_seconds=2)
                assert not paused.done() and not simulated_chrome.children
                for sid, mode in (("already-running", "full"), ("another", "workspace"), ("sign-in", "full")):
                    context = {"computer_use": pool, "computer_session": sid, "mode": mode, "network": "on"}
                    for action in ("list_windows", "focus_window", "capture", "click", "type", "press"):
                        args = {"surface": "live", "action": action}
                        call = SimpleNamespace(name="desktop", args=args,
                                               turn=SimpleNamespace(session=SimpleNamespace(tool_context=context)))
                        assert ComputerUseHook().before_tool(call).reason == PAUSED
                        with pytest.raises(ValueError, match=PAUSED):
                            desktop(sid, mode, args)
            finally:
                release.set()
            assert capture.result(timeout=2).fields["windows"] == ()
            paused.result(timeout=2)
        with pytest.raises(ValueError, match=PAUSED):
            desktop("other", "full", {"action": "list_windows"})
        if surface == "browser":
            pool.discard_pause("sign-in")
        else:
            pool.delete("sign-in")
        assert not pool.pause_path("sign-in").exists()
        assert not pool.is_display_reserved()
        assert desktop("other", "full", {"action": "list_windows"}).fields["windows"] == ()
    finally:
        pool.shutdown()


@pytest.mark.parametrize("surface", ["browser", "live"])
def test_second_physical_sign_in_waits_for_the_owner_to_clear(tmp_path, simulated_chrome, monkeypatch, surface):
    monkeypatch.setenv("DISPLAY", ":injected")
    pool = ComputerUse(tmp_path / "computer", browser_factory=simulated_chrome.browser,
                       lock_dir=tmp_path / "display-locks")
    options = {"url": None, "instructions": None, "limits": assembly.DEFAULT_LIMITS,
               "mode": "full", "network": "on"}
    try:
        pool.begin_sign_in_pause("owner", surface="browser", **options)
        private, = simulated_chrome.children
        assert private.poll() is None
        for window_closed in (False, True):
            if window_closed:
                with pool.operation("owner", create=False) as session:
                    pool.close_sign_in_window("owner", session)
                assert private.poll() is not None
            with pytest.raises(ValueError, match=r"^Another session already has a private sign-in window open\.$"):
                pool.begin_sign_in_pause("other", surface=surface, **options)
            assert not pool.is_paused("other") and not pool.pause_path("other").exists()
            assert simulated_chrome.children == [private]
        pool.clear_pause("owner")
        pool.begin_sign_in_pause("other", surface=surface, **options)
        assert pool.is_paused("other") and pool.is_display_reserved()
    finally:
        pool.shutdown()


def test_refused_sign_in_restores_idle_deadlines_for_both_workers(tmp_path, simulated_chrome):
    desktop = Mock()
    desktop.list_windows.return_value = []
    pool = ComputerUse(tmp_path / "computer", browser_factory=simulated_chrome.browser,
                       desktop_factory=lambda *_: desktop, lock_dir=tmp_path / "display-locks")
    options = {"limits": assembly.DEFAULT_LIMITS, "mode": "workspace", "network": "on"}
    try:
        pool.desktop_action("expired", {"action": "list_windows"}, sandbox=None, outside=None,
                            attachments=None, **options)
        pool.browser_action("expired", {"action": "open", "url": "http://127.0.0.1/"}, attachments=None, **options)
        session = pool.sessions["expired"]
        saved_deadlines = session.expires_at.copy()
        with pytest.raises(ValueError, match="Network is off"):
            pool.begin_sign_in_pause("expired", surface="browser", url=None, instructions=None,
                                     **{**options, "network": "off"})
        assert not pool.is_paused("expired") and not pool.is_display_reserved()
        assert session.browser.process.poll() is None and not session.browser.cdp.closed
        assert session.expires_at.keys() == {"browser", "virtual"}
        for surface, deadline in saved_deadlines.items():
            assert session.expires_at[surface] >= deadline
    finally:
        pool.shutdown()


def test_desktop_pause_closes_cdp_and_suspends_idle_reap(tmp_path, simulated_chrome):
    desktop = Mock()
    desktop.list_windows.return_value = []
    pool = ComputerUse(tmp_path / "computer", browser_factory=simulated_chrome.browser,
                       desktop_factory=lambda *_: desktop, lock_dir=tmp_path / "display-locks")
    limits = assembly.DEFAULT_LIMITS
    try:
        pool.desktop_action("idle", {"action": "list_windows"}, limits=limits, mode="full", network="on",
                            sandbox=None, outside=None, attachments=None)
        pool.browser_action("idle", {"action": "snapshot"}, limits=limits, mode="full", network="on",
                            attachments=None)
        session = pool.sessions["idle"]
        assert session.expires_at.keys() == {"browser", "virtual"}
        pool.begin_sign_in_pause("idle", surface="live", url=None, instructions=None,
                                 limits=limits, mode="full", network="on")
        assert session.expires_at == {}
        assert simulated_chrome.children[0].poll() is not None
        assert simulated_chrome.connections[0].closed
        desktop.close.assert_not_called()
        pool.clear_pause("idle")
        assert session.expires_at.keys() == {"virtual"}
        assert session.expires_at["virtual"] > time.monotonic()
    finally:
        pool.shutdown()


def test_startup_reaps_only_orphaned_visible_pid_with_the_exact_profile(computer_server, tmp_path):
    server = computer_server({})
    pool = server.runtime.services["computer_use"].pool
    children = []
    try:
        for sid, suffix in (("orphan", ""), ("reused", "-different")):
            profile = str(pool.profile(sid)) + suffix
            child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)",
                                      f"--user-data-dir={profile}"], cwd=tmp_path)
            children.append(child)
            pause = {"surface": "browser", "url": "about:blank", "visible_pid": child.pid}
            home_paths.write_whole(pool.pause_path(sid), json.dumps(pause), mode=0o600)
        server.runtime.start()
        assert children[0].wait(timeout=2) < 0
        assert children[1].poll() is None
        assert list(pool.persisted_pauses()) == []
        assert not pool.is_display_reserved()
    finally:
        for child in children:
            stop_process(child)


@pytest.mark.parametrize("cancel", [False, True])
def test_committed_private_reply_dispatches_to_its_owner_after_restart(
    computer_server, request_server, simulated_chrome, monkeypatch, cancel,
):
    consent = Mock(side_effect=AssertionError("A private receipt reached the consent model."))
    options = {"make_consent": consent, "computer_browser_factory": simulated_chrome.browser}
    before = ScriptedModel([{"tools": [("desktop", {"action": "pause_for_sign_in", "surface": "live"})]}])
    first = computer_server({"private": before}, **options)
    runtime = first.runtime
    runtime.start()
    ack = request_server(first, "session/send", text="private", mode="full", network="on", source="cli")
    assert ack["ok"], ack
    sid = ack["session"]
    assert runtime.wait(timeout=4)
    ask = runtime.store.open_ask(sid)
    with monkeypatch.context() as cut:
        # Leave the committed receipt in the inbox with its original ask still open.
        cut.setattr(runtime, "dispatch", Mock())
        assert request_server(first, "computer/sign_in_done", session=sid, ask=ask["id"],
                              source="cli", cancel=cancel) == {"ok": True, "completed": not cancel}
    assert runtime.services["computer_use"].pool.is_display_reserved()
    assert runtime.stop()

    resumed = ScriptedModel([{"content": "Resumed."}])
    recovered = computer_server({"private": resumed}, **options).runtime
    computer = recovered.services["computer_use"]
    reply = computer.reply

    def settle(*args, **kwargs):
        assert computer.pool.is_display_reserved()
        assert computer.pool.is_paused(sid)
        return reply(*args, **kwargs)

    observed = Mock(side_effect=settle)
    monkeypatch.setattr(computer, "reply", observed)
    recovered.start()
    assert recovered.wait(timeout=4)
    observed.assert_called_once()
    consent.assert_not_called()
    assert recovered.store.open_ask(sid) is None
    assert not computer.pool.is_display_reserved()
    assert not computer.pool.pause_path(sid).exists()
    answer, = [record.entry for record in recovered.log(sid).records() if entries.has(record.entry, "answer")]
    assert answer.get("choice") == ("cancel" if cancel else "done")
    assert len(resumed.calls) == 1


def test_preview_observes_existing_isolated_workers_without_starting_or_rearming(
    computer_server, request_server, simulated_chrome,
):
    from components.computer_use.framing import Bounds, RawCapture, png_bytes
    from PIL import Image

    server = computer_server({}, computer_browser_factory=simulated_chrome.browser)
    server.runtime.start()
    pool = server.runtime.services["computer_use"].pool

    def preview(source="web", surface="virtual", size=720):
        return request_server(server, "computer/preview", session="example",
                              source=source, surface=surface, size=size)

    assert preview()["frame"] is None and not pool.sessions
    with pool.operation("example") as session:
        virtual = session.desktops["virtual"] = Mock()
        live = session.desktops["live"] = Mock()
        virtual.capture_raw.return_value = RawCapture(
            png_bytes(Image.new("RGB", (1200, 600))), Bounds(0, 0, 1200, 600),
        )
        assert preview()["frame"] is None
        assert not virtual.capture_raw.called
    for invalid in ({"source": "mcp"}, {"surface": "live"}, {"size": 1000000}):
        assert not preview(**invalid)["ok"]
    assert not live.capture_raw.called and not virtual.capture_raw.called
    assert preview()["frame"]["width"] == 720
    assert preview(size=1600)["frame"]["width"] == 1200
    assert not live.capture_raw.called and not session.frames and not session.expires_at
    assert not simulated_chrome.children
