"""KWin's window manager API over a short-lived session D-Bus connection."""

import json
import os
import tempfile
import time
from contextlib import suppress
from pathlib import Path

from jeepney import DBusAddress, HeaderFields, MessageType, new_method_call, new_method_return
from jeepney.bus_messages import message_bus

from operating_system.linux.files import write_temporary
from operating_system.display import Bounds

SCRIPTING = DBusAddress("/Scripting", "org.kde.KWin", "org.kde.kwin.Scripting")
CALLBACK_PATH = "/ComputerUse"
CALLBACK_INTERFACE = "org.zero.ComputerUse"
BUS_TIMEOUT_SECONDS = 3

WINDOW_SCRIPT = """
    var windows = workspace.stackingOrder.filter(function (window) {
        return !window.deleted && !window.specialWindow;
    });
    function box(rect) {
        var x = Math.floor(rect.x);
        var y = Math.floor(rect.y);
        return {
            x: x, y: y,
            width: Math.ceil(rect.x + rect.width) - x,
            height: Math.ceil(rect.y + rect.height) - y
        };
    }
    function windowBounds(window) {
        var bounds = box(window.frameGeometry);
        bounds.id = String(window.internalId);
        return bounds;
    }
    var window = null;
    if (target !== null) {
        for (var index = 0; index < windows.length; index++) {
            if (String(windows[index].internalId) === target) {
                window = windows[index];
                break;
            }
        }
    }
    if (window) {
        window.minimized = false;
        workspace.activeWindow = window;
    }
    var display = workspace.virtualScreenGeometry || {
        x: 0, y: 0,
        width: workspace.virtualScreenSize.width, height: workspace.virtualScreenSize.height
    };
    var activeScreen = workspace.activeScreen;
    var result = {
        focused: Boolean(window),
        windows: windows.filter(function (window) {
            return !window.minimized;
        }).map(function (window) {
            var bounds = windowBounds(window);
            bounds.title = String(window.caption);
            bounds.app = String(window.resourceClass || window.desktopFileName || "");
            bounds.pid = window.pid;
            bounds.active = window === workspace.activeWindow;
            return bounds;
        }),
        stacking: workspace.stackingOrder.filter(function (window) {
            return !window.deleted && !window.minimized && !window.desktopWindow;
        }).map(windowBounds),
        pointer: {x: Math.floor(workspace.cursorPos.x), y: Math.floor(workspace.cursorPos.y)},
        display: box(display),
        screen: box(activeScreen && activeScreen.geometry ? activeScreen.geometry : display)
    };
"""


def session_bus(env):
    if address := env.get("DBUS_SESSION_BUS_ADDRESS"):
        return address
    runtime = Path(env.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
    bus = runtime / "bus"
    return f"unix:path={bus}" if bus.is_socket() else None


def connect_bus(address):
    from jeepney.io.blocking import open_dbus_connection
    return open_dbus_connection(address, auth_timeout=BUS_TIMEOUT_SECONDS)


def request(bus, destination, method, signature=None, body=()):
    reply = bus.send_and_get_reply(
        new_method_call(destination, method, signature, body), timeout=BUS_TIMEOUT_SECONDS,
    )
    if reply.header.message_type == MessageType.error:
        name = reply.header.fields.get(HeaderFields.error_name)
        raise OSError(f"KWin's {method} D-Bus request failed ({name}).")
    return reply.body


class KWin:
    def __init__(self, address, *, connect=connect_bus):
        self.address = address
        self.connect = connect

    def is_available(self):
        if not self.address:
            return False
        try:
            with self.connect(self.address) as bus:
                return bool(request(bus, message_bus, "NameHasOwner", "s", ("org.kde.KWin",))[0])
        except (OSError, ValueError):
            return False

    def inspect(self, window_id=None):
        if not self.address:
            raise OSError("KWin's session bus is unavailable.")
        with tempfile.TemporaryDirectory(prefix="zero-kwin-script-") as tmp:
            path = Path(tmp) / "windows.js"
            name = Path(tmp).name
            with self.connect(self.address) as bus:
                owner, = request(bus, message_bus, "GetNameOwner", "s", ("org.kde.KWin",))
                write_temporary(
                    path,
                    f"var target = {json.dumps(window_id)};\n" + WINDOW_SCRIPT +
                    f'callDBus({json.dumps(bus.unique_name)}, "{CALLBACK_PATH}", '
                    f'"{CALLBACK_INTERFACE}", "Windows", JSON.stringify(result));\n',
                )
                script_id, = request(bus, SCRIPTING, "loadScript", "ss", (str(path), name))
                if script_id < 0:
                    raise OSError("KWin could not load the window script.")
                script = DBusAddress(f"/Scripting/Script{script_id}", "org.kde.KWin", "org.kde.kwin.Script")
                try:
                    # The callback may arrive before the run reply. Keep it in a filter.
                    from jeepney import MatchRule
                    rule = MatchRule(type="method_call", sender=owner, path=CALLBACK_PATH,
                                     interface=CALLBACK_INTERFACE, member="Windows")
                    with bus.filter(rule) as callbacks:
                        request(bus, script, "run")
                        deadline = time.monotonic() + BUS_TIMEOUT_SECONDS
                        while not callbacks:
                            remaining = deadline - time.monotonic()
                            if remaining <= 0:
                                raise TimeoutError
                            bus.recv_messages(timeout=remaining)
                        message = callbacks.popleft()
                    bus.send(new_method_return(message))
                    return json.loads(message.body[0])
                except TimeoutError:
                    raise OSError("KWin did not return its window state in time.") from None
                finally:
                    with suppress(OSError):
                        request(bus, SCRIPTING, "unloadScript", "s", (name,))

    def list_windows(self):
        return self.inspect()["windows"]

    def occlusion_windows(self):
        return self.inspect()["stacking"]

    def pointer_position(self):
        pointer = self.inspect()["pointer"]
        return pointer["x"], pointer["y"]

    def window_state(self):
        found = self.inspect()
        pointer = found["pointer"]
        return {
            "windows": found["windows"],
            "stacking": found["stacking"],
            "pointer": (pointer["x"], pointer["y"]),
        }

    def focus_window(self, window_id):
        return self.inspect(window_id)["focused"]

    def bounds(self, *, screen=False):
        return Bounds(**self.inspect()["screen" if screen else "display"])
