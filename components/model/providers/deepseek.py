"""DeepSeek advertises effort separately from input and output modalities."""

from components.model.limits import model_id
from components.model.providers import compatible
from components.model.providers.source import items


def parse(page):
    rows = []
    for item in items(page, "data"):
        if not model_id(item.get("id")):
            continue
        effort = item.get("effort")
        if isinstance(effort, dict):
            item = {**item, "supported_reasoning_levels": effort.get("supported_levels"),
                    "default_reasoning_level": effort.get("default_level")}
        rows.append(compatible.describe(item))
    return rows


def listing(client, url, documents):
    return documents.read(client, url.removesuffix("/v1") + "/v1/models", parse)[0]
