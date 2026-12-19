"""Moonshot lists endpoint features under a per-model supports object."""

from components.model.limits import model_id
from components.model.providers import compatible
from components.model.providers.source import items


def parse(page):
    result = []
    for item in items(page, "data"):
        if not model_id(item.get("id")):
            continue
        row = compatible.describe(item)
        supports = item.get("supports")
        if isinstance(supports, dict):
            for key in ("reasoning", "tool_calling"):
                if isinstance(supports.get(key), bool):
                    row.setdefault("capabilities", {})[key] = supports[key]
            for key, modality in (("image_in", "image"), ("video_in", "video")):
                if isinstance(supports.get(key), bool):
                    row.setdefault("capabilities", {}).setdefault("input", {})[modality] = supports[key]
        result.append(row)
    return result


def listing(client, url, documents):
    return documents.read(client, url + "/models", parse)[0]
