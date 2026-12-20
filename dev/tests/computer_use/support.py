"""Disposable computer-use contexts and browser process doubles."""

import base64
import json
from functools import partial

import pytest

import assembly
from components.computer_use import browser as chrome
from components.computer_use import service as computer_service
from components.computer_use.controller import ComputerUse
from components.computer_use.framing import png_bytes
from core import tools
from protocol import version
from server.main import build_runtime
from server.server import Server


def execute(pool, name, **arguments):
    checked, error = tools.check(name, json.dumps(arguments))
    assert error is None, error
    return tools.run(name, checked, {
        "computer_use": pool, "computer_session": "sample",
        "limits": assembly.DEFAULT_LIMITS, "network": "on", "mode": "full",
    })


@pytest.fixture
def computer(tmp_path):
    pool = ComputerUse(tmp_path / "computer", lock_dir=tmp_path / "display-locks")
    yield pool
    pool.shutdown()


@pytest.fixture
def computer_call(computer):
    def call(name, **arguments):
        return execute(computer, name, **arguments)

    return call


class Child:
    def __init__(self, argv, pid):
        self.argv = argv
        self.pid = pid
        self.returncode = None

    def poll(self):
        return self.returncode

    def terminate(self):
        self.returncode = 0

    def wait(self, timeout=None):
        assert self.returncode is not None
        return self.returncode


class ChromeStub:
    def __init__(self, child):
        self.child = child
        self.closed = False
        self.url = "about:blank"
        self.calls = []
        self.number = 0

    def command(self, method, params=None, *, session_id=None, timeout_seconds=None):
        self.calls.append(method)
        if method == "Browser.close":
            self.child.terminate()
        elif method == "Target.getTargets":
            return {"targetInfos": [{"targetId": "page", "type": "page", "url": self.url, "title": "Page"}]}
        elif method == "Target.attachToTarget":
            return {"sessionId": "cdp-page"}
        elif method == "Page.navigate":
            self.url = params["url"]
        elif method == "Page.getFrameTree":
            return {"frameTree": {"frame": {"id": "main", "url": self.url, "loaderId": self.url}}}
        elif method == "Page.createIsolatedWorld":
            return {"executionContextId": 1}
        elif method == "Runtime.evaluate":
            value = True
            if "zeroSnapshot" in params["expression"]:
                self.number += 1
                value = {"url": self.url, "title": "Page", "visible_text": "Sign in",
                         "snapshot_id": self.number, "elements": [], "element_count": 0}
            return {"result": {"value": value}}
        elif method == "Page.getLayoutMetrics":
            return {"cssVisualViewport": {"pageX": 0, "pageY": 0, "clientWidth": 1280, "clientHeight": 800},
                    "cssContentSize": {"x": 0, "y": 0, "width": 1280, "height": 1200}}
        elif method == "Page.captureScreenshot":
            from PIL import Image

            size = (params["clip"]["width"], params["clip"]["height"]) if "clip" in params else (1280, 800)
            return {"data": base64.b64encode(png_bytes(Image.new("RGB", size))).decode()}
        return {}

    def close(self):
        self.closed = True


class SimulatedChrome:
    def __init__(self, monkeypatch):
        self.children = []
        self.connections = []
        monkeypatch.setattr(chrome, "executable", lambda: "/fake/chrome")

    def launch(self, argv, **options):
        child = Child(argv, len(self.children) + 1)
        self.children.append(child)
        return child

    def devtools(self, transport):
        transport.close()
        found = ChromeStub(self.children[-1])
        self.connections.append(found)
        return found

    def browser(self, profile):
        return chrome.Browser(profile, launcher=self.launch, devtools_factory=self.devtools)


@pytest.fixture
def simulated_chrome(monkeypatch):
    return SimulatedChrome(monkeypatch)


@pytest.fixture
def computer_server(paths, tmp_path, monkeypatch):
    runtimes = []
    monkeypatch.setattr(computer_service, "ComputerUse",
                        partial(ComputerUse, lock_dir=tmp_path / "display-locks"))

    def make(models, **options):
        workspace = tmp_path / "workspace"
        workspace.mkdir(exist_ok=True)

        def make_session(sid, info, log=None, ask=None):
            return assembly.server_session(
                paths, sid, info, log=log, ask=ask, workspace=workspace,
                client=models[info["title"]], instructions=None,
            )

        runtime = build_runtime(paths, make_session, model="scripted", mcp_servers=None, **options)
        runtimes.append(runtime)
        return Server(runtime, paths)

    yield make
    for runtime in reversed(runtimes):
        if runtime.accepting:
            runtime.stop()
        runtime.store.close()


@pytest.fixture
def request_server():
    count = 0

    def request(server, name, **fields):
        nonlocal count
        count += 1
        return server.reply_to(name, {"message": name, "id": f"computer-test-{count}", **fields},
                               version.PROTOCOL)

    return request
