"""ScreenCaptureKit pixels and CoreGraphics input in top-left logical display coordinates."""

import io
import os
import threading

from operating_system.display import (
    Bounds, DisplayGeometryChanged, LiveSurface, RawCapture, png_bytes, shortcut_parts, virtual_choices,
)


def live_choices(env):
    import ApplicationServices as access
    import Quartz as graphics
    import ScreenCaptureKit as capture

    ready = hasattr(capture, "SCScreenshotManager") and graphics.CGPreflightScreenCaptureAccess()
    return ("ScreenCaptureKit" if ready else "", "CoreGraphics" if access.AXIsProcessTrusted() else "")


def displays():
    import Quartz as graphics

    error, active, count = graphics.CGGetActiveDisplayList(64, None, None)
    if error or not count:
        raise OSError("No active displays.")
    result = {}
    for identifier in active[:count]:
        area = graphics.CGDisplayBounds(identifier)
        result[int(identifier)] = Bounds(round(area.origin.x), round(area.origin.y),
                                         round(area.size.width), round(area.size.height))
    return result


def union(areas):
    x, y = min(area.x for area in areas), min(area.y for area in areas)
    return Bounds(x, y, max(area.x + area.width for area in areas) - x,
                  max(area.y + area.height for area in areas) - y)


def reply(send, timeout=8):
    """Hold the completion handler through the asynchronous framework call."""
    event = threading.Event()
    result = []

    def finish(value, error):
        result.append((value, error))
        event.set()

    send(finish)
    if not event.wait(timeout):
        raise TimeoutError("Screen capture timed out.")
    value, error = result[0]
    if error is not None or value is None:
        raise OSError(f"Screen capture failed: {error}")
    return value


def grab(display, area):
    import AppKit
    import ScreenCaptureKit as capture

    source = capture.SCContentFilter.alloc().initWithDisplay_excludingWindows_(display, [])
    config = capture.SCStreamConfiguration.alloc().init()
    scale = source.pointPixelScale()
    config.setWidth_(round(area.width * scale))
    config.setHeight_(round(area.height * scale))
    config.setShowsCursor_(True)
    image = reply(lambda done: capture.SCScreenshotManager.captureImageWithFilter_configuration_completionHandler_(
        source, config, done,
    ))
    bitmap = AppKit.NSBitmapImageRep.alloc().initWithCGImage_(image)
    return bytes(bitmap.representationUsingType_properties_(AppKit.NSBitmapImageFileTypePNG, {}))


KEYS = {
    **dict(zip("asdfhgzxcv", range(10))),
    **dict(zip("bqweryt", range(11, 18))),
    **dict(zip("123465=97-80]ou[ip", range(18, 36))),
    **dict(zip("lj'k;\\,/nm.", range(37, 48))),
    "enter": 36, "tab": 48, "space": 49, "\x60": 50, "backspace": 51, "esc": 53,
    "meta": 55, "shift": 56, "alt": 58, "ctrl": 59, "home": 115, "pageup": 116,
    "delete": 117, "end": 119, "pagedown": 121, "left": 123, "right": 124, "down": 125, "up": 126,
    **{f"f{index}": code for index, code in enumerate((122, 120, 99, 118, 96, 97, 98, 100, 101, 109, 103, 111), 1)},
}


def key_sequence(shortcut):
    result = []
    for name in shortcut_parts(shortcut):
        if name == "+":
            if "shift" not in result:
                result.append("shift")
            name = "="
        if name not in KEYS:
            raise ValueError(f"Unknown keyboard shortcut {shortcut!r}.")
        result.append(name)
    return result


def post(event):
    import ApplicationServices as access
    import Quartz as graphics
    if not access.AXIsProcessTrusted():
        raise PermissionError("Desktop input needs Accessibility access for ZERO.")
    if event is None:
        raise OSError("The desktop could not create an input event.")
    graphics.CGEventPost(graphics.kCGHIDEventTap, event)


class LiveDesktop(LiveSurface):
    @classmethod
    def is_available(cls):
        try:
            return bool(displays())
        except OSError:
            return False

    def bounds(self):
        return union(displays().values())

    def pointer_position(self):
        import Quartz as graphics
        point = graphics.CGEventGetLocation(graphics.CGEventCreate(None))
        return round(point.x), round(point.y)

    def window_state(self):
        import AppKit
        import Quartz as graphics
        front = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
        owner = front.processIdentifier() if front else None
        options = graphics.kCGWindowListOptionOnScreenOnly | graphics.kCGWindowListExcludeDesktopElements
        found = graphics.CGWindowListCopyWindowInfo(options, graphics.kCGNullWindowID)
        if found is None:
            raise OSError("No desktop window list is available.")
        windows, stacking, active = [], [], False
        for item in found:
            layer = int(item[graphics.kCGWindowLayer])
            if layer < 0 or item.get(graphics.kCGWindowAlpha, 1) == 0:
                continue
            area = item[graphics.kCGWindowBounds]
            if area["Width"] < 1 or area["Height"] < 1:
                continue
            pid = int(item[graphics.kCGWindowOwnerPID])
            selected = not active and owner == pid and layer == 0
            active |= selected
            window = {
                "id": str(item[graphics.kCGWindowNumber]), "pid": pid,
                "app": str(item.get(graphics.kCGWindowOwnerName, "")),
                "title": str(item.get(graphics.kCGWindowName, "")), "active": selected,
                "x": round(area["X"]), "y": round(area["Y"]),
                "width": round(area["Width"]), "height": round(area["Height"]),
            }
            stacking.append(window)
            if layer == 0:
                windows.append(window)
        return {"windows": windows[::-1], "stacking": stacking[::-1], "pointer": self.pointer_position()}

    def list_windows(self):
        return self.window_state()["windows"]

    def focus_window(self, window_id):
        import AppKit
        import ApplicationServices as access
        target = next((item for item in self.list_windows() if item["id"] == window_id), None)
        if not target:
            return False
        if not access.AXIsProcessTrusted():
            raise PermissionError("Window focus needs Accessibility access for ZERO.")
        app = AppKit.NSRunningApplication.runningApplicationWithProcessIdentifier_(target["pid"])
        application = access.AXUIElementCreateApplication(target["pid"])
        status, windows = access.AXUIElementCopyAttributeValue(application, access.kAXWindowsAttribute, None)
        if status or not app:
            return False
        matches = []
        for item in windows:
            error, title = access.AXUIElementCopyAttributeValue(item, access.kAXTitleAttribute, None)
            if not error and title == target["title"]:
                matches.append(item)
        if len(matches) != 1:
            return False
        if not app.activateWithOptions_(AppKit.NSApplicationActivateIgnoringOtherApps):
            return False
        if access.AXUIElementPerformAction(matches[0], access.kAXRaiseAction):
            return False
        return any(item["active"] and item["id"] == window_id for item in self.list_windows())

    def capture_raw(self, scope, *, window_id=None):
        import ScreenCaptureKit as capture
        from PIL import Image

        if not live_choices(os.environ)[0]:
            raise PermissionError("Desktop capture needs Screen Recording access for ZERO.")
        content = reply(lambda done: capture.SCShareableContent
                        .getShareableContentExcludingDesktopWindows_onScreenWindowsOnly_completionHandler_(
                            False, True, done))
        available = {int(display.displayID()): display for display in content.displays()}
        areas = displays()
        if not set(areas).issubset(available):
            raise DisplayGeometryChanged()
        if scope == "screen":
            point = self.pointer_position()
            areas = {key: area for key, area in areas.items() if area.contains(*point)}
            if not areas:
                raise DisplayGeometryChanged()
        if len(areas) == 1:
            key, area = next(iter(areas.items()))
            return RawCapture(grab(available[key], area), area)
        total = union(areas.values())
        with Image.new("RGB", (total.width, total.height)) as output:
            for key, area in areas.items():
                with Image.open(io.BytesIO(grab(available[key], area))) as image:
                    scaled = image.resize((area.width, area.height), Image.Resampling.LANCZOS)
                    output.paste(scaled, (area.x - total.x, area.y - total.y))
            return RawCapture(png_bytes(output), total)

    def mouse(self, kind, point, *, count=1):
        import Quartz as graphics
        event_type = {
            "move": graphics.kCGEventMouseMoved, "drag": graphics.kCGEventLeftMouseDragged,
            "left_down": graphics.kCGEventLeftMouseDown, "left_up": graphics.kCGEventLeftMouseUp,
            "right_down": graphics.kCGEventRightMouseDown, "right_up": graphics.kCGEventRightMouseUp,
        }[kind]
        button = graphics.kCGMouseButtonRight if kind.startswith("right") else graphics.kCGMouseButtonLeft
        event = graphics.CGEventCreateMouseEvent(None, event_type, point, button)
        graphics.CGEventSetIntegerValueField(event, graphics.kCGMouseEventClickState, count)
        post(event)

    def wheel(self, direction, amount):
        import Quartz as graphics
        vertical = amount * ((direction == "up") - (direction == "down"))
        horizontal = amount * ((direction == "left") - (direction == "right"))
        post(graphics.CGEventCreateScrollWheelEvent(None, graphics.kCGScrollEventUnitLine, 2,
                                                  vertical, horizontal))

    def type_text(self, text):
        import Quartz as graphics
        for character in text:
            length = len(character.encode("utf-16-le")) // 2
            for down in (True, False):
                event = graphics.CGEventCreateKeyboardEvent(None, 0, down)
                graphics.CGEventKeyboardSetUnicodeString(event, length, character)
                post(event)

    def press_key(self, key):
        import Quartz as graphics
        flags = {"meta": graphics.kCGEventFlagMaskCommand, "ctrl": graphics.kCGEventFlagMaskControl,
                 "shift": graphics.kCGEventFlagMaskShift, "alt": graphics.kCGEventFlagMaskAlternate}
        pressed = []
        mask = 0
        try:
            for name in key_sequence(key):
                mask |= flags.get(name, 0)
                event = graphics.CGEventCreateKeyboardEvent(None, KEYS[name], True)
                graphics.CGEventSetFlags(event, mask)
                post(event)
                pressed.append(name)
        finally:
            for name in reversed(pressed):
                mask &= ~flags.get(name, 0)
                event = graphics.CGEventCreateKeyboardEvent(None, KEYS[name], False)
                graphics.CGEventSetFlags(event, mask)
                post(event)
