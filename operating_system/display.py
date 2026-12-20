"""Display geometry, capture bytes and operations shared by native desktop implementations."""

from abc import ABC, abstractmethod
from dataclasses import dataclass
import io

# The environment's pointers to sockets and displays the box hides
POINTERS = (
    "DBUS_SESSION_BUS_ADDRESS", "SSH_AUTH_SOCK", "GPG_AGENT_INFO", "DISPLAY",
    "WAYLAND_DISPLAY", "XAUTHORITY", "XDG_RUNTIME_DIR", "TMUX", "TMUX_PANE",
    "STY",
)


@dataclass(frozen=True, slots=True)
class Bounds:
    x: int
    y: int
    width: int
    height: int

    def contains(self, x, y):
        return self.x <= x < self.x + self.width and self.y <= y < self.y + self.height

    def encloses(self, other):
        return (self.x <= other.x and self.y <= other.y
                and self.x + self.width >= other.x + other.width
                and self.y + self.height >= other.y + other.height)

    def overlaps(self, other):
        return (max(self.x, other.x) < min(self.x + self.width, other.x + other.width)
                and max(self.y, other.y) < min(self.y + self.height, other.y + other.height))

    def intersection(self, other):
        x, y = max(self.x, other.x), max(self.y, other.y)
        right = min(self.x + self.width, other.x + other.width)
        bottom = min(self.y + self.height, other.y + other.height)
        if right <= x or bottom <= y:
            raise ValueError("The capture area is outside the display.")
        return Bounds(x, y, right - x, bottom - y)


@dataclass(frozen=True, slots=True)
class RawCapture:
    png: bytes
    bounds: Bounds


def png_bytes(image):
    output = io.BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


class DisplayGeometryChanged(ValueError):
    def __init__(self):
        super().__init__("The display geometry changed; capture again before sending pointer input.")


class DesktopBackend(ABC):
    """Window, pixel and input operations on one desktop surface."""

    @classmethod
    @abstractmethod
    def is_available(cls): ...

    @abstractmethod
    def start(self): ...

    @abstractmethod
    def close(self): ...

    @abstractmethod
    def list_windows(self): ...

    def occlusion_windows(self):
        return self.list_windows()

    def pointer_position(self):
        return None

    def window_state(self):
        windows = self.list_windows()
        stacking = (
            self.occlusion_windows()
            if type(self).occlusion_windows is not DesktopBackend.occlusion_windows
            else windows
        )
        return {"windows": windows, "stacking": stacking, "pointer": self.pointer_position()}

    @abstractmethod
    def focus_window(self, window_id): ...

    @abstractmethod
    def bounds(self): ...

    @abstractmethod
    def capture_raw(self, scope, *, window_id=None): ...

    @abstractmethod
    def click(self, coordinate, *, expected_bounds=None): ...

    @abstractmethod
    def double_click(self, coordinate, *, expected_bounds=None): ...

    @abstractmethod
    def right_click(self, coordinate, *, expected_bounds=None): ...

    @abstractmethod
    def drag(self, start, end, *, expected_bounds=None): ...

    @abstractmethod
    def scroll(self, direction, amount, coordinate=None, *, expected_bounds=None): ...

    @abstractmethod
    def type_text(self, text): ...

    @abstractmethod
    def press_key(self, key): ...

    @abstractmethod
    def launch(self, command, *, sandbox): ...


def virtual_choices():
    """Backends with a virtual display supply their own list."""
    return ()


class LiveSurface(DesktopBackend):
    """Pointer geometry and gesture ordering shared by the native input APIs."""

    def __init__(self, *, environment=None):
        self.environment = environment

    def start(self):
        if not self.is_available():
            raise OSError("There is no interactive desktop in this login session.")

    def close(self):
        pass

    def launch(self, command, *, sandbox):
        raise ValueError("GUI apps launch on the virtual desktop.")

    @abstractmethod
    def mouse(self, kind, point, *, count=1): ...

    @abstractmethod
    def wheel(self, direction, amount): ...

    def check_points(self, expected, *points):
        bounds = self.bounds()
        if expected is not None and expected != bounds:
            raise DisplayGeometryChanged()
        if any(not bounds.contains(*point) for point in points):
            raise ValueError("The coordinates are outside the desktop.")

    def _click(self, coordinate, expected, *, button="left", count=1):
        self.check_points(expected, coordinate)
        self.mouse("move", coordinate)
        for index in range(1, count + 1):
            self.mouse(button + "_down", coordinate, count=index)
            self.mouse(button + "_up", coordinate, count=index)

    def click(self, coordinate, *, expected_bounds=None):
        self._click(coordinate, expected_bounds)

    def double_click(self, coordinate, *, expected_bounds=None):
        self._click(coordinate, expected_bounds, count=2)

    def right_click(self, coordinate, *, expected_bounds=None):
        self._click(coordinate, expected_bounds, button="right")

    def drag(self, start, end, *, expected_bounds=None):
        import time
        self.check_points(expected_bounds, start, end)
        self.mouse("move", start)
        self.mouse("left_down", start)
        point = start
        try:
            for index in range(1, 13):
                point = tuple(a + round((b - a) * index / 12) for a, b in zip(start, end))
                self.mouse("drag", point)
                time.sleep(0.008)
        finally:
            self.mouse("left_up", point)

    def scroll(self, direction, amount, coordinate=None, *, expected_bounds=None):
        self.check_points(expected_bounds, coordinate if coordinate is not None else self.pointer_position())
        if coordinate is not None:
            self.mouse("move", coordinate)
        self.wheel(direction, amount)


def shortcut_parts(key):
    if not key:
        raise ValueError("A shortcut needs a key.")
    parts = key.casefold().split("+")
    if parts[-1] == "" and key.endswith("+"):
        parts = [*parts[:-2], "+"]
    names = {"control": "ctrl", "return": "enter", "command": "meta", "win": "meta",
             "option": "alt", "cmd": "meta", "escape": "esc", "del": "delete"}
    return [names.get(part, part) for part in parts]
