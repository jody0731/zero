"""Verify native framework bridging on Mac without asking for personal desktop access."""

import io
from types import SimpleNamespace

import pytest
from PIL import Image
import Quartz
import ScreenCaptureKit

from operating_system.display import Bounds, DisplayGeometryChanged, png_bytes
from operating_system.macos import desktop


def test_framework_and_noninteractive_keyboard(monkeypatch):
    import ApplicationServices
    assert callable(ApplicationServices.AXIsProcessTrusted)
    assert callable(Quartz.CGGetActiveDisplayList)
    assert callable(ScreenCaptureKit.SCScreenshotManager.captureImageWithFilter_configuration_completionHandler_)
    assert callable(ScreenCaptureKit.SCShareableContent
                    .getShareableContentExcludingDesktopWindows_onScreenWindowsOnly_completionHandler_)
    assert desktop.reply(lambda finish: finish(34, None)) == 34
    with pytest.raises(OSError, match="test failure"):
        desktop.reply(lambda finish: finish(None, "test failure"))
    with pytest.raises(TimeoutError):
        desktop.reply(lambda finish: None, timeout=0.01)
    assert desktop.key_sequence("Cmd+Shift+Right") == ["meta", "shift", "right"]
    assert desktop.key_sequence("Ctrl++") == ["ctrl", "shift", "="]
    events = []
    monkeypatch.setattr(desktop, "post", events.append)
    surface = desktop.LiveDesktop()
    surface.press_key("cmd+return")
    assert [Quartz.CGEventGetIntegerValueField(item, Quartz.kCGKeyboardEventKeycode)
            for item in events] == [55, 36, 36, 55]
    assert Quartz.CGEventGetFlags(events[1]) & Quartz.kCGEventFlagMaskCommand
    surface.type_text("Ω🙂")
    assert len(events) == 8
    with pytest.raises(ValueError):
        surface.press_key("not-a-key")


def test_stitched_screens_and_failed_capture_are_explicit(monkeypatch):
    area = {1: Bounds(-180, -20, 180, 90), 5: Bounds(0, 0, 120, 70)}
    display = desktop.LiveDesktop()
    monkeypatch.setattr(desktop, "displays", lambda: area)
    with pytest.raises(DisplayGeometryChanged):
        display.click((1, 1), expected_bounds=area[1])
    monkeypatch.setattr(desktop, "live_choices", lambda env: ("", ""))
    with pytest.raises(PermissionError):
        display.capture_raw("screen")
    monkeypatch.setattr(desktop, "live_choices", lambda env: ("screen", ""))
    screens = [SimpleNamespace(displayID=lambda n=n: n) for n in (1, 5)]
    monkeypatch.setattr(desktop, "reply", lambda send: SimpleNamespace(displays=lambda: screens))
    monkeypatch.setattr(desktop, "grab", lambda screen, box: png_bytes(
        Image.new("RGB", (box.width * 2, box.height * 2), "red" if screen.displayID() == 1 else "blue")))
    captured = display.capture_raw("all_displays")
    assert captured.bounds == Bounds(-180, -20, 300, 90)
    image = Image.open(io.BytesIO(captured.png))
    assert image.getpixel((0, 30)) == (255, 0, 0)
    assert image.getpixel((280, 30)) == (0, 0, 255)
