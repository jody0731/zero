"""Linux virtual input events for a live Wayland desktop."""

import fcntl
import os
import struct
import time

INPUT_DEVICE = "/dev/uinput"
INPUT_READY_SECONDS = 0.3

EV_SYN, EV_KEY, EV_REL, EV_ABS = range(4)
ABS_X, ABS_Y = 0, 1
REL_HWHEEL, REL_WHEEL = 6, 8
BUTTON_CODES = {1: 0x110, 2: 0x112, 3: 0x111}
KEY_CODES = {
    "escape": 1, "esc": 1, "backspace": 14, "tab": 15, "return": 28, "enter": 28,
    "ctrl": 29, "control": 29, "shift": 42, "alt": 56, "space": 57,
    "home": 102, "up": 103, "pageup": 104, "left": 105, "right": 106,
    "end": 107, "down": 108, "pagedown": 109, "insert": 110, "delete": 111,
    "super": 125, "meta": 125,
    **{f"f{i}": 58 + i for i in range(1, 11)}, "f11": 87, "f12": 88,
}
CHAR_CODES = {
    **dict(zip("1234567890-=", range(2, 14))),
    **dict(zip("qwertyuiop[]", range(16, 28))),
    **dict(zip("asdfghjkl;\x27\x60", range(30, 42))),
    **dict(zip("\\zxcvbnm,./", range(43, 54))),
    " ": 57, "\b": 14, "\t": 15, "\n": 28, "\r": 28, "\x1b": 1, "\x7f": 111,
}
SHIFTED = dict(zip('!@#$%^&*()_+{}:"~|<>?', "1234567890-=[];\x27\x60\\,./"))
INPUT_EVENT = struct.Struct("@llHHi")
DEVICE_SETUP = struct.Struct("=HHHH80sI")
AXIS_SETUP = struct.Struct("=H2xiiiiii")


def ioctl_number(number, size_bytes=0):
    return (0x40000000 | (size_bytes << 16) if size_bytes else 0) | (ord("U") << 8) | number


UI_DEV_CREATE = ioctl_number(1)
UI_DEV_DESTROY = ioctl_number(2)
UI_DEV_SETUP = ioctl_number(3, DEVICE_SETUP.size)
UI_ABS_SETUP = ioctl_number(4, AXIS_SETUP.size)
UI_SET_EVBIT = ioctl_number(100, 4)
UI_SET_KEYBIT = ioctl_number(101, 4)
UI_SET_RELBIT = ioctl_number(102, 4)
UI_SET_ABSBIT = ioctl_number(103, 4)
UI_SET_PROPBIT = ioctl_number(110, 4)


def key_codes(name):
    if name.lower() in KEY_CODES:
        return (KEY_CODES[name.lower()],)
    if len(name) == 1 and (base := SHIFTED.get(name, name.lower())) in CHAR_CODES:
        code = CHAR_CODES[base]
        return (KEY_CODES["shift"], code) if name != base else (code,)
    raise ValueError(f"The live keyboard has no key for {name!r}.")


class UInput:
    def __init__(self, bounds, *, open_device=None, ioctl=None, write=None, close=None, wait=None):
        self.bounds = bounds
        self.ioctl = fcntl.ioctl if ioctl is None else ioctl
        self.write = os.write if write is None else write
        self.close_fd = os.close if close is None else close
        open_device = os.open if open_device is None else open_device
        wait = time.sleep if wait is None else wait
        self.fd = open_device(INPUT_DEVICE, os.O_WRONLY | os.O_NONBLOCK | os.O_CLOEXEC)
        created = False
        try:
            for event in (EV_KEY, EV_REL, EV_ABS):
                self.ioctl(self.fd, UI_SET_EVBIT, event)
            for code in sorted({*KEY_CODES.values(), *CHAR_CODES.values(), *BUTTON_CODES.values()}):
                self.ioctl(self.fd, UI_SET_KEYBIT, code)
            for axis in (REL_HWHEEL, REL_WHEEL):
                self.ioctl(self.fd, UI_SET_RELBIT, axis)
            # INPUT_PROP_POINTER tells the compositor the absolute axes are indirect.
            self.ioctl(self.fd, UI_SET_PROPBIT, 0)
            for axis, extent in ((ABS_X, bounds.width), (ABS_Y, bounds.height)):
                self.ioctl(self.fd, UI_SET_ABSBIT, axis)
                self.ioctl(self.fd, UI_ABS_SETUP, AXIS_SETUP.pack(axis, 0, 0, extent - 1, 0, 0, 0))
            self.ioctl(self.fd, UI_DEV_SETUP, DEVICE_SETUP.pack(0x06, 0, 0, 1, b"ZERO desktop", 0))
            self.ioctl(self.fd, UI_DEV_CREATE)
            created = True
            wait(INPUT_READY_SECONDS)
        except BaseException:
            if created:
                self.close()
            else:
                self.close_fd(self.fd)
                self.fd = None
            raise

    def close(self):
        if self.fd is not None:
            try:
                self.ioctl(self.fd, UI_DEV_DESTROY)
            finally:
                self.close_fd(self.fd)
                self.fd = None

    def emit(self, *events):
        packet = b"".join(INPUT_EVENT.pack(0, 0, *event) for event in (*events, (EV_SYN, 0, 0)))
        if self.write(self.fd, packet) != len(packet):
            raise OSError("The live desktop received an incomplete input event.")

    def move(self, coordinate):
        x, y = coordinate
        x -= self.bounds.x
        y -= self.bounds.y
        if not (0 <= x < self.bounds.width and 0 <= y < self.bounds.height):
            raise ValueError("The coordinates are outside the live desktop.")
        self.emit((EV_ABS, ABS_X, x), (EV_ABS, ABS_Y, y))

    def click(self, coordinate, *, button=1, count=1):
        self.move(coordinate)
        code = BUTTON_CODES[button]
        for _ in range(count):
            self.emit((EV_KEY, code, 1))
            self.emit((EV_KEY, code, 0))

    def drag(self, start, end):
        self.move(start)
        code = BUTTON_CODES[1]
        self.emit((EV_KEY, code, 1))
        try:
            self.move(end)
        finally:
            self.emit((EV_KEY, code, 0))

    def scroll(self, direction, amount, coordinate):
        if coordinate is not None:
            self.move(coordinate)
        axis = REL_HWHEEL if direction in ("left", "right") else REL_WHEEL
        self.emit((EV_REL, axis, -amount if direction in ("left", "down") else amount))

    def send_keys(self, codes):
        self.emit(*((EV_KEY, code, 1) for code in codes))
        self.emit(*((EV_KEY, code, 0) for code in reversed(codes)))

    def type_text(self, text):
        chords = [key_codes(char) for char in text]
        for codes in chords:
            self.send_keys(codes)

    def press_key(self, shortcut):
        names = shortcut.split("+") if shortcut != "+" else ["+"]
        codes = tuple(dict.fromkeys(code for name in names for code in key_codes(name)))
        self.send_keys(codes)
