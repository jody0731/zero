"""Virtual display pixels and input, and non-disruptive live backend checks."""

import ctypes as c
import json
import os
import shlex
import signal
import socket
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from jeepney import HeaderFields, MessageType
from PIL import Image

import assembly
from components.computer_use.controller import WindowChanged
from operating_system.linux.desktop import DesktopBackend, LiveDesktop, VirtualDesktop, X11_SOCKETS
from components.computer_use.framing import Bounds, RawCapture, png_bytes
from operating_system.linux.kwin import KWin
from operating_system.computer_processes import wait_for
from operating_system.linux.uinput import (
    ABS_X, ABS_Y, AXIS_SETUP, EV_ABS, EV_KEY, EV_REL, EV_SYN, INPUT_EVENT, REL_HWHEEL,
    UI_ABS_SETUP, UI_DEV_CREATE, UI_DEV_DESTROY, UI_DEV_SETUP, UI_SET_ABSBIT, UI_SET_EVBIT,
    UI_SET_KEYBIT, UI_SET_RELBIT, UInput,
)
from operating_system.linux.x11 import X11, XID, XImage, WindowAttributes
from components.sandbox.sandbox import Outside, Sandbox, Unsandboxed
from core import entries
from dev.evalkit.scripted import ScriptedModel
from dev.tests.computer_use.support import computer, computer_server, request_server
from operating_system.linux.process_identity import ProcessTarget

WINDOW = {"id": "sample", "title": "Calculator", "app": "calculator", "pid": 123,
          "x": 10, "y": 20, "width": 240, "height": 120, "active": True}

X11_APP = '''
import ctypes as c
import sys
from os import environ
from pathlib import Path

source_root, events_path, host_display, *existing_sockets = sys.argv[1:]
sys.path.insert(0, source_root)
from operating_system.linux.x11 import DISPLAY, INT, UINT, X11, XEvent, XID, bind

display = environ["DISPLAY"]
selected = Path("/tmp/.X11-unix") / ("X" + display.removeprefix(":"))
assert list(selected.parent.glob("X[0-9]*")) == [selected]
if "WAYLAND_DISPLAY" in environ:
    runtime = Path(environ["XDG_RUNTIME_DIR"])
    assert (runtime / environ["WAYLAND_DISPLAY"]).is_socket()
    assert not (runtime / "bus").exists()
info = selected.stat()
identity = f"{info.st_dev}:{info.st_ino}:{info.st_ctime_ns}"
if display == host_display or identity in existing_sockets:
    raise RuntimeError("The test app must use its own virtual X11 display.")
x11 = X11(display)
api, connection = x11.api, x11.connection
create = bind(api, "XCreateSimpleWindow", XID, DISPLAY, XID, INT, INT, UINT, UINT, UINT, XID, XID)
title = bind(api, "XStoreName", INT, DISPLAY, XID, c.c_char_p)
listen = bind(api, "XSelectInput", INT, DISPLAY, XID, c.c_long)
map_window = bind(api, "XMapWindow", INT, DISPLAY, XID)
read_event = bind(api, "XNextEvent", INT, DISPLAY, c.POINTER(XEvent))
window = create(connection, x11.root, 40, 60, 400, 250, 0, 0, 0x2255CC)
title(connection, window, b"Virtual input target")
listen(connection, window, (1 << 0) | (1 << 2))
map_window(connection, window)
x11.sync(connection, 0)
event = XEvent()
with Path(events_path).open("w", buffering=1) as output:
    while True:
        read_event(connection, c.byref(event))
        if event.client.type in (2, 4):
            if event.client.type == 4:
                x11.set_focus(connection, window, 1, 0)
                x11.sync(connection, 0)
            output.write(f"{event.client.type}\\n")
'''


def call_virtual(computer, action, workspace, **args):
    answer = computer.desktop_action(
        "virtual-proof", {"action": action, **args}, limits=assembly.DEFAULT_LIMITS,
        sandbox=Unsandboxed(workspace), outside=None, attachments=None, mode="full", network="on",
    )
    assert not answer.failed, answer.text
    return answer


def test_real_virtual_desktop_captures_and_sends_input_only_to_its_own_window(computer, tmp_path):
    # Concurrent compositors can release a display number before our launch.
    # Check socket identities and the live display before any client connects.
    host_display = os.environ.get("DISPLAY", "").split(".")[0]
    existing = set()
    for path in X11_SOCKETS.glob("X[0-9]*"):
        with suppress(FileNotFoundError):
            info = path.stat()
            existing.add(f"{info.st_dev}:{info.st_ino}:{info.st_ctime_ns}")
    app = tmp_path / "test_window.py"
    app.write_text(X11_APP)
    events = tmp_path / "events.txt"
    source_root = Path(__file__).resolve().parents[3]
    call_virtual(computer, "launch", tmp_path, command=shlex.join(
        [sys.executable, "-I", "-B", str(app), str(source_root), str(events),
         host_display, *sorted(existing)],
    ))
    backend = computer.sessions["virtual-proof"].desktops["virtual"]
    assert backend.desktop_env["DISPLAY"] != host_display
    info = backend.display_socket().stat()
    assert f"{info.st_dev}:{info.st_ino}:{info.st_ctime_ns}" not in existing
    if "WAYLAND_DISPLAY" in backend.desktop_env:
        assert Path(backend.desktop_env["XDG_RUNTIME_DIR"]) == backend.folder / "run"
        assert backend.desktop_env["WAYLAND_DISPLAY"] != os.environ.get("WAYLAND_DISPLAY")
    app_process, = backend.apps
    processes = [worker for worker in (app_process, backend.compositor, backend.bus) if worker is not None]

    def find_window():
        windows = call_virtual(computer, "list_windows", tmp_path).fields["windows"]
        return next((item for item in windows if item["title"] == "Virtual input target"), None)

    window = wait_for(app_process, find_window, "The isolated test window", timeout_seconds=4)
    focused = call_virtual(computer, "focus_window", tmp_path, window_id=window["id"])
    assert focused.fields["window"]["id"] == window["id"]
    for detail, width in (("standard", 1280), ("high", 1280), ("low", 800)):
        result = call_virtual(computer, "capture", tmp_path, scope="screen", detail=detail)
        assert result.fields["frame"]["image_width"] == width
        picture, = result.entries
        with Image.open(picture.get("path")) as image:
            assert image.format == "PNG"
            assert image.width == width
    frame = result.fields["frame"]
    x, y = window["x"] + window["width"] // 2, window["y"] + window["height"] // 2
    call_virtual(computer, "click", tmp_path, coordinate=[round(x * frame["scale_x"]),
                                                        round(y * frame["scale_y"])])

    def recorded(kind):
        return events.is_file() and kind in events.read_text().splitlines()

    wait_for(app_process, lambda: recorded("4"), "The isolated ButtonPress", timeout_seconds=3)
    call_virtual(computer, "type", tmp_path, text="a")
    wait_for(app_process, lambda: recorded("2"), "The isolated KeyPress", timeout_seconds=3)
    folder = backend.folder
    call_virtual(computer, "close", tmp_path)
    assert all(process.poll() is not None for process in processes)
    assert not folder.exists()


def test_real_sandboxed_virtual_app_outlives_its_turn_thread(computer, tmp_path):
    marker = tmp_path / "ready"
    command = shlex.join(["/bin/sh", "-c", 'printf ready > "$1"; exec sleep 30', "app", str(marker)])
    sandbox = Sandbox(tmp_path, allow_network=True)

    def launch():
        answer = computer.desktop_action(
            "virtual-proof", {"action": "launch", "command": command}, limits=assembly.DEFAULT_LIMITS,
            sandbox=sandbox, outside=None, attachments=None,
            mode="workspace", network="on",
        )
        app, = computer.sessions["virtual-proof"].desktops["virtual"].apps
        wait_for(app, marker.is_file, "The app in bwrap", timeout_seconds=4)
        assert app.pid == answer.fields["pid"]
        return app

    lifetime = None
    try:
        try:
            with ThreadPoolExecutor(max_workers=1) as turn:
                app = turn.submit(launch).result()
            lifetime = ProcessTarget(app.pid, os.pidfd_open(app.pid))
            assert not lifetime.wait_exited(0.2)
        finally:
            call_virtual(computer, "close", tmp_path)
        assert lifetime.wait_exited(1)
    finally:
        if lifetime is not None:
            lifetime.close()
        del sandbox


def test_virtual_close_reaps_a_detached_child_after_its_launcher_exits(computer, tmp_path, monkeypatch):
    desktop = VirtualDesktop(1280, 800)
    desktop.folder = tmp_path / "virtual"
    desktop.folder.mkdir()
    desktop.desktop_env = {"DISPLAY": ":injected", "XDG_RUNTIME_DIR": str(desktop.folder)}
    monkeypatch.setattr(desktop, "start", lambda: None)
    computer.desktop_factory = lambda *_: desktop
    launcher = '''
import os
import sys

if os.fork() == 0:
    os.setsid()
    os.execv('/bin/sh', ['/bin/sh', '-c', 'printf "%s\\n" "$$" > "$1"; exec sleep 30', 'app', sys.argv[1]])
'''
    ready = tmp_path / "detached-pid"
    # Supply the injected display's mount source without using a desktop session.
    with tempfile.TemporaryDirectory(dir="/tmp") as sockets, socket.socket(socket.AF_UNIX) as display:
        monkeypatch.setattr("operating_system.linux.desktop.X11_SOCKETS", Path(sockets))
        display.bind(str(desktop.display_socket()))
        call_virtual(computer, "launch", tmp_path,
                     command=shlex.join([sys.executable, "-c", launcher, str(ready)]))
        launcher, = desktop.apps
        assert launcher.wait(timeout=3) == 0
    pid = wait_for(None, lambda: int(ready.read_text() or "0") if ready.is_file() else None,
                   "The detached child", timeout_seconds=3)
    child = ProcessTarget(pid, os.pidfd_open(pid))
    try:
        assert os.getsid(pid) == pid and not child.wait_exited(0)
        call_virtual(computer, "close", tmp_path)
        assert child.wait_exited(2)
    finally:
        with suppress(ProcessLookupError):
            child.send_signal(signal.SIGKILL)
        child.close()


class Windows:
    def __init__(self):
        self.focused = []
        self.geometry = Bounds(-20, -30, 500, 400)

    def list_windows(self):
        return [dict(WINDOW)]

    def focus_window(self, window_id):
        self.focused.append(window_id)
        return True

    def bounds(self):
        return self.geometry


class Pointer:
    def __init__(self, bounds):
        self.points = []
        self.bounds = bounds
        self.closed = False

    def click(self, coordinate, **options):
        self.points.append(coordinate)

    def close(self):
        self.closed = True


def test_live_backend_is_pluggable_and_maps_window_coordinates_without_picker(computer, tmp_path):
    windows = Windows()
    pointer = Pointer(windows.bounds())

    def factory(surface, viewport):
        assert surface == "live"
        assert viewport == (1280, 800)
        return LiveDesktop(
            environment={"WAYLAND_DISPLAY": "injected"}, windows=windows, transport=pointer,
            capture=lambda scope, *, window_id=None: RawCapture(
                png_bytes(Image.new("RGB", (500, 400))), Bounds(-20, -30, 500, 400),
            ),
        )

    computer.desktop_factory = factory

    def call(action, **args):
        return computer.desktop_action(
            "fake-live", {"action": action, "surface": "live", **args},
            limits=assembly.DEFAULT_LIMITS, sandbox=Unsandboxed(tmp_path),
            outside=None, attachments=None, mode="full", network="on",
        )

    assert isinstance(factory("live", (1280, 800)), DesktopBackend)
    with pytest.raises(TypeError):
        DesktopBackend()
    assert call("list_windows").fields["windows"][0]["id"] == "sample"
    assert call("focus_window", title="calculator").fields["window"]["id"] == "sample"
    assert windows.focused == ["sample"]
    frame = call("capture", scope="window", detail="high").fields["frame"]
    assert (frame["origin_x"], frame["origin_y"]) == (10, 20)
    call("click", coordinate=[24, 40])
    assert pointer.points == [(34, 60)]


@pytest.mark.parametrize("surface", ["live", "virtual"])
def test_window_capture_requires_a_window_and_default_reports_screen(computer, tmp_path, surface):
    desktop = Mock()
    desktop.window_state.return_value = {"windows": [], "stacking": [], "pointer": None}
    bounds = Bounds(0, 0, 64, 64)
    desktop.bounds.return_value = bounds
    desktop.capture_raw.return_value = RawCapture(png_bytes(Image.new("RGB", (64, 64))), bounds)
    computer.desktop_factory = lambda *_: desktop

    with pytest.raises(ValueError, match=r"^No active window is available for window capture\.$"):
        call_virtual(computer, "capture", tmp_path, surface=surface, scope="window")
    desktop.capture_raw.assert_not_called()
    frame = call_virtual(computer, "capture", tmp_path, surface=surface).fields["frame"]
    desktop.capture_raw.assert_called_once_with("screen")
    assert frame["scope"] == "screen"


OVERLAP = {**WINDOW, "id": "overlap", "x": 200, "active": False}


def test_reparented_decorated_frame_allows_unobscured_click_and_rejects_overlap(computer, tmp_path):
    desktop = Mock()
    desktop.bounds.return_value = Bounds(0, 0, 800, 600)
    bounds = Bounds(WINDOW["x"], WINDOW["y"], WINDOW["width"], WINDOW["height"])
    desktop.capture_raw.return_value = RawCapture(png_bytes(Image.new("RGB", (bounds.width, bounds.height))), bounds)
    outer_frame = {"id": WINDOW["id"], "x": 6, "y": 0, "width": 250, "height": 150}
    computer.desktop_factory = lambda *_: desktop

    desktop.window_state.return_value = {
        "windows": [WINDOW], "stacking": [outer_frame], "pointer": (34, 60),
    }
    call_virtual(computer, "capture", tmp_path, scope="window", window_id=WINDOW["id"])
    call_virtual(computer, "click", tmp_path, coordinate=[24, 40])
    desktop.click.assert_called_once()

    desktop.window_state.return_value = {
        "windows": [WINDOW, OVERLAP], "stacking": [outer_frame, OVERLAP], "pointer": (34, 60),
    }
    with pytest.raises(ValueError, match="obscured by another window"):
        call_virtual(computer, "click", tmp_path, coordinate=[24, 40])

    shifted_frame = {**outer_frame, "x": 30}
    desktop.window_state.return_value = {
        "windows": [WINDOW], "stacking": [shifted_frame], "pointer": (34, 60),
    }
    with pytest.raises(ValueError, match="obscured by another window"):
        call_virtual(computer, "capture", tmp_path, scope="window", window_id=WINDOW["id"])


def test_x11_window_state_grabs_and_ungrabs_server_around_snapshot(monkeypatch):
    from operating_system.linux import x11 as x11_module

    events = []
    backend = X11.__new__(X11)
    backend.connection = object()
    backend.grab_server = lambda conn: events.append(("grab", conn is backend.connection))
    backend.ungrab_server = lambda conn: events.append(("ungrab", conn is backend.connection))
    backend.flush = lambda conn: events.append(("flush", conn is backend.connection))
    backend.list_windows = lambda: (events.append(("windows", True)), [WINDOW])[1]
    backend.occlusion_windows = lambda: (events.append(("stacking", True)), [WINDOW])[1]
    backend.pointer_position = lambda: (events.append(("pointer", True)), (34, 60))[1]
    backend.close = Mock()

    monkeypatch.setattr(x11_module, "X11", lambda display: backend)
    state = x11_module.worker(":99", "window_state", {})
    assert state == {"windows": [WINDOW], "stacking": [WINDOW], "pointer": (34, 60)}
    assert events == [
        ("grab", True), ("windows", True), ("stacking", True),
        ("pointer", True), ("ungrab", True), ("flush", True),
    ]
    backend.close.assert_called_once_with()

    events.clear()
    backend.occlusion_windows = Mock(side_effect=RuntimeError("boom"))
    with pytest.raises(RuntimeError, match="boom"):
        x11_module.worker(":99", "window_state", {})
    assert events == [("grab", True), ("windows", True), ("ungrab", True), ("flush", True)]
    assert backend.close.call_count == 2


def test_window_capture_refuses_overlap_from_above_before_reading_pixels(computer, tmp_path):
    desktop = Mock()
    desktop.window_state.return_value = {
        "windows": [WINDOW, OVERLAP], "stacking": [WINDOW, OVERLAP], "pointer": None,
    }
    computer.desktop_factory = lambda *_: desktop
    with pytest.raises(ValueError, match="obscured by another window"):
        call_virtual(computer, "capture", tmp_path, scope="window", window_id=WINDOW["id"])
    desktop.capture_raw.assert_not_called()
    desktop.click.assert_not_called()


@pytest.mark.parametrize(("windows_after", "reason"), [
    ([], "no longer visible"),
    ([{**WINDOW, "x": 30}], "moved or resized"),
    ([{**WINDOW, "height": 150}], "moved or resized"),
    ([WINDOW, OVERLAP], "obscured by another window"),
    ([{**WINDOW, "active": False}, {**OVERLAP, "x": 300, "active": True}], "no longer active"),
    ([{**WINDOW, "active": False}], "no longer active"),
])
def test_pointer_input_requires_a_current_visible_window_capture(computer, tmp_path, windows_after, reason):
    desktop = Mock()
    desktop.bounds.return_value = Bounds(0, 0, 800, 600)
    bounds = Bounds(WINDOW["x"], WINDOW["y"], WINDOW["width"], WINDOW["height"])
    desktop.capture_raw.return_value = RawCapture(png_bytes(Image.new("RGB", (bounds.width, bounds.height))), bounds)
    computer.desktop_factory = lambda *_: desktop
    for action, args in (
        ("click", {"coordinate": [5, 6]}),
        ("double_click", {"coordinate": [5, 6]}),
        ("right_click", {"coordinate": [5, 6]}),
        ("drag", {"from_coordinate": [5, 6], "to_coordinate": [195, 6]}),
        ("scroll", {"coordinate": [5, 6]}),
        ("scroll", {"direction": "down"}),
    ):
        desktop.window_state.return_value = {
            "windows": [OVERLAP, WINDOW], "stacking": [OVERLAP, WINDOW], "pointer": (34, 60),
        }
        result = call_virtual(computer, "capture", tmp_path, scope="window", window_id=WINDOW["id"])
        desktop.capture_raw.assert_called_with("window", window_id=WINDOW["id"])
        assert result.fields["frame"]["origin_x"] == WINDOW["x"]
        desktop.window_state.return_value = {
            "windows": windows_after, "stacking": windows_after, "pointer": (34, 60),
        }
        with pytest.raises(ValueError, match=reason + r".*Capture again"):
            call_virtual(computer, action, tmp_path, **args)
        assert computer.sessions["virtual-proof"].frames["virtual"] is None
        getattr(desktop, action).assert_not_called()


@pytest.mark.parametrize("position", [(34, 60), (250, 60), None])
def test_coordinate_free_scroll_needs_the_pointer_inside_the_captured_window(computer, tmp_path, position):
    desktop = Mock()
    desktop.window_state.return_value = {
        "windows": [WINDOW], "stacking": [WINDOW], "pointer": position,
    }
    bounds = Bounds(0, 0, 500, 400)
    desktop.bounds.return_value = bounds
    desktop.capture_raw.return_value = RawCapture(png_bytes(Image.new("RGB", (500, 400))), bounds)
    computer.desktop_factory = lambda *_: desktop
    call_virtual(computer, "capture", tmp_path, scope="window", detail="high")

    if position == (34, 60):
        call_virtual(computer, "scroll", tmp_path, direction="down")
        desktop.scroll.assert_called_once_with("down", 3, (34, 60), expected_bounds=bounds)
    else:
        with pytest.raises(WindowChanged, match="Pass a coordinate inside the captured window"):
            call_virtual(computer, "scroll", tmp_path, direction="down")
        desktop.scroll.assert_not_called()
        call_virtual(computer, "scroll", tmp_path, coordinate=[24, 40])
        desktop.scroll.assert_called_once_with("down", 3, (34, 60), expected_bounds=bounds)


def test_kwin_window_validation_reads_one_snapshot_and_rejects_mismatched_stacking(computer, tmp_path):
    backend = KWin("injected")
    moved = {**WINDOW, "x": 150}
    state = {
        "windows": [WINDOW], "stacking": [WINDOW], "pointer": {"x": 34, "y": 60},
        "display": {"x": 0, "y": 0, "width": 500, "height": 400},
    }
    backend.inspect = Mock(return_value=state)
    bounds = Bounds(0, 0, 500, 400)
    pointer = Pointer(bounds)
    pixels = Mock(return_value=RawCapture(png_bytes(Image.new("RGB", (500, 400))), bounds))
    computer.desktop_factory = lambda *_: LiveDesktop(
        environment={"WAYLAND_DISPLAY": "injected"}, windows=backend, transport=pointer, capture=pixels,
    )
    call_virtual(computer, "capture", tmp_path, surface="live", scope="window", detail="high")
    backend.inspect.reset_mock()
    state["stacking"] = [moved]
    with pytest.raises(WindowChanged, match="obscured by another window"):
        call_virtual(computer, "click", tmp_path, surface="live", coordinate=[24, 40])
    assert backend.inspect.call_count == 1
    assert pointer.points == []


def assert_overlay_blocks_window_capture_and_click(computer, tmp_path, windows, put_overlay_on_top):
    bounds = Bounds(0, 0, 500, 400)
    pointer = Pointer(bounds)
    pixels = Mock(return_value=RawCapture(png_bytes(Image.new("RGB", (500, 400))), bounds))
    computer.desktop_factory = lambda *_: LiveDesktop(
        environment={"WAYLAND_DISPLAY": "injected"}, windows=windows, transport=pointer, capture=pixels,
    )
    put_overlay_on_top(True)
    with pytest.raises(ValueError, match="obscured by another window"):
        call_virtual(computer, "capture", tmp_path, surface="live", scope="window")
    pixels.assert_not_called()
    put_overlay_on_top(False)
    call_virtual(computer, "capture", tmp_path, surface="live", scope="window", detail="high")
    put_overlay_on_top(True)
    with pytest.raises(WindowChanged, match="obscured by another window"):
        call_virtual(computer, "click", tmp_path, surface="live", coordinate=[200, 40])
    assert pointer.points == []


def test_kwin_special_window_blocks_window_capture_and_click(computer, tmp_path):
    backend = KWin("injected")
    panel = {**OVERLAP, "id": "panel"}
    state = {
        "windows": [WINDOW], "pointer": {"x": 34, "y": 60},
        "display": {"x": 0, "y": 0, "width": 500, "height": 400},
    }
    backend.inspect = Mock(return_value=state)

    def put_overlay_on_top(on_top):
        state["stacking"] = [WINDOW, panel] if on_top else [panel, WINDOW]

    assert_overlay_blocks_window_capture_and_click(computer, tmp_path, backend, put_overlay_on_top)


def test_x11_override_redirect_blocks_window_capture_and_click_over_a_reparented_client(computer, tmp_path):
    backend = X11.__new__(X11)
    backend.root, backend.connection = 1, object()
    client, frame, popup = 53, 51, 27
    stacking = []
    allocations = []
    backend.free = Mock()
    backend.bounds = Mock(return_value=Bounds(0, 0, 500, 400))
    backend.active_window = Mock(return_value=client)
    backend.atom = Mock(return_value=101)
    backend.property = Mock(side_effect=lambda _, name: (client,) if name == "_NET_CLIENT_LIST_STACKING" else ())
    backend.window_attributes = Mock(side_effect=lambda window: WindowAttributes(
        window_class=1, map_state=2, override_redirect=window == popup,
    ))
    backend.window_bounds = Mock(side_effect=lambda window, _: (
        Bounds(200, 50, 150, 100) if window == popup else Bounds(10, 20, 240, 120)
    ))

    def query_tree(connection, window, root, parent, children, count):
        assert connection is backend.connection
        root._obj.value = backend.root
        if window == backend.root:
            nodes = (XID * len(stacking))(*stacking)
            allocations.append(nodes)
            c.cast(children, c.POINTER(c.POINTER(XID)))[0] = nodes
            count._obj.value = len(nodes)
        else:
            assert window == client
            parent._obj.value = frame
        return True

    def put_overlay_on_top(on_top):
        stacking[:] = [frame, popup] if on_top else [popup, frame]

    backend.query_tree = query_tree
    backend.pointer_position = Mock(return_value=(34, 60))
    assert [window["id"] for window in backend.list_windows()] == [str(client)]
    assert_overlay_blocks_window_capture_and_click(computer, tmp_path, backend, put_overlay_on_top)


@pytest.mark.parametrize("same_screen", [False, True])
def test_x11_pointer_position_uses_root_coordinates(same_screen):
    backend = X11.__new__(X11)
    backend.connection, backend.root = object(), 1

    def query_pointer(connection, window, root, child, x, y, window_x, window_y, mask):
        assert connection is backend.connection and window == backend.root
        x._obj.value, y._obj.value = 34, 60
        return same_screen

    backend.query_pointer = query_pointer
    assert backend.pointer_position() == ((34, 60) if same_screen else None)


def test_x11_window_capture_reads_the_window_xid_and_clips_to_the_root():
    backend = X11.__new__(X11)
    backend.root, backend.connection = 1, object()
    backend.bounds = Mock(return_value=Bounds(0, 0, 8, 6))
    backend.window_attributes = Mock(return_value=WindowAttributes(
        width=12, height=12, window_class=1, map_state=2,
    ))

    def translate(connection, window, root, x, y, root_x, root_y, child):
        assert (connection, window, root, x, y) == (backend.connection, 53, 1, 0, 0)
        root_x._obj.value = -2
        root_y._obj.value = -3
        return True

    backend.translate = translate
    pixels = c.create_string_buffer(b"\x30\x20\x10\x00" * 48)
    image = XImage(width=8, height=6, data=c.addressof(pixels), bits_per_pixel=32, bytes_per_line=32,
                   red_mask=0xff0000, green_mask=0xff00, blue_mask=0xff)
    pointer = c.pointer(image)
    backend.get_image = Mock(return_value=pointer)
    backend.destroy_image = Mock()
    raw = backend.capture(window_id="53")
    assert raw.bounds == Bounds(0, 0, 8, 6)
    assert raw.png == png_bytes(Image.new("RGB", (8, 6), (0x10, 0x20, 0x30)))
    backend.window_attributes.assert_called_once_with(53)
    backend.get_image.assert_called_once_with(backend.connection, 53, 2, 3, 8, 6, XID(-1).value, 2)
    backend.destroy_image.assert_called_once_with(pointer)


@pytest.mark.parametrize("stacking", [(53, 27), ()])
def test_x11_lists_visible_windows_from_bottom_to_top(stacking):
    backend = X11.__new__(X11)
    backend.root = 1
    backend.children = Mock(return_value=(27, 53))
    backend.active_window = Mock(return_value=53)
    backend.property = Mock(side_effect=lambda window, name: stacking if name == "_NET_CLIENT_LIST_STACKING" else ())
    backend.window_attributes = Mock(return_value=WindowAttributes(window_class=1, map_state=2))
    backend.window_bounds = Mock(return_value=Bounds(0, 0, 10, 10))
    assert [row["id"] for row in backend.list_windows()] == [str(window) for window in stacking or (27, 53)]
    assert backend.children.call_count == (0 if stacking else 1)


def test_wayland_monitor_expansion_invalidates_the_old_frame_and_recreates_the_axes(computer, tmp_path):
    windows = Windows()
    transports = []

    def new_pointer(bounds):
        pointer = Pointer(bounds)
        transports.append(pointer)
        return pointer

    def capture(scope, *, window_id=None):
        bounds = windows.bounds()
        return RawCapture(png_bytes(Image.new("RGB", (bounds.width, bounds.height))), bounds)

    computer.desktop_factory = lambda *_: LiveDesktop(
        environment={"WAYLAND_DISPLAY": "injected"}, windows=windows, transport_factory=new_pointer,
        capture=capture,
    )

    def call(action, **args):
        return call_virtual(computer, action, tmp_path, surface="live", **args)

    call("capture", scope="all_displays", detail="high")
    call("click", coordinate=[30, 40])
    first, = transports
    assert first.points == [(10, 10)]
    windows.geometry = Bounds(-20, -30, 1000, 400)
    for _ in range(2):
        with pytest.raises(ValueError, match="The display geometry changed; capture again"):
            call("click", coordinate=[30, 40])
    assert first.points == [(10, 10)]
    call("capture", scope="all_displays", detail="high")
    call("click", coordinate=[750, 40])
    assert len(transports) == 2 and first.closed
    assert transports[1].bounds == windows.geometry
    assert transports[1].points == [(730, 10)]


def test_kwin_lists_and_focuses_using_ephemeral_dbus_callbacks(tmp_path):
    methods = []
    scripts = []
    sender = ":1.99"
    outcome = {"windows": [WINDOW], "focused": True,
               "stacking": [WINDOW, OVERLAP], "pointer": {"x": 34, "y": 60},
               "display": {"x": 0, "y": 0, "width": 800, "height": 600}}

    class Bus:
        unique_name = ":1.101"

        def __enter__(self):
            return self

        def __exit__(self, *unused):
            pass

        def send_and_get_reply(self, message, *, timeout):
            method = message.header.fields[HeaderFields.member]
            methods.append(method)
            if method == "loadScript":
                scripts.append(Path(message.body[0]).read_text())
            if method == "run":
                self.callbacks.append(SimpleNamespace(
                    body=(json.dumps(outcome),),
                    header=SimpleNamespace(fields={HeaderFields.sender: sender}, serial=44),
                ))
            body = {"GetNameOwner": (sender,), "loadScript": (3,)}.get(method, ())
            return SimpleNamespace(body=body, header=SimpleNamespace(message_type=MessageType.method_return))

        def filter(self, rule):
            from contextlib import nullcontext
            from collections import deque

            self.callbacks = deque()
            return nullcontext(self.callbacks)

        def send(self, message):
            assert message.header.message_type == MessageType.method_return

    backend = KWin("injected", connect=lambda _: Bus())
    assert backend.list_windows() == [WINDOW]
    assert backend.focus_window("sample")
    assert backend.occlusion_windows() == [WINDOW, OVERLAP]
    assert backend.pointer_position() == (34, 60)
    assert methods == ["GetNameOwner", "loadScript", "run", "unloadScript"] * 4
    assert "var target = null" in scripts[0]
    assert 'var target = "sample"' in scripts[1]
    assert 'callDBus(":1.101"' in scripts[1]
    assert "workspace.activeWindow = window" in scripts[1]
    assert "workspace.stackingOrder.filter" in scripts[0]
    assert "return !window.minimized;" in scripts[0]
    assert "return !window.deleted && !window.minimized && !window.desktopWindow;" in scripts[0]
    assert "Math.floor(workspace.cursorPos.x)" in scripts[0]


def test_uinput_ioctl_sequence_absolute_pointer_and_controls_use_only_injected_fd():
    requests, writes, closed = [], [], []
    device = UInput(
        Bounds(-80, 0, 1920, 1080),
        open_device=lambda *args: 12,
        ioctl=lambda fd, command, option=None: requests.append((fd, command, option)),
        write=lambda fd, packet: (writes.append((fd, packet)), len(packet))[1],
        close=closed.append,
        wait=lambda seconds: None,
    )
    device.click((-40, 40))
    device.scroll("right", 3, None)
    device.type_text("A")
    device.press_key("ctrl+s")
    device.close()
    assert {fd for fd, _, _ in requests} == {12}
    assert requests[-2][1] == UI_DEV_CREATE
    assert requests[-1][1] == UI_DEV_DESTROY
    assert closed == [12]
    commands = {command for _, command, _ in requests}
    assert {UI_SET_EVBIT, UI_SET_KEYBIT, UI_SET_RELBIT, UI_SET_ABSBIT, UI_ABS_SETUP, UI_DEV_SETUP} <= commands
    setup = [AXIS_SETUP.unpack(data) for _, command, data in requests if command == UI_ABS_SETUP]
    assert [axis[3] for axis in setup] == [1919, 1079]
    packets = [[event[2:] for event in INPUT_EVENT.iter_unpack(raw)] for fd, raw in writes if fd == 12]
    assert packets[0] == [(EV_ABS, ABS_X, 40), (EV_ABS, ABS_Y, 40), (EV_SYN, 0, 0)]
    assert packets[1] == [(EV_KEY, 0x110, 1), (EV_SYN, 0, 0)]
    assert packets[2] == [(EV_KEY, 0x110, 0), (EV_SYN, 0, 0)]
    assert packets[3] == [(EV_REL, REL_HWHEEL, 3), (EV_SYN, 0, 0)]
    assert packets[4][:2] == [(EV_KEY, 42, 1), (EV_KEY, 30, 1)]
    assert packets[-2][:2] == [(EV_KEY, 29, 1), (EV_KEY, 31, 1)]


@pytest.mark.parametrize("mode", ["readOnly", "workspace", "full"])
def test_live_crossing_refuses_asks_or_runs_on_a_fake_transport(
    mode, computer_server, request_server,
):
    windows, backend_calls = Windows(), []

    def factory(surface, viewport):
        backend_calls.append(surface)
        return LiveDesktop(environment={"WAYLAND_DISPLAY": "fake"}, windows=windows)

    call = ("desktop", {"action": "focus_window", "surface": "live", "title": "Calculator"})
    script = [{"tools": [call]}]
    if mode == "workspace":
        script.append({"tools": [call]})
    script.append({"content": "Settled."})
    server = computer_server({"live": ScriptedModel(script)}, computer_desktop_factory=factory)
    server.runtime.start()
    ack = request_server(server, "session/send", text="live", mode=mode, network="on", source="cli")
    assert ack["ok"], ack
    sid = ack["session"]
    assert server.runtime.wait(timeout=4)
    if mode == "workspace":
        ask = server.runtime.store.open_ask(sid)
        assert ask and ask["kind"] == "permission"
        assert ask["requires_user"]
        assert backend_calls == []
        refused = request_server(server, "session/submit", session=sid, text="Approve", reply_to=ask["id"],
                                 choice="session", source="mcp")
        assert not refused["ok"] and "answer from the user" in refused["error"]
        answer = request_server(server, "session/submit", session=sid, text="Approve for this session",
                                reply_to=ask["id"], choice="session", source="cli")
        assert answer["ok"], answer
        assert server.runtime.wait(timeout=4)
        assert server.runtime.store.open_ask(sid) is None
        assert windows.focused == ["sample", "sample"]
        assert backend_calls == ["live"]
    elif mode == "full":
        assert windows.focused == ["sample"]
        assert backend_calls == ["live"]
    else:
        assert backend_calls == []
        result, = [row.entry for row in server.runtime.log(sid).records()
                   if entries.has(row.entry, "tool_result")]
        assert result.get("denied")
        assert "Live desktop control is unavailable" in result.get("result")


@pytest.mark.parametrize("access", ["workspace", "full", "outside"])
def test_virtual_launch_binds_only_its_display_sockets_and_confines_the_command(tmp_path, monkeypatch, access):
    captured = {}

    def launch(argv, **options):
        captured.update(argv=argv, options=options)
        return SimpleNamespace(pid=321)

    from operating_system.linux import sandbox as linux

    workspace = tmp_path / "workspace"
    box = Sandbox(workspace)
    if access == "full":
        box = Unsandboxed(workspace, allow_network=False)
    if access == "outside":
        box = Outside(workspace, box, allow_network=False)
    monkeypatch.setattr(box, "env", lambda: {
        "DISPLAY": ":0", "WAYLAND_DISPLAY": "wayland-0",
        "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/bus", "PATH": "/usr/bin",
    })
    monkeypatch.setattr(linux, "check_full_wrapper", lambda *_: None)
    monkeypatch.setattr(linux.subprocess, "Popen", launch)
    runtime = tmp_path / "virtual"
    runtime.mkdir()
    authority = runtime / "authority"
    desktop = VirtualDesktop(1280, 800, launcher=launch)
    desktop.kwin = object()
    desktop.desktop_env = {"DISPLAY": ":99", "WAYLAND_DISPLAY": "wayland-zero",
                           "XDG_RUNTIME_DIR": str(runtime), "XAUTHORITY": str(authority)}
    assert desktop.launch("editor 'two words'", sandbox=box) == 321
    assert captured["argv"][-3:] == ["--", "editor", "two words"]
    assert "--unshare-net" in captured["argv"]
    assert captured["argv"].count(str(X11_SOCKETS / "X99")) == 2
    argv = captured["argv"]
    covers = {argv[i + 1]: i for i, flag in enumerate(argv) if flag == "--tmpfs"}
    if access != "workspace":
        assert set(covers) == {str(X11_SOCKETS), str(runtime)}
    for path in (X11_SOCKETS / "X99", runtime / "wayland-zero", authority):
        i = argv.index(str(path))
        assert argv[i - 1:i + 2] == ["--ro-bind", str(path), str(path)]
        assert argv.count(str(path)) == 2
        assert covers[str(path.parent)] < i < argv.index("--chdir")
    assert "X0" not in " ".join(captured["argv"])
    env = captured["options"]["env"]
    assert env["DISPLAY"] == ":99" and env["WAYLAND_DISPLAY"] == "wayland-zero"
    assert "DBUS_SESSION_BUS_ADDRESS" not in env


def test_real_live_kwin_window_listing_only():
    env = {**os.environ, "XDG_SESSION_TYPE": "wayland"}
    # The backend only enumerates here. It never opens an input transport.
    desktop = LiveDesktop(environment=env)
    desktop.start()
    try:
        assert isinstance(desktop.windows, KWin)
        assert desktop.windows.is_available(), "The live KWin D-Bus is unreachable."
        rows = desktop.list_windows()
        assert isinstance(rows, list)
        assert all(row.keys() == WINDOW.keys() for row in rows)
        assert desktop.transport is None
    finally:
        desktop.close()


@pytest.mark.parametrize("exit_code", [0, 2])
def test_display_capture_reports_bounded_diagnostic_on_failure(exit_code):
    from operating_system.linux import desktop

    script = (
        "import sys; sys.stderr.write('prefix' + 'x' * (2 << 20) + ' display unavailable  '); "
        f"sys.exit({exit_code})"
    )
    with pytest.raises(OSError) as error:
        desktop.capture_png(sys.executable, ["-I", "-c", script], os.environ.copy())
    message = str(error.value)
    assert message.endswith("display unavailable") and "prefix" not in message
    assert len(message) <= desktop.CAPTURE_STDERR_BYTES + 100


@pytest.mark.parametrize("close_stderr", [False, True])
def test_display_capture_surfaces_bounded_diagnostic_on_timeout(monkeypatch, close_stderr):
    from operating_system.linux import desktop

    monkeypatch.setattr(desktop, "CAPTURE_TIMEOUT_SECONDS", 0.5)
    script = (
        "import os, time\n"
        "os.write(2, b'prefix' + b'x' * 65536 + b' capture stalled  ')\n"
        f"if {close_stderr}: os.close(2)\n"
        "time.sleep(10)\n"
    )
    with pytest.raises(TimeoutError, match="capture exceeded 0.5 seconds") as error:
        desktop.capture_png(sys.executable, ["-I", "-c", script], os.environ.copy())
    message = str(error.value)
    assert message.endswith("capture stalled") and "prefix" not in message
    assert len(message) <= desktop.CAPTURE_STDERR_BYTES + 100


def test_virtual_backend_checks_capture_before_committing_the_display(monkeypatch):
    from operating_system.linux import desktop

    backend = VirtualDesktop(1280, 720)
    seen = []
    monkeypatch.setattr(desktop, "virtual_choices", lambda: ("kwin_wayland", "Xvfb"))
    monkeypatch.setattr(desktop, "wait_for", lambda *args: Mock())
    monkeypatch.setattr(backend, "start_kwin", lambda env: seen.append("kwin"))
    monkeypatch.setattr(backend, "start_xvfb", lambda env: seen.append("xvfb"))

    def denied(scope):
        seen.append(scope)
        raise PermissionError("capture unavailable")

    monkeypatch.setattr(backend, "capture_raw", denied)
    try:
        backend.start()
        assert seen == ["kwin", "screen", "xvfb"]
    finally:
        backend.close()
