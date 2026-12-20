"""Read-only model directories on the user's inference hosts.

Directory data can declare a model for a known API. It cannot nominate an
arbitrary URL, a credential or a program to run.
"""

import json
import re
from hashlib import sha256
from threading import Lock
from time import monotonic
from urllib.parse import urlsplit

import httpx2

from components.model.apis import transport
from components.model.apis.transport import client as transport_client
from components.model.limits import endpoint, model_id, smaller, token_count
from components.model.providers import compatible


SHOW_SECONDS = 3
SHOW_FRESH_SECONDS = 60
SHOW_CACHE_LIMIT = 256
NO_KEY = "none"
_NUM_CTX_RE = re.compile(r"(?m)^\s*num_ctx\s+(\d+)\s*$")
_MISSING_MODEL_RE = re.compile(r"\bmodel\b.*\bnot\s+found\b", re.IGNORECASE)
_show_lock = Lock()
_show_cache = {}
_no_show_endpoints = {}

ENDPOINTS = {
    "/audio/transcriptions": ("stt", "openai_audio"),
    "/audio/speech": ("tts", "openai_speech_compat"),
    "/images/generations": ("image", "openai_images"),
}


def advertised(models):
    """Keep one model id per implemented API method in listing order."""
    methods = {}
    for row in models:
        if not isinstance(row, dict) or not model_id(row.get("id")):
            continue
        supported = row.get("supported_methods")
        if not isinstance(supported, (list, tuple)):
            continue
        for method in supported:
            if isinstance(method, str) and (path := method.removeprefix("/v1")) in ENDPOINTS:
                methods.setdefault(path, row["id"])
    return methods


def utilities(methods):
    """Apply the current API allowlist to either a live or a saved directory."""
    fields = {}
    if isinstance(methods, dict):
        for path, (kind, api) in ENDPOINTS.items():
            if model_id(methods.get(path)):
                fields[f"{kind}_api"] = api
                fields[f"{kind}_model"] = methods[path]
    return fields


def _read(client, url, deadline, model=None):
    method = "GET" if model is None else "POST"
    options = {} if model is None else {"json": {"model": model}}
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise httpx2.ReadTimeout("Timed out reading model metadata.")
    with client.stream(method, url, timeout=remaining, **options) as response:
        if response.status_code in (404, 405):
            return {}
        response.raise_for_status()
        body = bytearray()
        for chunk in response.iter_bytes():
            if monotonic() >= deadline:
                raise httpx2.ReadTimeout("Timed out reading the model directory.")
            if len(body) + len(chunk) > 4 * 1024 * 1024:
                raise ValueError("The model directory exceeds 4 MiB.")
            body.extend(chunk)

    data = json.loads(body)
    return data if isinstance(data, dict) else {}


class MetadataTimeout(TimeoutError):
    """A loopback directory answered but metadata discovery ran out of time."""


def listing(url, key, seconds, *, local=False, resolve_first=True):
    """No inference or redirects. Stop on the first confirmed chat model."""
    deadline = monotonic() + seconds
    base = url.rstrip("/")
    if local:
        base = base.replace("http://localhost:", "http://127.0.0.1:")
    root = base.removesuffix("/v1")
    headers = {} if key == NO_KEY else {"Authorization": f"Bearer {key}"}
    with transport.client(base, timeout=seconds, headers=headers) as http:
        payload = _read(http, f"{base}/models", deadline)
        items = payload.get("data")
        parsed = urlsplit(root)
        port = transport.ssh_target(root)[2] if parsed.scheme == "ssh" else parsed.port
        if port == 1234:
            items = _studio(http, root, items, deadline)
        if not isinstance(items, list) or not items:
            payload = _read(http, f"{root}/api/tags", deadline)
            items = [{"id": m.get("name") or m.get("model")} for m in payload.get("models") or ()
                     if isinstance(m, dict)]
        rows = compatible.model_rows(items)
        if port == 1234:
            for row, item in zip(rows, items):
                if item.get("type") in {"embeddings", "embedding"}:
                    row["reply_capable"] = False
                caps = item.get("capabilities")
                if item.get("type") == "vlm" or isinstance(caps, list) and "vision" in caps:
                    row.setdefault("capabilities", {}).setdefault("input", {})["image"] = True
        for row in rows:
            if not row.get("supported_methods") and re.search(
                r"(?:^|[-_./])(?:embed(?:ding)?s?|rerank(?:er)?)(?:[-_./:]|$)", row["id"], re.I,
            ):
                row["reply_capable"] = False
        if not resolve_first:
            return rows
        for row in rows:
            if row.get("reply_capable") is False:
                continue
            if row.get("context_window"):
                break
            try:
                _limits(http, root, row, deadline, port, len(rows))
            except httpx2.TimeoutException as error:
                if local:
                    raise MetadataTimeout("Local model discovery timed out.") from error
                break
            except (httpx2.HTTPError, ValueError):
                # Keep this ID for explicit configuration and try the next.
                if monotonic() >= deadline:
                    break
                continue
            if (row.get("capabilities") or {}).get("output", {}).get("text") is False:
                row["reply_capable"] = False
            elif row.get("context_window"):
                break
        return rows


def _studio(http, root, items, deadline):
    """Prefer loaded instance sizes to a model's trained maximum."""
    models = {m["id"]: m for m in items or () if isinstance(m, dict) and model_id(m.get("id"))}
    for route, field in (("v0", "data"), ("v1", "models")):
        try:
            inventory = _read(http, f"{root}/api/{route}/models", deadline)
        except httpx2.TimeoutException:
            break
        except (httpx2.HTTPError, ValueError):
            continue
        if not isinstance(inventory.get(field), list) or not inventory[field]:
            continue
        for item in inventory[field]:
            if not isinstance(item, dict):
                continue
            name = item.get("id") or item.get("key")
            if not model_id(name):
                continue
            entry = models.setdefault(name, {"id": name})
            entry.update({k: item[k] for k in ("type", "capabilities") if k in item})
            loaded = [token_count(m["config"].get("context_length"))
                      for m in item.get("loaded_instances") or ()
                      if isinstance(m, dict) and isinstance(m.get("config"), dict)]
            window = token_count(item.get("loaded_context_length")) or min(filter(None, loaded), default=None)
            if window:
                entry["loaded_context_length"] = window
            elif maximum := token_count(item.get("max_context_length")):
                entry["max_context_length"] = maximum
        break
    return list(models.values())


def _limits(http, root, row, deadline, port, count):
    if port == 8080:
        props = _read(http, f"{root}/props", deadline)
        generation = props.get("default_generation_settings")
        if ((count == 1 or props.get("model_alias") == row["id"]) and isinstance(generation, dict)
                and (window := token_count(generation.get("n_ctx")))):
            row["context_window"] = window
            return
    if port != 1234 and model_id(row["id"]):
        row.update(parse_ollama_show(_read(http, f"{root}/api/show", deadline, row["id"])))


def clear_show_cache():
    """Clear lazy Ollama /api/show caches and negative-404 memoization."""
    with _show_lock:
        _show_cache.clear()
        _no_show_endpoints.clear()


def parse_ollama_show(payload):
    """Extract context window and capabilities from Ollama POST /api/show JSON."""
    if not isinstance(payload, dict):
        return {}
    num_ctx = None
    parameters = payload.get("parameters")
    if isinstance(parameters, str):
        match = _NUM_CTX_RE.search(parameters)
        if match:
            num_ctx = token_count(int(match.group(1)))
    info_ctx = None
    model_info = payload.get("model_info")
    if isinstance(model_info, dict):
        lengths = [
            count for key, value in model_info.items()
            if isinstance(key, str)
            and (key == "context_length" or key.endswith(".context_length"))
            and (count := token_count(value)) is not None
        ]
        if lengths:
            info_ctx = min(lengths)
    window = smaller(num_ctx, info_ctx)
    found = {}
    if window is not None:
        found["context_window"] = window
    raw_caps = payload.get("capabilities")
    if isinstance(raw_caps, list):
        names = {
            item.strip().lower() for item in raw_caps
            if isinstance(item, str) and item.strip()
        }
        if names:
            can_complete = "completion" in names
            caps = {
                "input": {
                    "text": can_complete or "vision" in names,
                    "image": "vision" in names,
                    "audio": "audio" in names,
                    "video": False,
                    "pdf": False,
                },
                "output": {
                    "text": can_complete,
                    "image": False,
                    "audio": False,
                    "video": False,
                    "pdf": False,
                },
                "tool_calling": "tools" in names,
                "reasoning": "thinking" in names,
            }
            found["capabilities"] = caps
            found["reasoning"] = "thinking" in names
    return found


def _is_ollama_missing_model(reply):
    """True when a 404 came from Ollama's /api/show for an unknown model."""
    try:
        data = reply.json()
    except ValueError:
        return False
    if not isinstance(data, dict):
        return False
    message = data.get("error")
    return isinstance(message, str) and bool(_MISSING_MODEL_RE.search(message))


def _remember(cache, key, value):
    with _show_lock:
        cache.pop(key, None)
        while len(cache) >= SHOW_CACHE_LIMIT:
            del cache[next(iter(cache))]
        cache[key] = (monotonic(), value)


def show_model(url, model, key=None, timeout=SHOW_SECONDS, *, transport=None,
               cached=True):
    """Lazily query Ollama POST /api/show for one selected model.

    Caches results per authenticated endpoint and model and memoizes 404/405
    responses (endpoint-wide for unsupported routes, per-model for missing
    Ollama models). Never called inside list_models.
    """
    if not model_id(model):
        return None
    address = endpoint(url)
    account = (address, sha256((key or NO_KEY).encode()).digest())
    cache_key = (account, model)
    with _show_lock:
        if cached and monotonic() - _no_show_endpoints.get(account, (-SHOW_FRESH_SECONDS,))[0] < SHOW_FRESH_SECONDS:
            return None
        if cached and cache_key in _show_cache:
            fetched_at, value = _show_cache[cache_key]
            if monotonic() - fetched_at < SHOW_FRESH_SECONDS:
                return value
    root = address.removesuffix("/v1")
    headers = (
        {"Authorization": f"Bearer {key}"}
        if isinstance(key, str) and key and key != NO_KEY else {}
    )
    try:
        with transport_client(url, timeout=timeout, transport=transport) as http:
            reply = http.post(
                f"{root}/api/show", json={"model": model}, headers=headers,
            )
    except httpx2.HTTPError:
        return None
    if reply.status_code in (404, 405):
        if reply.status_code == 404 and _is_ollama_missing_model(reply):
            _remember(_show_cache, cache_key, None)
        else:
            _remember(_no_show_endpoints, account, None)
        return None
    if not reply.is_success:
        return None
    try:
        payload = reply.json()
    except ValueError:
        return None
    parsed = parse_ollama_show(payload)
    result = parsed or None
    _remember(_show_cache, cache_key, result)
    return result
