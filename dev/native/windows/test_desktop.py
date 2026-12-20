"""Exercise Win32 structure layout and native event planning without issuing user input."""

import ctypes
from ctypes import wintypes

import pytest

from operating_system.display import Bounds, DisplayGeometryChanged
from operating_system.windows import desktop


def test_high_dpi_geometry_and_input_abi(monkeypatch):
    assert ctypes.sizeof(desktop.Input) == (40 if ctypes.sizeof(wintypes.HANDLE) == 8 else 28)
    display = desktop.LiveDesktop()
    assert display.bounds().width > 0
    assert desktop.virtual_keys("Ctrl+Shift+Left") == [17, 16, 37]
    with pytest.raises(ValueError):
        desktop.virtual_keys("no-such-key")
    events = []
    monkeypatch.setattr(desktop, "submit", lambda *items: events.extend(items))
    area = Bounds(-100, -60, 2200, 990)
    monkeypatch.setattr(display, "bounds", lambda: area)
    with pytest.raises(DisplayGeometryChanged):
        display.click((1, 1), expected_bounds=Bounds(0, 0, 200, 100))
    assert not events
    display.double_click((-100, -60), expected_bounds=area)
    assert [item.event.mouse.flags for item in events] == [0xC001, 2, 4, 2, 4]
    assert events[0].event.mouse.x == events[0].event.mouse.y == 0
    display.scroll("right", 2, (2099, 929))
    assert events[-2].event.mouse.x == events[-2].event.mouse.y == 65535
    assert events[-1].event.mouse.data == 240 and events[-1].event.mouse.flags == 0x1000
    display.type_text("Ω🙂")
    assert [item.event.key.scan for item in events[-6::2]] == [937, 0xd83d, 0xde42]
    display.press_key("ctrl+enter")
    assert [(item.event.key.key, item.event.key.flags) for item in events[-4:]] == [
        (17, 0), (13, 0), (13, 2), (17, 2),
    ]


def test_capture_maps_a_negative_origin_without_reading_the_host(monkeypatch):
    from PIL import Image, ImageGrab
    display = desktop.LiveDesktop()
    area = Bounds(-44, -10, 72, 24)
    monkeypatch.setattr(display, "bounds", lambda: area)

    def grab(*, bbox, all_screens, include_layered_windows):
        assert bbox == (-44, -10, 28, 14) and all_screens and include_layered_windows
        return Image.new("RGB", (72, 24), "orange")

    monkeypatch.setattr(ImageGrab, "grab", grab)
    result = display.capture_raw("all_displays")
    assert result.bounds == area and result.png.startswith(b"\x89PNG")
