"""Model directories. A custom URL never inherits the original credential destinations."""

from functools import lru_cache
from pathlib import Path
import re
import tomllib

from components.model.apis import transport
from components.model.limits import endpoint
from components.model.providers import (
    anthropic, compatible, deepseek, google, local, moonshot, openai, openrouter, xai,
)
from components.model.providers.source import Documents


CATALOG = Path(__file__).parent.parent / "catalog.toml"


@lru_cache(maxsize=1)
def templates():
    return tomllib.loads(CATALOG.read_text(encoding="utf-8"))


@lru_cache(maxsize=1)
def readers():
    registered = {
        "openai": openai, "google": google, "deepseek": deepseek,
        "openrouter": openrouter, "anthropic": anthropic, "xai": xai, "kimi": moonshot,
    }
    return {endpoint(templates()[name]["url"]): reader for name, reader in registered.items()} | {
        "https://api.moonshot.ai/v1": moonshot, "https://api.grok.com/v1": xai,
        "https://api.deepseek.com/v1": deepseek,
    }


@lru_cache(maxsize=1)
def local_servers():
    return frozenset(
        row["url"].replace("localhost:", "127.0.0.1:")
        for row in templates().values() if row.get("local_discovery")
    )


def listing(url, key, api, seconds, documents=None, *, local_discovery=False, resolve_first=True):
    base = endpoint(url)
    if (base.replace("localhost:", "127.0.0.1:") in local_servers()
            or (local_discovery and transport.private(base) and not transport.remote(base))):
        if not resolve_first:
            return local.listing(base, key, seconds, local=True, resolve_first=False)
        return local.listing(base, key, seconds, local=True)
    if transport.remote(url):
        return local.listing(base, key, seconds)
    provider = readers().get(base, google if api.NAME == "google_interactions" else compatible)
    headers = {}
    if key and key != "none":
        if provider is google:
            headers["x-goog-api-key"] = key
        elif provider is anthropic:
            headers.update({"x-api-key": key, "anthropic-version": "2023-06-01"})
        else:
            headers["Authorization"] = "Bearer " + key
    with transport.client(base, timeout=seconds, headers=headers) as client:
        return provider.listing(client, base, documents or Documents())


def priority(row):
    """Prefer a current, visible, versioned directory entry over dated builds."""
    return (
        row.get("visibility", "list") != "list",
        bool(row.get("retirement_at") or row.get("shutdown_date") or row.get("upgrade")),
        bool(re.search(r"[-_]\d{4}[-_]?\d{2}[-_]?\d{2}$", row["id"])),
        "preview" in row["id"],
        row.get("priority", 1_000_000),
        -row.get("created", 0),
    )


def utilities(rows):
    """Use only the service families identified by a first-party reader."""
    chosen = {}
    for row in rows:
        for role in row.get("utilities", ()):
            if role not in ("stt", "stt_live", "image", "tts", "video", "search"):
                continue
            field = role + "_model"
            if field not in chosen or priority(row) < priority(chosen[field]):
                chosen[field] = row
    return {field: row["id"] for field, row in chosen.items()}


def reports_usd(url):
    return readers().get(endpoint(url)) is openrouter
