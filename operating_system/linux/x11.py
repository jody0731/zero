"""X11 windows, pixels and XTest input on an explicitly selected display."""

import base64
import ctypes as c
import json
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path

from operating_system.display import Bounds, RawCapture, png_bytes

XID = c.c_ulong
DISPLAY = c.c_void_p
BOOL = c.c_int
INT = c.c_int
UINT = c.c_uint
BYTE_POINTER = c.POINTER(c.c_ubyte)

KEY_ALIASES = {
    "enter": "Return", "return": "Return", "esc": "Escape", "escape": "Escape",
    "tab": "Tab", "space": "space", "backspace": "BackSpace", "delete": "Delete",
    "insert": "Insert", "home": "Home", "end": "End", "pageup": "Page_Up",
    "pagedown": "Page_Down", "left": "Left", "right": "Right", "up": "Up",
    "down": "Down", "ctrl": "Control_L", "control": "Control_L",
    "alt": "Alt_L", "shift": "Shift_L", "super": "Super_L", "meta": "Super_L",
}
SCROLL_BUTTONS = {"up": 4, "down": 5, "left": 6, "right": 7}
TEXT_KEYS = {"\b": "BackSpace", "\t": "Tab", "\n": "Return", "\r": "Return",
             "\x1b": "Escape", "\x7f": "Delete"}
X11_TIMEOUT_SECONDS = 5
POINTER_SETTLE_SECONDS = 0.05
EIS_WARMUP_SECONDS = 0.15


class WindowAttributes(c.Structure):
    _fields_ = [
        ("x", INT), ("y", INT), ("width", INT), ("height", INT),
        ("border_width", INT), ("depth", INT), ("visual", c.c_void_p), ("root", XID),
        ("window_class", INT), ("bit_gravity", INT), ("win_gravity", INT),
        ("backing_store", INT), ("backing_planes", XID), ("backing_pixel", XID),
        ("save_under", BOOL), ("colormap", XID), ("map_installed", BOOL),
        ("map_state", INT), ("all_event_masks", c.c_long),
        ("your_event_mask", c.c_long), ("do_not_propagate_mask", c.c_long),
        ("override_redirect", BOOL), ("screen", c.c_void_p),
    ]


class ClientMessage(c.Structure):
    _fields_ = [
        ("type", INT), ("serial", XID), ("send_event", BOOL), ("display", DISPLAY),
        ("window", XID), ("message_type", XID), ("format", INT), ("data", c.c_long * 5),
    ]


class XEvent(c.Union):
    _fields_ = [("client", ClientMessage), ("padding", c.c_long * 24)]


class XImage(c.Structure):
    _fields_ = [
        ("width", INT), ("height", INT), ("xoffset", INT), ("format", INT),
        ("data", c.c_void_p), ("byte_order", INT), ("bitmap_unit", INT),
        ("bitmap_bit_order", INT), ("bitmap_pad", INT), ("depth", INT),
        ("bytes_per_line", INT), ("bits_per_pixel", INT), ("red_mask", XID),
        ("green_mask", XID), ("blue_mask", XID),
    ]


class Monitor(c.Structure):
    _fields_ = [
        ("name", XID), ("primary", BOOL), ("automatic", BOOL), ("output_count", INT),
        ("x", INT), ("y", INT), ("width", INT), ("height", INT),
        ("width_mm", INT), ("height_mm", INT), ("outputs", c.POINTER(XID)),
    ]


def bind(library, name, result, *arguments):
    function = getattr(library, name)
    function.restype = result
    function.argtypes = arguments
    return function


def library_available(soname):
    try:
        c.CDLL(soname)
    except OSError:
        return False
    return True


# A window can disappear between enumeration and a read of its properties.
ERROR_HANDLER = c.CFUNCTYPE(INT, DISPLAY, c.c_void_p)(lambda *_: 0)


class X11:
    def __init__(self, display, *, library=None):
        if not display:
            raise OSError("An X11 display is unavailable.")
        api = c.CDLL("libX11.so.6") if library is None else library
        self.api = api
        bind(api, "XInitThreads", INT)()
        bind(api, "XSetErrorHandler", c.c_void_p, type(ERROR_HANDLER))(ERROR_HANDLER)
        self.connection = bind(api, "XOpenDisplay", DISPLAY, c.c_char_p)(display.encode())
        if not self.connection:
            raise OSError(f"X11 could not open display {display}.")
        self.root = bind(api, "XDefaultRootWindow", XID, DISPLAY)(self.connection)
        self.screen_number = bind(api, "XDefaultScreen", INT, DISPLAY)(self.connection)
        self.close_display = bind(api, "XCloseDisplay", INT, DISPLAY)
        self.free = bind(api, "XFree", INT, c.c_void_p)
        self.sync = bind(api, "XSync", INT, DISPLAY, BOOL)
        self.flush = bind(api, "XFlush", INT, DISPLAY)
        self.grab_server = bind(api, "XGrabServer", INT, DISPLAY)
        self.ungrab_server = bind(api, "XUngrabServer", INT, DISPLAY)
        self.intern = bind(api, "XInternAtom", XID, DISPLAY, c.c_char_p, BOOL)
        self.get_property = bind(
            api, "XGetWindowProperty", INT, DISPLAY, XID, XID, c.c_long, c.c_long, BOOL, XID,
            c.POINTER(XID), c.POINTER(INT), c.POINTER(XID), c.POINTER(XID), c.POINTER(BYTE_POINTER),
        )
        self.attributes = bind(api, "XGetWindowAttributes", BOOL, DISPLAY, XID,
                               c.POINTER(WindowAttributes))
        self.translate = bind(api, "XTranslateCoordinates", BOOL, DISPLAY, XID, XID, INT, INT,
                              c.POINTER(INT), c.POINTER(INT), c.POINTER(XID))
        self.query_tree = bind(api, "XQueryTree", BOOL, DISPLAY, XID, c.POINTER(XID),
                               c.POINTER(XID), c.POINTER(c.POINTER(XID)), c.POINTER(UINT))
        self.query_pointer = bind(
            api, "XQueryPointer", BOOL, DISPLAY, XID, c.POINTER(XID), c.POINTER(XID),
            c.POINTER(INT), c.POINTER(INT), c.POINTER(INT), c.POINTER(INT), c.POINTER(UINT),
        )
        self.get_focus = bind(api, "XGetInputFocus", INT, DISPLAY, c.POINTER(XID), c.POINTER(INT))
        self.set_focus = bind(api, "XSetInputFocus", INT, DISPLAY, XID, INT, XID)
        self.raise_window = bind(api, "XRaiseWindow", INT, DISPLAY, XID)
        self.send_event = bind(api, "XSendEvent", INT, DISPLAY, XID, BOOL, c.c_long, c.POINTER(XEvent))
        self.get_image = bind(api, "XGetImage", c.POINTER(XImage), DISPLAY, XID,
                              INT, INT, UINT, UINT, XID, INT)
        self.get_pixel = bind(api, "XGetPixel", XID, c.POINTER(XImage), INT, INT)
        self.destroy_image = bind(api, "XDestroyImage", INT, c.POINTER(XImage))
        self.test_input = None

    def close(self):
        if self.connection:
            self.close_display(self.connection)
            self.connection = None

    def atom(self, name):
        return self.intern(self.connection, name.encode(), 0)

    def property(self, window, name):
        kind, size, count, remaining = XID(), INT(), XID(), XID()
        data = BYTE_POINTER()
        status = self.get_property(
            self.connection, window, self.atom(name), 0, 65536, 0, 0,
            c.byref(kind), c.byref(size), c.byref(count), c.byref(remaining), c.byref(data),
        )
        try:
            if status != 0 or not data:
                return ()
            if size.value == 8:
                return c.string_at(data, count.value)
            if size.value == 32:
                return tuple(c.cast(data, c.POINTER(XID))[:count.value])
            return ()
        finally:
            if data:
                self.free(data)

    def children(self):
        return self.window_tree(self.root)[1]

    def window_tree(self, window):
        root, parent, children, count = XID(), XID(), c.POINTER(XID)(), UINT()
        try:
            self.query_tree(self.connection, window, c.byref(root), c.byref(parent),
                            c.byref(children), c.byref(count))
            return parent.value, tuple(children[:count.value]) if children else ()
        finally:
            if children:
                self.free(children)

    def pointer_position(self):
        root, child = XID(), XID()
        x, y, window_x, window_y, mask = INT(), INT(), INT(), INT(), UINT()
        if self.query_pointer(self.connection, self.root, c.byref(root), c.byref(child),
                              c.byref(x), c.byref(y), c.byref(window_x), c.byref(window_y), c.byref(mask)):
            return x.value, y.value
        return None

    def window_attributes(self, window):
        found = WindowAttributes()
        if self.attributes(self.connection, window, c.byref(found)):
            return found
        return None

    def window_bounds(self, window, attributes):
        x, y, child = INT(), INT(), XID()
        if self.translate(self.connection, window, self.root, 0, 0,
                          c.byref(x), c.byref(y), c.byref(child)):
            return Bounds(x.value, y.value, attributes.width, attributes.height)
        return None

    def active_window(self):
        active = self.property(self.root, "_NET_ACTIVE_WINDOW")
        if active:
            return active[0]
        window, revert = XID(), INT()
        self.get_focus(self.connection, c.byref(window), c.byref(revert))
        return window.value

    def list_windows(self):
        active = self.active_window()
        found = []
        for window in self.property(self.root, "_NET_CLIENT_LIST_STACKING") or self.children():
            attributes = self.window_attributes(window)
            if attributes is None or attributes.window_class != 1 or attributes.map_state != 2:
                continue
            title = self.property(window, "_NET_WM_NAME") or self.property(window, "WM_NAME")
            app = self.property(window, "WM_CLASS")
            if attributes.override_redirect and not (title or app):
                continue
            pid = self.property(window, "_NET_WM_PID")
            bounds = self.window_bounds(window, attributes)
            if bounds is None:
                continue
            found.append({
                "id": str(window), "title": title.decode("utf-8", "replace") if title else "",
                "app": app.rstrip(b"\0").split(b"\0")[-1].decode("utf-8", "replace") if app else "",
                "pid": pid[0] if pid else 0, "x": bounds.x, "y": bounds.y,
                "width": bounds.width, "height": bounds.height, "active": window == active,
            })
        return found

    def occlusion_windows(self):
        children = self.children()
        root_windows = set(children)
        clients = {}
        # A reparenting window manager puts the client inside its root-level frame.
        for client in self.property(self.root, "_NET_CLIENT_LIST_STACKING"):
            if client in root_windows:
                continue
            frame, _ = self.window_tree(client)
            while frame and frame != self.root and frame not in root_windows:
                frame, _ = self.window_tree(frame)
            if frame in root_windows:
                clients.setdefault(frame, []).append(client)

        found = []
        desktop_type = self.atom("_NET_WM_WINDOW_TYPE_DESKTOP")
        for window in children:
            attributes = self.window_attributes(window)
            if attributes is None or attributes.map_state != 2:
                continue
            bounds = self.window_bounds(window, attributes)
            if bounds is None:
                continue
            border = attributes.border_width
            for client in clients.get(window, (window,)):
                if desktop_type in self.property(client, "_NET_WM_WINDOW_TYPE"):
                    continue
                found.append({
                    "id": str(client), "x": bounds.x - border, "y": bounds.y - border,
                    "width": bounds.width + 2 * border, "height": bounds.height + 2 * border,
                })
        return found

    def window_state(self):
        grab = getattr(self, "grab_server", None)
        if grab is not None:
            grab(self.connection)
        try:
            return {
                "windows": self.list_windows(),
                "stacking": self.occlusion_windows(),
                "pointer": self.pointer_position(),
            }
        finally:
            if grab is not None:
                self.ungrab_server(self.connection)
                self.flush(self.connection)

    def focus_window(self, window_id):
        window = int(window_id)
        if self.window_attributes(window) is None:
            return False
        if self.property(self.root, "_NET_SUPPORTING_WM_CHECK"):
            event = XEvent()
            # ClientMessage, sent as a normal application. Timestamp 0 is CurrentTime.
            event.client = ClientMessage(
                33, 0, 1, self.connection, window, self.atom("_NET_ACTIVE_WINDOW"),
                32, (c.c_long * 5)(1, 0, self.active_window(), 0, 0),
            )
            if not self.send_event(self.connection, self.root, 0, (1 << 20) | (1 << 19), c.byref(event)):
                return False
        else:
            self.raise_window(self.connection, window)
            self.set_focus(self.connection, window, 1, 0)
        self.sync(self.connection, 0)
        return True

    def bounds(self):
        attributes = self.window_attributes(self.root)
        if attributes is None:
            raise OSError("The X11 display is unavailable.")
        return Bounds(0, 0, attributes.width, attributes.height)

    def screen_bounds(self):
        screen = self.bounds()
        with suppress(OSError, AttributeError):
            randr = c.CDLL("libXrandr.so.2")
            get_monitors = bind(
                randr, "XRRGetMonitors", c.POINTER(Monitor), DISPLAY, XID, BOOL, c.POINTER(INT),
            )
            free_monitors = bind(randr, "XRRFreeMonitors", None, c.POINTER(Monitor))
            query = bind(self.api, "XQueryPointer", BOOL, DISPLAY, XID, c.POINTER(XID),
                         c.POINTER(XID), *(c.POINTER(INT),) * 4, c.POINTER(UINT))
            root, child, x, y, local_x, local_y, mask = XID(), XID(), INT(), INT(), INT(), INT(), UINT()
            if not query(self.connection, self.root, c.byref(root), c.byref(child), c.byref(x),
                         c.byref(y), c.byref(local_x), c.byref(local_y), c.byref(mask)):
                return screen
            count = INT()
            monitors = get_monitors(self.connection, self.root, 1, c.byref(count))
            if monitors:
                try:
                    for monitor in monitors[:count.value]:
                        if (monitor.x <= x.value < monitor.x + monitor.width
                                and monitor.y <= y.value < monitor.y + monitor.height):
                            return screen.intersection(
                                Bounds(monitor.x, monitor.y, monitor.width, monitor.height),
                            )
                finally:
                    free_monitors(monitors)
        return screen

    def capture(self, *, screen=False, window_id=None):
        from PIL import Image

        if window_id is None:
            drawable = self.root
            box = self.screen_bounds() if screen else self.bounds()
            src_x, src_y = box.x, box.y
        else:
            drawable = int(window_id)
            attributes = self.window_attributes(drawable)
            if attributes is None or attributes.window_class != 1 or attributes.map_state != 2:
                raise OSError("The X11 window is no longer visible.")
            window = self.window_bounds(drawable, attributes)
            if window is None:
                raise OSError("X11 could not locate the window on the display.")
            box = self.bounds().intersection(window)
            src_x, src_y = box.x - window.x, box.y - window.y
        image = self.get_image(self.connection, drawable, src_x, src_y, box.width,
                               box.height, XID(-1).value, 2)
        if not image:
            raise OSError("X11 could not capture the display." if window_id is None
                          else "X11 could not capture the window.")
        try:
            pixels = image.contents
            rgb = (pixels.red_mask, pixels.green_mask, pixels.blue_mask)
            if pixels.bits_per_pixel in (24, 32) and rgb == (0xff0000, 0xff00, 0xff):
                if pixels.bits_per_pixel == 24:
                    layout = "BGR" if pixels.byte_order == 0 else "RGB"
                else:
                    layout = "BGRX" if pixels.byte_order == 0 else "XRGB"
                data = c.string_at(pixels.data, pixels.bytes_per_line * pixels.height)
                picture = Image.frombytes("RGB", (pixels.width, pixels.height), data,
                                          "raw", layout, pixels.bytes_per_line)
            else:
                picture = self._unpack_pixels(image, rgb)
            return RawCapture(png_bytes(picture), box)
        finally:
            self.destroy_image(image)

    def _unpack_pixels(self, image, masks):
        from PIL import Image

        width, height = image.contents.width, image.contents.height
        if not all(masks):
            raise OSError("The X11 display does not use a supported true-color visual.")
        shifts = [(mask & -mask).bit_length() - 1 for mask in masks]
        channels = [(mask, shift, mask >> shift) for mask, shift in zip(masks, shifts)]
        data = bytearray()
        for y in range(height):
            for x in range(width):
                pixel = self.get_pixel(image, x, y)
                data.extend(((pixel & mask) >> shift) * 255 // maximum
                            for mask, shift, maximum in channels)
        return Image.frombytes("RGB", (width, height), bytes(data))

    def input(self):
        if self.test_input is None:
            self.test_input = XTest(self)
        return self.test_input


class XTest:
    def __init__(self, x11):
        api = c.CDLL("libXtst.so.6")
        self.x11 = x11
        self.connection = x11.connection
        self.motion_event = bind(api, "XTestFakeMotionEvent", BOOL, DISPLAY, INT, INT, INT, XID)
        self.button_event = bind(api, "XTestFakeButtonEvent", BOOL, DISPLAY, UINT, BOOL, XID)
        self.key_event = bind(api, "XTestFakeKeyEvent", BOOL, DISPLAY, UINT, BOOL, XID)
        query = bind(api, "XTestQueryExtension", BOOL, DISPLAY, *(c.POINTER(INT),) * 4)
        if not query(self.connection, *(c.byref(INT()) for _ in range(4))):
            raise OSError("The X11 display does not offer XTest input.")
        self.keysym = bind(x11.api, "XStringToKeysym", XID, c.c_char_p)
        self.keycode = bind(x11.api, "XKeysymToKeycode", c.c_ubyte, DISPLAY, XID)
        self.mapping = bind(x11.api, "XGetKeyboardMapping", c.POINTER(XID),
                            DISPLAY, c.c_ubyte, INT, c.POINTER(INT))

    def sync(self):
        self.x11.sync(self.connection, 0)

    def move(self, x, y):
        if not self.motion_event(self.connection, self.x11.screen_number, x, y, 0):
            raise OSError("The X11 pointer could not move.")

    def settle_pointer(self, x, y, *, settle_seconds=POINTER_SETTLE_SECONDS):
        self.move(x, y)
        self.sync()
        time.sleep(settle_seconds)

    def warm(self):
        self.settle_pointer(0, 0, settle_seconds=EIS_WARMUP_SECONDS)

    def button(self, number, pressed):
        if not self.button_event(self.connection, number, pressed, 0):
            raise OSError("The X11 button event failed.")

    def click(self, coordinate, *, button=1, count=1):
        self.settle_pointer(*coordinate)
        for _ in range(count):
            self.button(button, True)
            self.button(button, False)
        self.sync()

    def drag(self, start, end):
        self.settle_pointer(*start)
        self.button(1, True)
        try:
            self.sync()
            time.sleep(POINTER_SETTLE_SECONDS)
            self.settle_pointer(*end)
        finally:
            self.button(1, False)
            self.sync()

    def scroll(self, direction, amount, coordinate):
        if coordinate is not None:
            self.settle_pointer(*coordinate)
        button = SCROLL_BUTTONS[direction]
        for _ in range(amount):
            self.button(button, True)
            self.button(button, False)
        self.sync()

    def key(self, name):
        name = KEY_ALIASES.get(name.lower(), name)
        symbol = ord(name) if len(name) == 1 and name.isascii() else self.keysym(name.encode())
        code = self.keycode(self.connection, symbol)
        if not code:
            raise ValueError(f"The X11 keyboard has no key for {name!r}.")
        size = INT()
        symbols = self.mapping(self.connection, code, 1, c.byref(size))
        try:
            needs_shift = bool(symbols and size.value > 1 and symbols[0] != symbol and symbols[1] == symbol)
        finally:
            if symbols:
                self.x11.free(symbols)
        return code, needs_shift

    def chord(self, shortcut):
        names = shortcut.split("+") if shortcut != "+" else ["+"]
        codes = [self.key(name)[0] for name in names[:-1]]
        key, shift = self.key(names[-1])
        if shift:
            shift_code, _ = self.key("shift")
            if shift_code not in codes:
                codes.append(shift_code)
        return (*codes, key)

    def send_keys(self, codes):
        pressed = []
        try:
            for code in codes:
                if not self.key_event(self.connection, code, True, 0):
                    raise OSError("The X11 key event failed.")
                pressed.append(code)
        finally:
            for code in reversed(pressed):
                self.key_event(self.connection, code, False, 0)

    def press_key(self, shortcut):
        self.send_keys(self.chord(shortcut))
        self.sync()

    def type_text(self, text):
        chords = [self.chord(TEXT_KEYS.get(char, char)) for char in text]
        for chord in chords:
            self.send_keys(chord)
        self.sync()


class X11Display:
    """Confine Xlib's fatal display-disconnect behavior to its own process."""

    def __init__(self, display, env):
        self.display = display
        self.env = env

    def request(self, operation, **arguments):
        if not self.display:
            raise OSError("An X11 display is unavailable.")
        process = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", "-m", "operating_system.linux.x11", self.display, operation],
            input=json.dumps(arguments).encode(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            cwd=Path(__file__).resolve().parents[2], env=self.env, timeout=X11_TIMEOUT_SECONDS,
        )
        if process.returncode != 0:
            raise OSError("The X11 display closed during the operation.")
        reply = json.loads(process.stdout)
        if "error" in reply:
            raise OSError(reply["error"])
        return reply["result"]

    def list_windows(self):
        return self.request("list_windows")

    def occlusion_windows(self):
        return self.request("occlusion_windows")

    def pointer_position(self):
        point = self.request("pointer_position")
        return tuple(point) if point is not None else None

    def window_state(self):
        found = self.request("window_state")
        pointer = found["pointer"]
        return {
            "windows": found["windows"],
            "stacking": found["stacking"],
            "pointer": tuple(pointer) if pointer is not None else None,
        }

    def focus_window(self, window_id):
        return self.request("focus_window", window_id=window_id)

    def bounds(self):
        return Bounds(*self.request("bounds"))

    def capture(self, *, screen=False, window_id=None):
        found = self.request("capture", screen=screen, window_id=window_id)
        return RawCapture(base64.b64decode(found["png"]), Bounds(**found["bounds"]))

    def warm(self):
        self.request("warm")

    def click(self, coordinate, *, button=1, count=1):
        self.request("click", coordinate=coordinate, button=button, count=count)

    def drag(self, start, end):
        self.request("drag", start=start, end=end)

    def scroll(self, direction, amount, coordinate):
        self.request("scroll", direction=direction, amount=amount, coordinate=coordinate)

    def type_text(self, text):
        self.request("type_text", text=text)

    def press_key(self, shortcut):
        self.request("press_key", shortcut=shortcut)


def worker(display, operation, arguments):
    x11 = X11(display)
    try:
        if operation == "check":
            return True
        if operation == "bounds":
            box = x11.bounds()
            return [box.x, box.y, box.width, box.height]
        if operation == "capture":
            raw = x11.capture(**arguments)
            box = raw.bounds
            return {"png": base64.b64encode(raw.png).decode(),
                    "bounds": {"x": box.x, "y": box.y, "width": box.width, "height": box.height}}
        if operation == "window_state":
            return x11.window_state()
        if operation in ("list_windows", "occlusion_windows", "pointer_position", "focus_window"):
            return getattr(x11, operation)(**arguments)
        if operation in ("warm", "click", "drag", "scroll", "type_text", "press_key"):
            return getattr(x11.input(), operation)(**arguments)
        raise ValueError("Unknown X11 operation.")
    finally:
        x11.close()


if __name__ == "__main__":
    try:
        answer = {"result": worker(sys.argv[1], sys.argv[2], json.load(sys.stdin))}
    except (OSError, ValueError) as error:
        answer = {"error": str(error)}
    print(json.dumps(answer))
