"""Anthropic cursor pages expose typed capabilities on each model record."""

from core.llm import ModelConnectionError
from components.model.limits import model_id
from components.model.providers import compatible
from components.model.providers.source import items, pages


def supported(value):
    if isinstance(value, dict) and isinstance(value.get("supported"), bool):
        return value["supported"]


def parse(page):
    rows = []
    for item in items(page, "data"):
        if not model_id(item.get("id")):
            continue
        fields = item.get("capabilities") or {}
        if not isinstance(fields, dict):
            fields = {}
        capabilities = {"input": {"text": True}}
        for field, modality in (("image_input", "image"), ("pdf_input", "pdf")):
            if (value := supported(fields.get(field))) is not None:
                capabilities["input"][modality] = value
        row = compatible.describe({
            **item, "capabilities": capabilities,
            "context_window": item.get("max_input_tokens"),
            "max_output_tokens": item.get("max_tokens"),
            "thinking": supported(fields.get("thinking")),
        })
        effort = fields.get("effort")
        if supported(effort) is False:
            row["supported_reasoning_levels"] = []
        elif isinstance(effort, dict):
            levels = [k for k, v in effort.items() if supported(v)]
            if levels:
                row["supported_reasoning_levels"] = levels
        rows.append(row)
    return rows


def after(page):
    if page.get("has_more"):
        if not model_id(page.get("last_id")):
            raise ModelConnectionError("Missing next cursor in model directory.")
        return page["last_id"]


def listing(client, url, documents):
    return pages(lambda cursor: documents.read(
        client, url + "/models", parse, next_page=after,
        params={"after_id": cursor} if cursor else None,
    ))
