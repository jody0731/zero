"""Process flags, inactive cost, capability reporting and model-copy parity."""

import ast
import json
import re
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import assembly
import doctor
from components.computer_use import controller, service
from components.computer_use.controller import ComputerUse
from operating_system.computer_processes import wait_for
from components.sandbox import check
from core import entries, tools
from dev.evalkit.scripted import ScriptedModel
from dev.tests.computer_use.support import computer_server, request_server, simulated_chrome

SRC = Path(__file__).resolve().parents[3]
COMPONENT = SRC / "components" / "computer_use"


def test_child_processes_keep_the_vfork_fast_path():
    blocked = {"preexec_fn", "start_new_session", "process_group", "user", "group",
               "extra_groups", "umask"}
    seen = []
    host = SRC / "operating_system" / "linux"
    paths = [*sorted(COMPONENT.glob("*.py")), host / "desktop.py", host / "x11.py",
             host / "processes.py", host.parent / "browser.py", Path(__file__).with_name("test_sign_in_pause.py")]
    for path in paths:
        for node in ast.walk(ast.parse(path.read_text())):
            if not isinstance(node, ast.Call):
                continue
            function = ast.unparse(node.func)
            if function not in ("subprocess.Popen", "subprocess.run", "self.launcher"):
                continue
            seen.append((path.name, function))
            assert not {keyword.arg for keyword in node.keywords} & blocked, (path, node.lineno)
            assert all(keyword.arg is not None for keyword in node.keywords), (path, node.lineno)
    assert ("browser.py", "self.launcher") in seen
    assert ("desktop.py", "self.launcher") in seen
    assert ("x11.py", "subprocess.run") in seen
    assert ("test_sign_in_pause.py", "subprocess.Popen") in seen


def test_inactive_text_and_file_turns_make_no_computer_calls(
    computer_server, request_server, simulated_chrome, monkeypatch, tmp_path,
):
    models = {
        "plain": ScriptedModel([
            {"tools": [("read_file", {"path": "note.txt"})]},
            {"content": "Read the note."},
        ]),
        "positive": ScriptedModel([
            {"tools": [("browser", {"action": "open", "url": "http://127.0.0.1/"})]},
            {"content": "Browser started."},
        ]),
    }
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "note.txt").write_text("A real fixture file.")
    desktop_starts = []

    def desktop_factory(*args):
        desktop_starts.append(args)
        pytest.fail("The inactive proof started a desktop.")

    server = computer_server(models, computer_browser_factory=simulated_chrome.browser,
                             computer_desktop_factory=desktop_factory)
    runtime = server.runtime
    runtime.start()
    pool = runtime.services["computer_use"].pool
    assert pool.reaper is None and not pool.sessions
    sql, filesystem = [], []
    query, mkdir, stat = runtime.store.query, Path.mkdir, Path.stat

    def record_query(*args, **kwargs):
        caller = sys._getframe(1)
        if "/components/computer_use/" in caller.f_code.co_filename:
            sql.append(args[0])
        return query(*args, **kwargs)

    def record_mkdir(folder, *args, **kwargs):
        if folder.is_relative_to(runtime.paths.state / "computer_use"):
            filesystem.append(folder)
        return mkdir(folder, *args, **kwargs)

    def record_stat(path, *args, **kwargs):
        if path.is_relative_to(runtime.paths.state / "computer_use"):
            filesystem.append(path)
        return stat(path, *args, **kwargs)

    monkeypatch.setattr(runtime.store, "query", record_query)
    monkeypatch.setattr(Path, "mkdir", record_mkdir)
    monkeypatch.setattr(Path, "stat", record_stat)
    started = time.monotonic()
    ack = request_server(server, "session/send", text="plain", mode="full", network="on", source="cli")
    assert ack["ok"], ack
    assert runtime.wait(timeout=3)
    assert time.monotonic() - started < 1
    result, = [row.entry for row in runtime.log(ack["session"]).records()
               if entries.has(row.entry, "tool_result")]
    assert "A real fixture file" in result.get("result")
    assert filesystem == sql == desktop_starts == simulated_chrome.children == []
    assert pool.reaper is None and not pool.sessions

    ack = request_server(server, "session/send", text="positive", mode="full", network="on", source="cli")
    assert ack["ok"], ack
    assert runtime.wait(timeout=3)
    assert len(simulated_chrome.children) == 1
    assert filesystem
    assert pool.reaper is not None
    status = request_server(server, "computer/status", session=ack["session"])
    assert status["sessions"][0]["browser"]
    assert request_server(server, "computer/close", session=ack["session"], surface="browser")["closed"] == [
        ack["session"],
    ]
    assert simulated_chrome.children[0].poll() is not None


def test_idle_reaper_closes_workers_and_keeps_the_browser_profile(tmp_path, simulated_chrome):
    pool = ComputerUse(tmp_path / "computer", browser_factory=simulated_chrome.browser)
    try:
        pool.browser_action("idle", {"action": "snapshot"}, limits=assembly.DEFAULT_LIMITS,
                            network="on", mode="full", attachments=None)
        child, = simulated_chrome.children
        assert child.poll() is None
        with pool.operation("idle", create=False) as session:
            session.expires_at["browser"] = time.monotonic() - 1
        pool.wake.set()
        wait_for(None, lambda: child.poll() is not None, "The browser idle timer", timeout_seconds=2)
        assert pool.profile("idle").is_dir()
        assert pool.status("idle") == ([], [])
    finally:
        reaper = pool.reaper
        pool.shutdown()
    assert pool.reaper is None and not reaper.is_alive()


@pytest.mark.parametrize("order", [("retry", "other"), ("other", "retry")])
def test_idle_reaper_retries_a_failed_teardown_and_keeps_reaping(
    tmp_path, simulated_chrome, monkeypatch, order,
):
    clock = SimpleNamespace(now=100)
    monkeypatch.setattr(controller, "time", SimpleNamespace(monotonic=lambda: clock.now))
    pool = ComputerUse(tmp_path / "computer", browser_factory=simulated_chrome.browser)
    options = {"limits": assembly.DEFAULT_LIMITS, "network": "on", "mode": "full", "attachments": None}
    try:
        for sid in order:
            pool.browser_action(sid, {"action": "snapshot"}, **options)
        retry, other = (pool.sessions[sid] for sid in ("retry", "other"))
        children = dict(zip(order, simulated_chrome.children, strict=True))
        retry_process, other_process = children["retry"], children["other"]
        first_attempt = threading.Event()
        other_closed, retried = threading.Event(), threading.Event()
        first_close, other_close = retry.browser.close, other.browser.close
        attempts = []

        def close_retry_browser():
            attempts.append(clock.now)
            if len(attempts) == 1:
                first_attempt.set()
                raise TimeoutError("The worker is still exiting.")
            first_close()
            retried.set()

        def close_other_browser():
            other_close()
            other_closed.set()

        monkeypatch.setattr(retry.browser, "close", close_retry_browser)
        monkeypatch.setattr(other.browser, "close", close_other_browser)
        with pool.lock:
            reaper = pool.reaper
            retry.expires_at["browser"] = other.expires_at["browser"] = clock.now
        pool.wake.set()
        assert other_closed.wait(2)
        assert pool.reaper is reaper and reaper.is_alive()
        assert other_process.poll() is not None and retry_process.poll() is None
        # Each session has a separate reservation. One can finish before
        # the other even starts when the prior sweep is still in flight.
        assert first_attempt.wait(2)
        with pool.operation("retry", create=False) as session:
            assert session is retry
            assert retry.expires_at["browser"] == clock.now + controller.REAP_RETRY_SECONDS
        clock.now += controller.REAP_RETRY_SECONDS
        pool.wake.set()
        assert retried.wait(2)
        assert retry_process.poll() is not None
        assert attempts == [100, clock.now]
    finally:
        pool.shutdown()
    assert pool.reaper is None


@pytest.mark.parametrize(("switch", "browser_stops"), [
    ({"network": "off"}, True), ({"mode": "workspace"}, False),
])
def test_session_downgrade_retires_workers_before_the_next_model_call(
    computer_server, request_server, simulated_chrome, monkeypatch, switch, browser_stops,
):
    model = ScriptedModel([
        {"tools": [("browser", {"action": "snapshot"}),
                   ("desktop", {"action": "launch", "command": "test-app"})]},
        {"content": "Workers started."}, {"content": "A text-only turn."},
    ])
    desktop = Mock()
    desktop.launch.return_value = 123
    server = computer_server({"workers": model}, computer_browser_factory=simulated_chrome.browser,
                             computer_desktop_factory=lambda *_: desktop)
    runtime = server.runtime
    runtime.start()
    ack = request_server(server, "session/send", text="workers", mode="full", network="on", source="cli")
    assert ack["ok"], ack
    sid = ack["session"]
    assert runtime.wait(timeout=4)
    child, = simulated_chrome.children
    assert child.poll() is None
    desktop.launch.assert_called_once()
    desktop.close.assert_not_called()
    take = model.take

    def model_after_reconcile(api, name, shown, options, kind, stream):
        assert (child.poll() is not None) == browser_stops
        desktop.close.assert_called_once()
        if options.get("tool_choice") == "none":
            return kind({"content": "Workers started in the prior turn."}, 0, name)
        return take(api, name, shown, options, kind, stream)

    observed = Mock(side_effect=model_after_reconcile)
    monkeypatch.setattr(model, "take", observed)
    assert request_server(server, "session/set", session=sid, **switch)["ok"]
    assert request_server(server, "session/send", session=sid, text="Continue in text", source="cli")["ok"]
    assert runtime.wait(timeout=4)
    observed.assert_called()
    assert model.done
    turn_end = runtime.log(sid).records()[-1].entry
    assert turn_end.get("answer") == "A text-only turn."


def test_status_reports_computer_backends_and_health_stays_host_only(monkeypatch):
    monkeypatch.setattr(check, "check_sandbox", lambda: None)
    backends = {
        "browser": "/test/chromium", "virtual": ["kwin_wayland", "Xvfb"],
        "live_capture": "spectacle", "live_input": None,
    }
    monkeypatch.setattr(service, "backends", lambda: backends)
    computer = service.ComputerUseService()
    computer.pool = Mock()
    computer.pool.status.return_value = ([], [])
    view = Mock(verify=True)
    computer.status_rows(view)
    view.add.assert_any_call("browser", "Browser", "chromium", "advanced", "computer", live=True)
    view.add.assert_any_call("desktop", "Desktop", "Virtual desktop", "advanced", "computer", live=True)
    assert computer.status({})["backends"] == backends
    lines = []
    assert doctor.main(lines.append) == 0
    assert all("chromium" not in line and "spectacle" not in line for line in lines)


@pytest.mark.parametrize("name", ["browser", "desktop"])
def test_model_tool_arguments_match_the_pinned_contract(name, lab_dir):
    spec = (lab_dir / "plan" / "topics" / "7.13.md").read_text()
    start = f"### Verbatim `{name}` Tool Description & Parameters (Pinned)"
    section = spec.split(start, 1)[1].split("\n### ", 1)[0].split("\n## ", 1)[0]
    arguments = re.findall(r'^  - `(\w+)` \(`?(\w+(?:\[\w+\])?)`?, (optional|required)\): `(.*)`$',
                           section, re.M)
    # 7.20.2 retires the host grant in the earlier browser contract.
    if name == "browser":
        arguments = [row for row in arguments if row[0] != "local_network"]
    function = tools.TOOLS[name]["schema"]["function"]
    assert function["name"] == name
    parameters = function["parameters"]
    properties = parameters["properties"]
    assert list(properties) == [argument for argument, _, _, _ in arguments]
    assert parameters["required"] == [argument for argument, _, required, _ in arguments if required == "required"]
    for argument, kind, _, description in arguments:
        schema = properties[argument]
        if kind == "array[integer]":
            size = 4 if argument == "region" else 2
            assert schema["type"] == "array" and schema["items"] == {"type": "integer"}
            assert schema["minItems"] == schema["maxItems"] == size
        else:
            assert schema["type"] == kind
        if argument == "action":
            assert schema["enum"] == re.findall(r"\w+", description.replace(" or ", " "))
        assert schema["description"].strip()
    assert properties["scope"]["enum"] == (
        ["viewport", "element", "region", "full_page"] if name == "browser"
        else ["window", "screen", "region", "all_displays"]
    )
    if name == "desktop":
        assert properties["surface"]["enum"] == ["virtual", "live"]
    assert "local_network" not in properties


@pytest.mark.parametrize("args", [
    {"action": "pause_for_sign_in"},
    {"action": "pause_for_sign_in", "surface": "virtual"},
])
def test_virtual_sign_in_fails_tool_validation(args):
    _, error = tools.check("desktop", json.dumps(args))
    assert controller.LIVE_SIGN_IN_REQUIRED in error
    assert tools.check("desktop", '{"action":"pause_for_sign_in","surface":"live"}')[1] is None


def test_computer_use_schemas_fit_the_session_budget(scripted):
    session, _ = scripted([], network="on")
    schemas = session.tool_schemas()
    computer_use = [schema for schema in schemas if schema["function"]["name"] in ("browser", "desktop")]
    assert len(computer_use) == 2
    # 7.21 requires a description on every property. Even empty strings
    # under those keys cost 3,288 bytes together with the original types.
    assert sum(len(json.dumps(schema)) for schema in computer_use) <= 5200
    structural = json.loads(json.dumps(computer_use))
    for schema in structural:
        for parameter in schema["function"]["parameters"]["properties"].values():
            assert parameter.pop("description").strip()
    assert sum(len(json.dumps(schema)) for schema in structural) <= 3200
    assert len(json.dumps(schemas)) <= 20000
