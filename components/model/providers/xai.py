"""xAI adds language modalities and effort metadata to its general inventory."""

from core.llm import ModelConnectionError, ModelHTTPError, ModelTimeoutError
from components.model.limits import model_id, token_count
from components.model.providers import compatible
from components.model.providers.source import items


RATES = ("cached_prompt_text_token_price", "prompt_text_token_price", "completion_text_token_price")


def describe(item):
    caps = item.get("capabilities")
    if isinstance(caps, dict):
        item = {**item, "supported_reasoning_levels": caps.get("reasoning_effort"),
                "default_reasoning_level": caps.get("default_reasoning_effort")}
    row = compatible.describe(item)
    rates = [item.get(field) for field in RATES]
    if all(type(rate) is int and 0 <= rate < 2**53 for rate in rates):
        # USD cents per 100 million tokens to USD per million.
        row["price"] = [rate / 10_000 for rate in rates]
        threshold = token_count(item.get("long_context_threshold"))
        if threshold:
            higher = []
            for field, rate in zip(RATES, rates):
                value = item.get(field + "_long_context")
                higher.append(value if type(value) is int and 0 <= value < 2**53 else rate)
            row["long_context_threshold"] = threshold
            row["long_context_price"] = [rate / 10_000 for rate in higher]
    if "image_price" in item and not item.get("prompt_text_token_price"):
        row["reply_capable"] = False
    if model_id(item.get("fingerprint")):
        row["version"] = item["fingerprint"]
    return row


def listing(client, url, documents):
    def parse(page, field):
        return [describe(item) for item in items(page, field) if model_id(item.get("id"))]
    inventory, _ = documents.read(client, url + "/models", lambda page: parse(page, "data"))
    try:
        languages = documents.supplement(client, url + "/language-models", lambda page: parse(page, "models"))
    except (ModelHTTPError, ModelConnectionError, ModelTimeoutError):
        return inventory
    detail = {row["id"]: row for row in languages}
    return [compatible.merge(row, detail.get(row["id"], {})) for row in inventory]
