"""Real Chrome/CDP exercises and deterministic confinement checks."""

import json
import os
import sys
import threading
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import assembly
from paths import write_whole
from components.computer_use import browser as chrome, network
from operating_system.linux.desktop import VirtualDesktop
from components.computer_use.network import BrowserNetwork, NetworkError
from operating_system.computer_processes import wait_for
from core import entries, tools
from dev.evalkit.scripted import ScriptedModel
from dev.tests.computer_use.support import computer, computer_call, computer_server, request_server, simulated_chrome
from operating_system.linux.process_identity import direct_children_of

LOGIN_PAGE = """
<title>Local test page</title>
<style>body {margin:0} #main {padding:20px} #bottom {margin-top:1500px}</style>
<div id="main">
  <label>Email <input id="email" onkeydown="if(event.key==='Enter') statusText.textContent=this.value"></label>
  <button id="run" onclick="statusText.textContent='Check ran'">Run Check</button>
  <span id="statusText">No result</span>
</div>
<div id="many">BUTTONS</div>
<a id="next" href="/other">Next page</a>
<div id="bottom">Bottom of page</div>
"""


@pytest.fixture
def site():
    hits = []

    class Site(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append((self.headers.get("Host"), self.path))
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/private")
                self.end_headers()
                return
            if self.path == "/":
                page = LOGIN_PAGE.replace("BUTTONS", "".join(
                    f"<button>Item {number}</button>" for number in range(539)
                ))
            elif self.path == "/card.svg":
                page = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 200 100">'
                        '<text y="50">Preview ready</text><text visibility="hidden">Offstage</text></svg>')
            elif self.path == "/lan-page":
                page = '<title>Local resources</title><script src="/lan-script.js"></script>'
            elif self.path == "/lan-script.js":
                page = "window.localResourceLoaded = true;"
            elif self.path == "/sign-in" and sum(path == "/sign-in" for _, path in hits) == 1:
                page = "<script>sessionStorage.setItem('session', 'signed-in-fixture'); location.replace('/signed-in');</script>"
            elif self.path == "/signed-in":
                page = "<title>Signed in</title><p>Authenticated page</p><script>fetch('/sign-in-ready');</script>"
            else:
                page = "<title>Other page</title><button>Another target</button>"
            payload = page.encode()
            self.send_response(200)
            content_type = "text/javascript" if self.path.endswith(".js") else "text/html"
            if self.path.endswith(".svg"):
                content_type = "image/svg+xml"
            self.send_header("Content-Type", f"{content_type}; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Site)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.025}, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", hits
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def tool_results(runtime, sid):
    return [row.entry for row in runtime.log(sid).records() if entries.has(row.entry, "tool_result")]


def navigate(call, action, **args):
    answer = call("browser", action=action, **args)
    assert not answer.failed, answer.text
    return answer


def test_standalone_svg_opens_without_an_html_body(computer_call, site):
    url, _ = site
    opened = navigate(computer_call, "open", url=url + "/card.svg")
    assert "Preview ready" in opened.text and "Offstage" not in opened.text
    assert navigate(computer_call, "screenshot").entries


def test_real_chrome_dom_click_typing_keys_scroll_navigation_and_tabs(computer_call, computer, site):
    url, _ = site
    opened = navigate(computer_call, "open", url=url)
    assert not opened.entries
    assert opened.fields["element_count"] == 542
    assert len(opened.fields["elements"]) == 200
    assert "Showing 200 of 542 interactive elements" in opened.text
    assert '[2] button "Run Check"' in opened.text
    narrow = navigate(computer_call, "snapshot", selector="#main", snapshot_limit=1)
    assert narrow.fields["element_count"] == 2
    assert "Showing 1 of 2 interactive elements" in narrow.text
    stale = computer_call("browser", action="click", ref=2, snapshot_id=opened.fields["snapshot_id"])
    assert stale.failed and "stale" in stale.text
    latest = navigate(computer_call, "snapshot", selector="#main")
    clicked = navigate(computer_call, "click", ref=2, snapshot_id=latest.fields["snapshot_id"],
                       selector="#main")
    assert "Check ran" in clicked.text
    typed = navigate(computer_call, "type", ref=1, snapshot_id=clicked.fields["snapshot_id"],
                     text="sample@example.test", selector="#main")
    assert typed.fields["elements"][0]["value"] == "sample@example.test"
    pressed = navigate(computer_call, "press", key="Enter", selector="#statusText")
    assert pressed.fields["visible_text"] == "sample@example.test"
    navigate(computer_call, "scroll", direction="down", amount=600)
    frame = navigate(computer_call, "screenshot").fields["frame"]
    assert frame["origin_y"] > 0
    navigate(computer_call, "open", url=url + "/other")
    stale = computer_call("browser", action="click", ref=1, snapshot_id=typed.fields["snapshot_id"])
    assert stale.failed and "stale" in stale.text
    assert navigate(computer_call, "back").fields["title"] == "Local test page"
    assert len(navigate(computer_call, "tabs", tab_action="new").fields["tabs"]) == 2
    assert navigate(computer_call, "tabs", tab_action="switch", tab_index=1).fields["url"] == url + "/"
    assert len(navigate(computer_call, "tabs", tab_action="close", tab_index=2).fields["tabs"]) == 1
    process = computer.sessions["sample"].browser.process
    navigate(computer_call, "close")
    assert process.poll() is not None
    assert computer.profile("sample").stat().st_mode & 0o777 == 0o700


def test_real_chrome_explicit_capture_scopes_details_mapping_and_dedup(computer, computer_call, site):
    url, _ = site
    navigate(computer_call, "open", url=url)
    for scope, options in (
        ("viewport", {}), ("element", {"selector": "#main"}),
        ("region", {"region": [12, 34, 320, 180]}), ("full_page", {}),
    ):
        for detail, edge in (("low", 800), ("standard", 1440), ("high", None)):
            screenshot = navigate(computer_call, "screenshot", scope=scope, detail=detail, **options)
            assert len(screenshot.entries) == 1
            assert screenshot.entries[0].get("delivery") == "inline"
            assert screenshot.entries[0].get("media_type") == "image/png"
            frame = screenshot.fields["frame"]
            assert frame["scope"] == scope and frame["detail"] == detail
            native = max(frame["logical_width"], frame["logical_height"])
            assert max(frame["image_width"], frame["image_height"]) == (
                min(edge, native) if edge is not None else native
            )
            if scope == "region":
                assert (frame["origin_x"], frame["origin_y"]) == (12, 34)

    worker = computer.sessions["sample"]
    before = (worker.browser.capture, worker.deduplicator.digest, dict(worker.expires_at))
    preview = computer.preview("sample", "browser", 720)
    assert max(preview["width"], preview["height"]) == 720
    assert preview["jpeg"].startswith("/9j/")
    assert (worker.browser.capture, worker.deduplicator.digest, worker.expires_at) == before
    frames = [navigate(computer_call, "screenshot") for _ in range(4)]
    assert [bool(frame.entries) for frame in frames] == [True, False, False, True]
    assert "Screen unchanged since previous capture" in frames[1].text
    assert navigate(computer_call, "screenshot", fresh=True).entries
    snap = navigate(computer_call, "snapshot", selector="#run")
    button = navigate(computer_call, "screenshot", scope="element",
                      ref=1, snapshot_id=snap.fields["snapshot_id"]).fields["frame"]
    clicked = navigate(computer_call, "click", coordinate=[button["image_width"] // 2,
                                                         button["image_height"] // 2])
    assert "Check ran" in clicked.text


def test_real_visible_chrome_restores_post_sign_in_url_and_session_storage(tmp_path, monkeypatch, site):
    url, hits = site
    display = VirtualDesktop(1024, 768)
    profile = tmp_path / "browser"
    preferences = profile / "Default" / "Preferences"
    write_whole(preferences, json.dumps({"session": {"startup_urls": []}, "homepage": url + "/other"}))
    browser = chrome.Browser(profile)
    try:
        display.start()
        for name in ("DISPLAY", "XAUTHORITY", "WAYLAND_DISPLAY", "WAYLAND_SOCKET", "DBUS_SESSION_BUS_ADDRESS"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("DISPLAY", display.desktop_env["DISPLAY"])
        if authority := display.desktop_env.get("XAUTHORITY"):
            monkeypatch.setenv("XAUTHORITY", authority)
        monkeypatch.setenv("XDG_SESSION_TYPE", "x11")
        browser.configure("on", (1024, 768))
        launched = []

        def record_pid(pid):
            saved = json.loads(preferences.read_text())
            assert saved["session"] == {"startup_urls": [], "restore_on_startup": 1}
            assert saved["homepage"] == url + "/other"
            launched.append(pid)

        browser.open_visible(url + "/sign-in", record_pid=record_pid)
        assert launched == [browser.visible_process.pid]
        assert browser.visible_session_snapshot is not None
        wait_for(browser.visible_process, lambda: any(path == "/sign-in-ready" for _, path in hits),
                 "The visible sign-in page")
        assert browser.cdp is None
        browser.close_visible(preserve_session=True)
        assert any((profile / "Default" / "Sessions").glob("Session_*"))
        saved = json.loads(preferences.read_text())
        assert saved["session"]["restore_on_startup"] == 1

        browser.start(restore=True)
        assert browser.snapshot()["url"] == url + "/signed-in"
        assert browser.evaluate("sessionStorage.getItem('session')") == "signed-in-fixture"
        assert sum(path == "/sign-in" for _, path in hits) == 1
    finally:
        browser.close_visible()
        browser.close()
        display.close()


@pytest.mark.parametrize("flushed", ["before_done", "during_wait", "never", "cancelled"])
def test_close_visible_waits_for_a_session_write_only_on_done(tmp_path, monkeypatch, flushed):
    browser = chrome.Browser(tmp_path)
    folder = tmp_path / "Default" / "Sessions"
    write_whole(folder / "Session_old", b"a" * 128)
    browser.visible_process = process = Mock()
    process.poll.return_value = None
    browser.visible_session_snapshot = browser.session_snapshot()
    saved = folder / "Session_new"
    if flushed == "before_done":
        write_whole(saved, b"x" * 128)
    elapsed = 0.0

    def sleep(seconds):
        nonlocal elapsed
        elapsed += seconds
        if flushed == "during_wait":
            write_whole(saved, b"x" * (8 if elapsed < 0.1 else 128))

    monkeypatch.setattr(chrome, "time", SimpleNamespace(monotonic=lambda: elapsed, sleep=sleep))
    browser.close_visible(preserve_session=flushed != "cancelled")
    expected = {"before_done": 0, "during_wait": 0.1, "never": chrome.SESSION_FLUSH_SECONDS, "cancelled": 0}
    assert elapsed == pytest.approx(expected[flushed])
    process.terminate.assert_called_once()
    assert browser.visible_session_snapshot is None


def test_real_chrome_cdp_pipe_has_no_tcp_listener(computer, computer_call):
    navigate(computer_call, "snapshot")
    assert not (computer.profile("sample") / "DevToolsActivePort").exists()
    browser = computer.sessions["sample"].browser
    root = browser.process.pid
    args = Path(f"/proc/{root}/cmdline").read_bytes().split(b"\0")
    assert b"--remote-debugging-pipe" in args
    assert not any(arg.startswith(b"--remote-debugging-port") for arg in args)
    listening = {row.split()[9] for protocol in ("tcp", "tcp6")
                 for row in Path(f"/proc/{root}/net/{protocol}").read_text().splitlines()[1:]
                 if row.split()[3] == "0A"}
    listeners = {f"socket:[{inode}]" for inode in listening}
    pending, seen = [root], set()
    while pending:
        pid = pending.pop()
        if pid in seen:
            continue
        seen.add(pid)
        pending.extend(direct_children_of(pid))
        with suppress(FileNotFoundError):
            for fd in Path(f"/proc/{pid}/fd").iterdir():
                try:
                    assert os.readlink(fd) not in listeners, (pid, fd)
                except PermissionError:
                    # The browser's own sandbox makes some child processes non-dumpable.
                    assert pid != root


def test_chrome_pipe_launch_remaps_framing_fds(tmp_path, monkeypatch):
    executable = tmp_path / "pipe-browser"
    write_whole(executable, f"#!{sys.executable}\n" + r'''
import json
import os

with os.fdopen(3, "rb") as commands:
    frame = bytearray()
    while byte := commands.read(1):
        if byte != b"\0":
            frame.extend(byte)
            continue
        command = json.loads(frame)
        frame.clear()
        method = command["method"]
        result = {"Target.getTargets": {"targetInfos": [{
            "targetId": "page", "type": "page", "url": "about:blank",
        }]}, "Target.attachToTarget": {"sessionId": "page"}}.get(method, {})
        reply = json.dumps({"id": command["id"], "result": result}).encode() + b"\0"
        os.write(4, reply[:5])
        os.write(4, reply[5:])
        if method == "Browser.close":
            break
''', mode=0o700)
    monkeypatch.setattr(chrome, "executable", lambda: str(executable))
    browser = chrome.Browser(tmp_path / "profile")
    browser.configure("on", (1024, 768))
    try:
        browser.start()
        assert browser.page == "page"
        assert browser.command("Page.enable") == {}
    finally:
        browser.close()


@pytest.mark.parametrize("visible", ["first", "second", None])
def test_startup_prefers_the_visible_restored_page_and_closes_disallowed_tabs(
    tmp_path, monkeypatch, simulated_chrome, visible,
):
    profile = tmp_path / "profile"
    write_whole(profile / "Default" / "Sessions" / "Session_saved", b"")
    targets = {"local": "http://127.0.0.1/", "internal": "chrome://settings/",
               "first": "https://8.8.8.8/older-page", "second": "https://8.8.8.8/signed-in"}

    def command(method, params=None, **options):
        if method == "Target.getTargets":
            return {"targetInfos": [{"targetId": target, "type": "page", "url": url}
                                    for target, url in targets.items()]}
        if method == "Target.attachToTarget":
            return {"sessionId": params["targetId"]}
        if method == "Page.getFrameTree":
            return {"frameTree": {"frame": {"id": "main", "loaderId": "restored",
                                            "url": targets[options["session_id"]]}}}
        if method == "Page.createIsolatedWorld":
            return {"executionContextId": 1}
        if method == "Runtime.evaluate":
            if "document.readyState" in params["expression"]:
                return {"result": {"value": True}}
            assert "document.visibilityState" in params["expression"]
            assert "document.hasFocus()" in params["expression"]
            active = options["session_id"] == visible
            return {"result": {"value": [active, active]}}
        if method == "Target.closeTarget":
            del targets[params["targetId"]]
            return {"success": True}
        if method == "Browser.close":
            simulated_chrome.children[0].terminate()
        assert method != "Page.navigate"
        return {}

    def devtools(transport):
        transport.close()
        return Mock(command=command)

    browser = chrome.Browser(profile, launcher=simulated_chrome.launch, devtools_factory=devtools)
    browser.last_url = "https://8.8.8.8/sign-in"
    browser.configure("on", (1024, 768))
    try:
        browser.start(restore=True)
        assert browser.page == (visible or "second")
        assert list(targets) == ["local", "first", "second"]
        assert "about:blank" not in simulated_chrome.children[0].argv
    finally:
        browser.close()


def test_restore_waits_for_the_page_behind_the_advertised_tab(tmp_path, simulated_chrome):
    profile = tmp_path / "profile"
    write_whole(profile / "Default" / "Sessions" / "Session_saved", b"")
    page = "https://example.test/ready"
    frames = []

    def devtools(transport):
        driver = simulated_chrome.devtools(transport)
        driver.url = page
        send = driver.command

        def command(method, *args, **kwargs):
            reply = send(method, *args, **kwargs)
            if method == "Page.getFrameTree":
                frame = reply["frameTree"]["frame"]
                if not frames:
                    frame.update(url="about:blank", loaderId="uncommitted")
                frames.append(frame["url"])
            return reply

        driver.command = command
        return driver

    browser = chrome.Browser(profile, launcher=simulated_chrome.launch, devtools_factory=devtools)
    browser.configure("on", (1024, 768))
    try:
        browser.start(restore=True)
        assert frames == ["about:blank", page]
        assert "Page.navigate" not in browser.cdp.calls
    finally:
        browser.close()


def test_real_chrome_follows_local_redirect_on_host_network(computer, site):
    url, hits = site
    with computer.operation("redirect") as session:
        browser = computer.browser_for("redirect", session, assembly.DEFAULT_LIMITS, "on")
        browser.start(restore=False)
        browser.navigate(url.replace("127.0.0.1", "localhost") + "/redirect")
        assert any(path == "/redirect" for _, path in hits)
        assert any(path == "/private" for _, path in hits)


@pytest.mark.parametrize("mode", ["readOnly", "workspace", "full"])
@pytest.mark.parametrize("network", ["off", "on"])
def test_browser_access_never_needs_a_lan_grant(
    computer_server, request_server, simulated_chrome, mode, network,
):
    model = ScriptedModel([
        {"tools": [("browser", {"action": "open", "url": "http://127.0.0.1/"})]},
        {"content": "Done."},
    ])
    server = computer_server({"network": model}, computer_browser_factory=simulated_chrome.browser)
    server.runtime.start()
    ack = request_server(server, "session/send", text="network", mode=mode, network=network, source="cli")
    assert ack["ok"], ack
    assert server.runtime.wait(timeout=4)
    result, = tool_results(server.runtime, ack["session"])
    assert not server.runtime.store.open_ask(ack["session"])
    if network == "off":
        assert "Network is off in this session." in result.get("result")
        assert simulated_chrome.children == []
    else:
        assert result.get("ran") and not result.get("failed")
        assert simulated_chrome.connections[0].url == "http://127.0.0.1/"
        assert not any("proxy" in flag for flag in simulated_chrome.children[0].argv)
        assert "Fetch.enable" not in simulated_chrome.connections[0].calls


@pytest.mark.parametrize("tool, arguments", [
    ("desktop", {"action": "list_windows", "surface": "live"}),
])
def test_direct_computer_crossings_require_a_human(computer_server, request_server, tool, arguments, monkeypatch):
    from components.computer_use.controller import ComputerUse

    desktop = Mock(return_value=tools.Result("Window list"))
    monkeypatch.setattr(ComputerUse, "desktop_action", desktop)
    model = ScriptedModel([
        {"tools": [(tool, arguments)]},
        {"content": "Plan settled."},
    ])
    server = computer_server({"plan": model})
    runtime = server.runtime
    runtime.start()
    ack = request_server(server, "session/send", text="plan", mode="workspace", network="on", source="cli")
    assert ack["ok"], ack
    sid = ack["session"]
    assert runtime.wait(timeout=4)
    ask = runtime.store.open_ask(sid)
    assert ask["requires_user"]
    for source in ("mcp", "cli"):
        reply = request_server(server, "session/submit", session=sid, text="Approve", reply_to=ask["id"],
                               choice="yes", source=source)
        assert reply["ok"] == (source == "cli"), reply
    assert runtime.wait(timeout=4)
    result, = tool_results(runtime, sid)
    assert result.get("ran") and not result.get("failed")
    assert desktop.call_args_list[0].args == (sid, arguments)
    desktop.assert_called_once()


def test_readonly_browser_hooks_and_inline_server_attachment(computer_server, request_server, simulated_chrome):
    actions = [
        {"action": "open", "url": "http://127.0.0.1/"},
        {"action": "snapshot"}, {"action": "screenshot"}, {"action": "tabs"},
        {"action": "click", "coordinate": [1, 1]}, {"action": "type", "text": "Denied"},
        {"action": "press", "key": "Enter"}, {"action": "scroll"}, {"action": "back"},
        {"action": "tabs", "tab_action": "new"}, {"action": "close"},
    ]
    model = ScriptedModel([{"tools": [("browser", args) for args in actions]}, {"content": "Done."}])
    server = computer_server({"read": model}, computer_browser_factory=simulated_chrome.browser)
    server.runtime.start()
    ack = request_server(server, "session/send", text="read", mode="readOnly", network="on", source="cli")
    assert ack["ok"], ack
    assert server.runtime.wait(timeout=4)
    results = tool_results(server.runtime, ack["session"])
    assert len(results) == len(actions)
    assert [result.get("denied", False) for result in results] == [False] * 4 + [True] * 6 + [False]
    children = [child for result in results for child in result.entries or ()]
    picture, = [child for child in children if child.type == "attachments/file"]
    assert picture.get("delivery") == "inline"
    assert len(server.runtime.services["attachments"].list({"session": ack["session"]})["attachments"]) == 1
    assert all(process.poll() is not None for process in simulated_chrome.children)


@pytest.mark.parametrize("host", [
    "127.0.0.1", "192.168.1.2", "169.254.169.254", "100.64.0.1", "localhost",
    "224.0.0.1", "240.0.0.1", "[::ffff:127.0.0.1]", "[fe80::1]", "example.org",
])
def test_binary_network_applies_to_every_browser_destination(host):
    url = f"https://{host}/"
    assert BrowserNetwork("on").check_url(url) == host.strip("[]")
    with pytest.raises(NetworkError, match="Network is off"):
        BrowserNetwork("off").check_url(url)


@pytest.mark.parametrize(("name", "arguments"), [
    ("browser", {"action": "click", "snapshot_id": 1, "coordinate": [1, 2]}),
    ("browser", {"action": "click", "ref": True, "snapshot_id": 1}),
    ("browser", {"action": "open", "url": "file:///local"}),
    ("browser", {"action": "screenshot", "scope": "region", "region": [0, 0, 80, 0]}),
    ("browser", {"action": "screenshot", "scope": "element", "ref": 1, "snapshot_id": 1,
                 "selector": "#other"}),
    ("browser", {"action": "tabs", "tab_action": "new", "tab_index": 1}),
    ("desktop", {"action": "drag", "from_coordinate": [1, 2], "to_coordinate": [3, False]}),
    ("desktop", {"action": "launch", "surface": "live", "command": "app"}),
])
def test_bad_arguments_are_rejected_before_a_backend_is_called(name, arguments):
    _, error = tools.check(name, json.dumps(arguments))
    assert error
