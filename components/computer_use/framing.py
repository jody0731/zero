"""Crop screenshots in logical space, preserve their pixel mapping, and deduplicate."""

import base64
import hashlib
import io
import json
from dataclasses import asdict, dataclass

from operating_system.display import Bounds, RawCapture, png_bytes

DETAIL_EDGES = {"standard": 1440, "high": None, "low": 800}
MAX_DEDUP_STREAK = 2


@dataclass(frozen=True, slots=True)
class CaptureFrame:
    origin_x: int
    origin_y: int
    logical_width: int
    logical_height: int
    image_width: int
    image_height: int
    scale_x: float
    scale_y: float
    scope: str
    detail: str

    def to_display(self, x, y):
        if not (0 <= x < self.image_width and 0 <= y < self.image_height):
            raise ValueError("The coordinates are outside the latest capture.")
        return (
            self.origin_x + min(int(x / self.scale_x), self.logical_width - 1),
            self.origin_y + min(int(y / self.scale_y), self.logical_height - 1),
        )

    def fields(self):
        return asdict(self)


def preview_frame(data, size):
    """A transient display image independent of agent coordinates and attachment storage."""
    from PIL import Image

    with Image.open(io.BytesIO(data)) as image:
        image.thumbnail((size, size))
        output = io.BytesIO()
        image.convert("RGB").save(output, "JPEG", quality=82)
        return {"width": image.width, "height": image.height,
                "jpeg": base64.b64encode(output.getvalue()).decode("ascii")}


def frame_capture(raw, scope, detail, *, crop=None):
    """Return the cropped native PNG, delivered PNG, and its logical mapping."""
    from PIL import Image

    bounds = raw.bounds if crop is None else raw.bounds.intersection(crop)
    with Image.open(io.BytesIO(raw.png)) as source:
        image = source
        native = raw.png
        if bounds != raw.bounds:
            left = bounds.x - raw.bounds.x
            top = bounds.y - raw.bounds.y
            scale_x = source.width / raw.bounds.width
            scale_y = source.height / raw.bounds.height
            x = round(left * scale_x)
            y = round(top * scale_y)
            right = max(x + 1, round((left + bounds.width) * scale_x))
            bottom = max(y + 1, round((top + bounds.height) * scale_y))
            image = source.crop((x, y, right, bottom))
            native = png_bytes(image)
        edge = DETAIL_EDGES[detail]
        longest = max(image.size)
        delivered = native
        if edge is not None and longest > edge:
            size = tuple(max(1, round(length * edge / longest)) for length in image.size)
            image = image.resize(size, Image.Resampling.LANCZOS)
            delivered = png_bytes(image)
        frame = CaptureFrame(
            bounds.x, bounds.y, bounds.width, bounds.height, image.width, image.height,
            image.width / bounds.width, image.height / bounds.height, scope, detail,
        )
    return native, delivered, frame


class FrameDeduplicator:
    """Track the last delivered frame and at most two consecutive omissions."""

    def __init__(self):
        self.digest = None
        self.streak = 0

    def omit(self, target_key, scope, detail, raw_bytes, *, fresh=False):
        digest = hashlib.sha256()
        digest.update(json.dumps((target_key, scope, detail)).encode())
        digest.update(b"\0")
        digest.update(raw_bytes)
        key = digest.digest()
        if not fresh and key == self.digest and self.streak < MAX_DEDUP_STREAK:
            self.streak += 1
            return True
        self.digest = key
        self.streak = 0
        return False
