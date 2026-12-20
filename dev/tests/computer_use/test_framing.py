"""Capture scopes retain the display mapping at every detail preset."""

import io

import pytest
from PIL import Image

from components.computer_use.framing import Bounds, FrameDeduplicator, RawCapture, frame_capture, png_bytes


@pytest.mark.parametrize(("scope", "crop"), [
    ("window", Bounds(20, 50, 1503, 803)),
    ("region", Bounds(-110, 20, 973, 423)),
    ("screen", None),
    ("all_displays", None),
    ("viewport", None),
    ("element", Bounds(25, 70, 333, 189)),
    ("full_page", None),
])
@pytest.mark.parametrize(("detail", "limit"), [("low", 800), ("standard", 1440), ("high", None)])
def test_scope_and_detail_map_capture_pixels(scope, crop, detail, limit):
    canvas = Bounds(-200, -100, 1701, 837)
    raw = RawCapture(png_bytes(Image.new("RGB", (canvas.width, canvas.height), "#345678")), canvas)
    native, png, frame = frame_capture(raw, scope, detail, crop=crop)
    bounds = canvas if crop is None else canvas.intersection(crop)
    assert (frame.origin_x, frame.origin_y) == (bounds.x, bounds.y)
    assert (frame.logical_width, frame.logical_height) == (bounds.width, bounds.height)
    assert frame.to_display(0, 0) == (bounds.x, bounds.y)
    x, y = (frame.image_width - 1, frame.image_height - 1)
    assert frame.to_display(x, y) == (
        bounds.x + int(x / frame.scale_x), bounds.y + int(y / frame.scale_y),
    )
    with Image.open(io.BytesIO(png)) as image:
        assert image.size == (frame.image_width, frame.image_height)
    edge = max(bounds.width, bounds.height)
    assert max(frame.image_width, frame.image_height) == (edge if limit is None else min(limit, edge))
    if limit is None or edge <= limit:
        assert native == png
    with pytest.raises(ValueError, match="outside the latest capture"):
        frame.to_display(frame.image_width, 0)


def test_high_keeps_native_5120_pixels_and_standard_keeps_1440_pixels():
    for width, detail in ((5120, "high"), (1440, "standard"), (799, "low")):
        pixels = png_bytes(Image.new("RGB", (width, 1440 if width == 5120 else 360)))
        raw = RawCapture(pixels, Bounds(0, 0, width, 1440 if width == 5120 else 360))
        _, png, frame = frame_capture(raw, "screen", detail)
        assert png == pixels
        assert frame.image_width == width


def test_logical_and_native_pixels_can_have_different_scales():
    image = Image.new("RGB", (400, 200), "white")
    image.paste("red", (100, 50, 260, 150))
    raw = RawCapture(png_bytes(image), Bounds(-150, -25, 200, 100))
    _, png, frame = frame_capture(raw, "window", "high", crop=Bounds(-100, 0, 80, 50))
    assert (frame.scale_x, frame.scale_y) == (2, 2)
    assert frame.to_display(48, 80) == (-76, 40)
    with Image.open(io.BytesIO(png)) as cropped:
        assert cropped.size == (160, 100)
        assert cropped.getpixel((48, 80)) == (255, 0, 0)


def test_dedup_two_omissions_then_pixels_and_fresh_or_changes_reset_the_streak():
    dedup = FrameDeduplicator()
    args = ("tab", "viewport", "standard", b"image")
    assert [dedup.omit(*args) for _ in range(7)] == [False, True, True, False, True, True, False]
    assert not dedup.omit(*args, fresh=True)
    assert dedup.omit(*args)
    for i, changed in enumerate(("new tab", "region", "low", b"new image")):
        different = (*args[:i], changed, *args[i + 1:])
        assert not dedup.omit(*different)
        assert dedup.omit(*different)
        assert not dedup.omit(*args)
    assert not FrameDeduplicator().omit(*args)
