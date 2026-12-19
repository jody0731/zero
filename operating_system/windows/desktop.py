"""Win32 display coordinates, top-level windows and native input."""

from contextlib import contextmanager
import ctypes as c
from ctypes import wintypes as w
import os

from operating_system.display import (
    Bounds, DisplayGeometryChanged, LiveSurface, RawCapture, png_bytes, shortcut_parts, virtual_choices,
)
from operating_system.windows import api

user = c.WinDLL("user32", use_last_error=True)
dwm = c.WinDLL("dwmapi", use_last_error=True)
enumerator = c.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
enum_windows = api.function(user, "EnumWindows", w.BOOL, enumerator, w.LPARAM)
is_visible = api.function(user, "IsWindowVisible", w.BOOL, w.HWND)
minimized = api.function(user, "IsIconic", w.BOOL, w.HWND)
get_title = api.function(user, "GetWindowTextW", c.c_int, w.HWND, w.LPWSTR, c.c_int)
get_class = api.function(user, "GetClassNameW", c.c_int, w.HWND, w.LPWSTR, c.c_int)
get_owner = api.function(user, "GetWindowThreadProcessId", w.DWORD, w.HWND, api.POINTER)
foreground = api.function(user, "GetForegroundWindow", w.HWND)
activate = api.function(user, "SetForegroundWindow", w.BOOL, w.HWND)
rect = api.function(user, "GetWindowRect", w.BOOL, w.HWND, api.POINTER)
attribute = api.function(dwm, "DwmGetWindowAttribute", c.c_long, w.HWND, w.DWORD, api.POINTER, w.DWORD)
dpi_context = api.function(user, "SetThreadDpiAwarenessContext", w.HANDLE, w.HANDLE)
metric = api.function(user, "GetSystemMetrics", c.c_int, c.c_int)
cursor = api.function(user, "GetCursorPos", w.BOOL, api.POINTER)
monitor = api.function(user, "MonitorFromPoint", w.HANDLE, w.POINT, w.DWORD)
monitor_info = api.function(user, "GetMonitorInfoW", w.BOOL, w.HANDLE, api.POINTER)
send = api.function(user, "SendInput", w.UINT, w.UINT, api.POINTER, c.c_int)
scan = api.function(user, "VkKeyScanW", c.c_short, w.WCHAR)


class Monitor(c.Structure):
    _fields_ = [("size", w.DWORD), ("bounds", w.RECT), ("work", w.RECT), ("flags", w.DWORD)]


class Mouse(c.Structure):
    _fields_ = [("x", w.LONG), ("y", w.LONG), ("data", w.DWORD), ("flags", w.DWORD),
                ("time", w.DWORD), ("info", c.c_size_t)]


class Key(c.Structure):
    _fields_ = [("key", w.WORD), ("scan", w.WORD), ("flags", w.DWORD),
                ("time", w.DWORD), ("info", c.c_size_t)]


class Event(c.Union):
    _fields_ = [("mouse", Mouse), ("key", Key)]


class Input(c.Structure):
    _fields_ = [("kind", w.DWORD), ("event", Event)]


@contextmanager
def physical_pixels():
    previous = api.checked(dpi_context(-4))
    try:
        yield
    finally:
        api.checked(dpi_context(previous))


def dimensions(area):
    return Bounds(area.left, area.top, area.right - area.left, area.bottom - area.top)


def live_choices(env):
    point = w.POINT()
    return ("Win32", "SendInput") if cursor(c.byref(point)) else ("", "")


def submit(*events):
    inputs = (Input * len(events))(*events)
    if send(len(inputs), inputs, c.sizeof(Input)) != len(inputs):
        raise OSError("Windows could not deliver input to the current desktop.")


KEYS = {
    "ctrl": 17, "shift": 16, "alt": 18, "meta": 91, "enter": 13, "tab": 9, "esc": 27,
    "backspace": 8, "delete": 46, "insert": 45, "space": 32, "home": 36, "end": 35,
    "left": 37, "up": 38, "right": 39, "down": 40, "pageup": 33, "pagedown": 34,
    **{f"f{index}": 111 + index for index in range(1, 25)},
}
BUTTONS = {"left_down": 2, "left_up": 4, "right_down": 8, "right_up": 16}


def key_event(code, *, up=False, unicode=False):
    flags = 2 if up else 0
    if unicode:
        return Input(1, Event(key=Key(scan=code, flags=flags | 4)))
    if code in (33, 34, 35, 36, 37, 38, 39, 40, 45, 46, 91):
        flags |= 1
    return Input(1, Event(key=Key(key=code, flags=flags)))


def virtual_keys(shortcut):
    keys = []
    for name in shortcut_parts(shortcut):
        if name in KEYS:
            keys.append(KEYS[name])
        elif len(name) == 1 and ord(name) <= 0xffff and (found := scan(name)) != -1:
            for flag, modifier in ((0x100, 16), (0x200, 17), (0x400, 18)):
                if found & flag and modifier not in keys:
                    keys.append(modifier)
            keys.append(found & 255)
        else:
            raise ValueError(f"Unknown keyboard shortcut {shortcut!r}.")
    return keys


class LiveDesktop(LiveSurface):
    @classmethod
    def is_available(cls):
        return any(live_choices(os.environ))

    def bounds(self):
        with physical_pixels():
            return Bounds(*(metric(index) for index in (76, 77, 78, 79)))

    def pointer_position(self):
        with physical_pixels():
            point = w.POINT()
            api.checked(cursor(c.byref(point)))
            return point.x, point.y

    def window_state(self):
        import psutil
        stacking, windows = [], []
        front = foreground()
        handles = []

        @enumerator
        def take(handle, _):
            handles.append(handle)
            return True

        with physical_pixels():
            api.checked(enum_windows(take, 0))
            # EnumWindows visits the front first. The public contract lists back to front.
            for handle in reversed(handles):
                if not is_visible(handle) or minimized(handle):
                    continue
                hidden = w.DWORD()
                if not attribute(handle, 14, c.byref(hidden), c.sizeof(hidden)) and hidden.value:
                    continue
                area, owner = w.RECT(), w.DWORD()
                if not rect(handle, c.byref(area)) or area.right <= area.left or area.bottom <= area.top:
                    continue
                name, title = c.create_unicode_buffer(256), c.create_unicode_buffer(4096)
                get_class(handle, name, len(name))
                if name.value in {"Progman", "WorkerW"}:
                    continue
                get_title(handle, title, len(title))
                if not get_owner(handle, c.byref(owner)):
                    continue
                try:
                    app = psutil.Process(owner.value).name()
                except psutil.Error:
                    app = name.value
                window = {"id": str(handle), "pid": owner.value, "app": app,
                          "title": title.value, "active": handle == front,
                          "x": area.left, "y": area.top, "width": area.right - area.left,
                          "height": area.bottom - area.top}
                stacking.append(window)
                if title.value or handle == front:
                    windows.append(window)
        return {"windows": windows, "stacking": stacking, "pointer": self.pointer_position()}

    def list_windows(self):
        return self.window_state()["windows"]

    def focus_window(self, window_id):
        if not any(window["id"] == window_id for window in self.list_windows()):
            return False
        handle = int(window_id)
        return bool(activate(handle)) and foreground() == handle

    def capture_raw(self, scope, *, window_id=None):
        from PIL import ImageGrab
        with physical_pixels():
            bounds = self.bounds()
            if scope == "screen":
                info = Monitor(size=c.sizeof(Monitor))
                current = monitor(w.POINT(*self.pointer_position()), 2)
                api.checked(monitor_info(current, c.byref(info)))
                bounds = dimensions(info.bounds)
            x, y = bounds.x, bounds.y
            with ImageGrab.grab(bbox=(x, y, x + bounds.width, y + bounds.height),
                                include_layered_windows=True, all_screens=True) as image:
                if image.size != (bounds.width, bounds.height):
                    raise DisplayGeometryChanged()
                return RawCapture(png_bytes(image), bounds)

    def mouse(self, kind, point, *, count=1):
        if kind in BUTTONS:
            return submit(Input(0, Event(mouse=Mouse(flags=BUTTONS[kind]))))
        bounds = self.bounds()
        x = round((point[0] - bounds.x) * 65535 / max(1, bounds.width - 1))
        y = round((point[1] - bounds.y) * 65535 / max(1, bounds.height - 1))
        submit(Input(0, Event(mouse=Mouse(x=x, y=y, flags=0xC001))))

    def wheel(self, direction, amount):
        flags = 0x800 if direction in ("up", "down") else 0x1000
        delta = 120 * amount * (1 if direction in ("up", "right") else -1)
        submit(Input(0, Event(mouse=Mouse(data=delta, flags=flags))))

    def type_text(self, text):
        for character in text:
            events = []
            data = character.encode("utf-16-le")
            for index in range(0, len(data), 2):
                code = int.from_bytes(data[index:index + 2], "little")
                events.extend((key_event(code, unicode=True), key_event(code, up=True, unicode=True)))
            submit(*events)

    def press_key(self, key):
        keys = virtual_keys(key)
        submit(*(key_event(code) for code in keys), *(key_event(code, up=True) for code in reversed(keys)))
