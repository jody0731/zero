"""Join an account's API inventory to the Codex capability directory by exact ID."""

import re

from core.llm import ModelConnectionError, ModelHTTPError, ModelTimeoutError
from components.model.limits import model_id, token_count
from components.model.providers import compatible
from components.model.providers.source import items


# The Codex directory filters records by its client protocol version.
CODEX_DIRECTORY = "https://chatgpt.com/backend-api/codex/models?client_version=0.179.0"
EFFORTS = {"persistent": "disabled", "ultra": None}


def describe(item):
    row = compatible.describe(item)
    if window := token_count(item.get("max_context_window")):
        row["max_context_window"] = window
        if not row["context_window"]:
            row["context_window"] = window
    if type(item.get("priority")) is int:
        row["priority"] = item["priority"]
    for key in ("visibility", "shutdown_date"):
        if model_id(item.get(key)):
            row[key] = item[key]
    upgrade = item.get("upgrade")
    if isinstance(upgrade, dict):
        upgrade = upgrade.get("id") or upgrade.get("model")
    if model_id(upgrade):
        row["upgrade"] = upgrade
    levels = row.get("supported_reasoning_levels")
    if levels is not None and all(isinstance(level, str) for level in levels):
        row["supported_reasoning_levels"] = list(dict.fromkeys(
            literal for level in levels if (literal := EFFORTS.get(level, level))
        ))
    default = row.get("default_reasoning_level")
    if default in EFFORTS:
        if EFFORTS[default]:
            row["default_reasoning_level"] = EFFORTS[default]
        else:
            row.pop("default_reasoning_level")
    if isinstance(item.get("supports_search_tool"), bool):
        row["supports_search_tool"] = item["supports_search_tool"]
    return row


def account_rows(page):
    rows = []
    for item in items(page, "models"):
        if not model_id(item.get("slug")):
            continue
        rows.append(describe({**item, "id": item["slug"]}))
    return rows


def api_rows(page):
    if "models" in page:
        return [row for row in account_rows(page) if row.get("visibility", "list") == "list"]
    return [describe(item) for item in items(page, "data") if model_id(item.get("id"))]


def roles(row):
    """Route the returned service families when /models supplies only ID and creation time."""
    words = set(re.split(r"[-_.:/]", row["id"].lower()))
    endpoints = {path.rstrip("/").removeprefix("/v1") for path in row.get("supported_methods", ())}
    uses = []
    if row.get("supports_search_tool"):
        uses.append("search")
    batch = "/audio/transcriptions" in endpoints
    if batch:
        uses.append("stt")
    if "/realtime" in endpoints:
        # Realtime serves speech synthesis and live transcription. A batch
        # transcription route on this same model also identifies its role.
        if batch or words.intersection(("transcribe", "transcription")):
            uses.append("stt_live")
        elif not words.intersection(("whisper", "translate")):
            uses.append("tts")
    if "/images/generations" in endpoints:
        uses.append("image")
    if not endpoints:
        if "transcribe" in words:
            uses.append("stt_live" if words.intersection(("live", "realtime")) else "stt")
        elif "realtime" in words and not words.intersection(("whisper", "translate", "transcription")):
            uses.append("tts")
        if "image" in words:
            uses.append("image")
    return uses


def listing(client, url, documents, *, subscription=False):
    primary = None
    try:
        primary, _ = documents.read(client, url + "/models", api_rows)
    except ModelHTTPError as error:
        if not subscription or error.status_code not in (403, 404, 405):
            raise
        denied = error
    try:
        if primary:
            roster = documents.supplement(client, CODEX_DIRECTORY, account_rows)
        else:
            roster, _ = documents.read(client, CODEX_DIRECTORY, account_rows)
    except (ModelHTTPError, ModelConnectionError, ModelTimeoutError):
        # The API inventory may be the only available directory.
        if primary is None:
            raise
        roster = []
    if primary is None or (subscription and not primary and roster):
        if not roster:
            raise denied
        primary = [row for row in roster if row.get("visibility", "list") == "list"]
    reports = {row["id"]: row for row in roster}
    found = []
    for model in primary:
        row = compatible.merge(model, reports.get(model["id"], {}))
        if subscription and row.get("visibility", "list") != "list":
            continue
        if not subscription and (uses := roles(row)):
            row["utilities"] = uses
            text = row.get("capabilities", {}).get("output", {}).get("text")
            if "search" not in uses and not text and not any(
                method.endswith(("/responses", "/chat/completions"))
                for method in row.get("supported_methods", ())
            ):
                row["reply_capable"] = False
        found.append(row)
    return found
