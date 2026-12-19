"""Gemini v1beta models, including non-chat methods that share the directory."""

import re

from components.model.limits import model_id, token_count
from components.model.providers import compatible
from components.model.providers.source import items, pages


def describe(item, name):
    declared = item.get("supportedGenerationMethods")
    methods = [m for m in declared if model_id(m)] if isinstance(declared, list) else []
    row = compatible.describe({
        "id": name, "context_window": token_count(item.get("inputTokenLimit")),
        "max_input_tokens": item.get("inputTokenLimit"), "max_output_tokens": item.get("outputTokenLimit"),
        "input_modalities": item.get("inputModalities"), "output_modalities": item.get("outputModalities"),
        "thinking": item.get("thinking"), "version": item.get("version"),
        "tool_calling": item.get("toolCalling"),
        "supported_reasoning_levels": item.get("supportedThinkingLevels"),
    })
    if isinstance(declared, list):
        row["supported_methods"] = methods
    generating = "generateContent" in methods
    if methods:
        row["reply_capable"] = generating
    # Directories often name only the method and the service family.
    # Prediction-only APIs use different request formats from Interactions.
    words = set(re.split(r"[-_.:/]", name.lower()))
    outputs = row.get("capabilities", {}).get("output", {})
    uses = []
    if "bidiGenerateContent" in methods and "transcribe" in words:
        uses.append("stt_live")
    if generating:
        if "transcribe" in words:
            uses.append("stt")
        if "tts" in words or outputs.get("audio"):
            uses.append("tts")
        if "image" in words or outputs.get("image"):
            uses.append("image")
        if "omni" in words or outputs.get("video"):
            uses.append("video")
        if item.get("supportsSearch", not uses and "batchGenerateContent" in methods and item.get("thinking")) is True:
            uses.append("search")
    if uses:
        row["utilities"] = uses
        if "search" not in uses and not outputs.get("text"):
            row["reply_capable"] = False
    return row


def parse(page):
    return [describe(item, name) for item in items(page, "models")
            if isinstance(item.get("name"), str)
            and model_id(name := item["name"].removeprefix("models/"))]


def listing(client, url, documents):
    return pages(lambda cursor: documents.read(
        client, url + "/models", parse,
        params={"pageToken": cursor} if cursor else None,
        next_page=lambda page: page.get("nextPageToken"),
    ))
