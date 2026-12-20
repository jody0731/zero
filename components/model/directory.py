"""Authenticated model directories, with endpoint-reported limits and capabilities."""

import json
import os
import re
from concurrent.futures import Future
from dataclasses import dataclass, field
from hashlib import sha256
from threading import Lock
from time import monotonic, time
from urllib.parse import urljoin

import httpx2

import paths
from components.model.providers import local, openai, registry
from components.model.providers.source import Documents
from core.llm import ModelConnectionError, ModelHTTPError, ModelTimeoutError
from components.model.apis import APIS, DEFAULT, transport
from components.model.limits import TokenLimits, endpoint, model_id
from settings import is_effort

SUBSCRIPTION_EFFORT_ALIASES = openai.EFFORTS
LIST_SECONDS = 3
FRESH_SECONDS = 60
# A short tail tolerates overlapping rotations and callers outside the configured table.
RECENT_CONNECTIONS = 8
VERSION_SECONDS = 0.5
FILE_FORMAT = 4
LIMIT_KEYS = ("context_window", "max_input_tokens", "max_output_tokens")


@dataclass
class Listing:
    reply: Future = field(default_factory=Future)
    read_at: float = 0.0
    methods: dict | None = None


@dataclass(frozen=True)
class Reports:
    endpoints: dict = field(default_factory=dict)
    connections: dict = field(default_factory=dict)
    shown: dict = field(default_factory=dict)


_listings = {}
_listing_lock = Lock()
_reports_lock = Lock()
_saved_reports = {}
_configured = {}
_reports_version = 0
_server_versions = {}
_server_version_lock = Lock()


def _bump_reports_version():
    global _reports_version
    _reports_version += 1


def reports_token():
    """Cheap monotonic revision token for persisted directory capability reports."""
    with _reports_lock:
        return (os.environ.get("ZERO_HOME"), _reports_version, len(_saved_reports))


def cached_version(url):
    with _server_version_lock:
        return _server_versions.get(urljoin(url, "/api/version"), (None, None))[1]


def server_version(url):
    """Only a live route selection negotiates a local server's release."""
    url = urljoin(url, "/api/version")
    with _server_version_lock:
        previous = _server_versions.get(url)
        if previous and monotonic() - previous[0] < FRESH_SECONDS:
            return previous[1]
    version = read_server_version(url)
    with _server_version_lock:
        if _server_versions.get(url) is previous:
            _server_versions[url] = (monotonic(), version)
        return _server_versions[url][1]


def read_server_version(url):
    try:
        reply = httpx2.get(url, timeout=VERSION_SECONDS, trust_env=False)
        data = reply.raise_for_status().json()
    except (httpx2.HTTPError, ValueError):
        return None
    version = data.get("version") if isinstance(data, dict) else None
    if not isinstance(version, str) or not re.fullmatch(
        r"[0-9]{1,4}(\.[0-9]{1,4}){2}", version,
    ):
        return None
    return tuple(map(int, version.split(".")))


def route(url, key, api=None):
    chosen = api or APIS[DEFAULT]
    return endpoint(url), (chosen.NAME, sha256(key.encode()).digest())


def rows(url, key, api=None, *, documents=None, local_discovery=False, resolve_first=True):
    return registry.listing(url, key, api or APIS[DEFAULT], LIST_SECONDS, documents,
                            local_discovery=local_discovery, resolve_first=resolve_first)


def snapshot(connection):
    if not connection:
        return {}
    return _reports_for(windows_file()).connections.get(connection, {})


def fresh(snapshot):
    return 0 <= time() - snapshot.get("checked_at", 0) < FRESH_SECONDS


def inventory(connection):
    return snapshot(connection).get("models", {})


def binding(name, url, slot):
    return sha256(json.dumps((name, endpoint(url), slot)).encode()).hexdigest()


def configure(table):
    """Remember routes, never credentials, for retention during the next cache write."""
    routes = tuple((name, row["url"], row.get("key_env")) for name, row in table.items())
    with _reports_lock:
        _configured[windows_file()] = routes


def retained(path, reports):
    """Pin configured accounts separately from recent, possibly detached generations."""
    with _reports_lock:
        routes = _configured.get(path, ())
    keep = set()
    for name, url, env in routes:
        key = os.environ.get(env) if env else local.NO_KEY
        if key:
            keep.add(connection_key(url, name, key))
        # A saved utility account and the active chat account can differ.
        for purpose in ("saved", "latest"):
            keep.add(reports.endpoints.get(purpose + ":" + binding(name, url, None)))
    keep.discard(None)
    keep.update(list(reports.connections)[-RECENT_CONNECTIONS:])
    keep.update(list(reports.shown)[-RECENT_CONNECTIONS:])
    return keep


def saved_connection(name, url, slot):
    """Passive readers identify a saved directory without unsealing the key."""
    return _reports_for(windows_file()).endpoints.get(binding(name, url, slot))


def bind_saved(name, url, slot, key):
    connection = connection_key(url, name, key)
    if saved_connection(name, url, slot) == connection:
        return
    if not snapshot(connection) and connection not in _reports_for(windows_file()).shown:
        return
    path = windows_file()
    try:
        with paths.changing(path):
            saved = read_reports(path)
            # Saving the same credential again can rotate its slot without
            # rotating its connection. Retire the old slot alias as well.
            identifiers = {k: v for k, v in saved.endpoints.items()
                           if v != connection or ":" in k or k == endpoint_key(url)}
            identifiers[binding(name, url, slot)] = connection
            identifiers["saved:" + binding(name, url, None)] = connection
            _save_reports(path, Reports(identifiers, saved.connections, saved.shown))
    except OSError:
        pass


def utility_revision():
    """Live methods can change independently of a persisted report on disconnect."""
    with _listing_lock:
        methods = tuple((identity, entry.methods) for identity, (_, entry) in _listings.items()
                        if entry.methods is not None)
    return reports_token(), methods


def utility_fields(name, url, connection=None):
    """Live loopback methods withdraw on close. Other sources are scoped to the credential."""
    if transport.private(url):
        identity = (windows_file(), endpoint(url), name, None, None, connection)
        with _listing_lock:
            _, entry = _listings.get(identity, (None, None))
            methods = entry.methods if entry else None
        if methods is None and transport.remote(url):
            methods = local.advertised(inventory(connection).values())
        return local.utilities(methods)
    return registry.utilities(inventory(connection).values())


def forget_local(name, url):
    """A closed loopback port withdraws its capabilities, even during a listing."""
    route = (windows_file(), endpoint(url), name)
    with _listing_lock:
        for identity in tuple(_listings):
            if identity[:3] == route:
                del _listings[identity]


def windows_file():
    """The last limits and capabilities an endpoint reported for its models."""
    return paths.home() / "state" / "model_windows.json"


def is_reply_capable(row):
    """False only when a listed model explicitly marks itself non-reply-capable."""
    return isinstance(row, dict) and row.get("reply_capable") is not False


def can_browse_offline(url):
    # Closing a loopback listener withdraws the local service.
    return transport.remote(url) or not transport.private(url)


def listing(url, key, *, server=None, api=None, cached=False, reply_only=True,
            registration_id=None, provider_id=None, fetch=None):
    """Coalesce a directory read. Only non-verifying callers may reuse offline evidence."""
    path = windows_file()
    chosen = api or APIS[DEFAULT]
    if registration_id is None:
        address, fingerprint = route(url, key, chosen)
    else:
        address, fingerprint = endpoint(url), (provider_id, registration_id)
    connection = connection_key(address, server, key, registration_id=registration_id,
                                provider_id=provider_id) or endpoint_key(address)
    identity = (path, address, server, provider_id, registration_id)
    if server:
        identity += (connection,)
    with _listing_lock:
        # Never evict the reservation checked by a publisher or a waiter.
        completed = [item for item, (_, pending) in _listings.items()
                     if item[0] == path and item != identity and pending.reply.done()]
        if len(completed) >= RECENT_CONNECTIONS:
            keep = retained(path, _reports_for(path))
            for item in completed[:-RECENT_CONNECTIONS + 1]:
                if item[-1] not in keep:
                    del _listings[item]
        previous, entry = _listings.get(identity, (None, None))
        if previous == fingerprint and (
            not entry.reply.done()
            or (cached and monotonic() - entry.read_at < FRESH_SECONDS)
        ):
            send = False
        else:
            entry = Listing(methods=entry.methods if previous == fingerprint and entry else None)
            _listings[identity] = (fingerprint, entry)
            send = True
    if send:
        try:
            saved = snapshot(connection) if server and can_browse_offline(address) else {}
            if cached and fresh(saved) and "models" in saved:
                data = list(saved["models"].values())
                methods = local.advertised(data) if transport.remote(address) else {}
            else:
                documents = Documents(saved.get("validators"))
                if fetch is None:
                    data = rows(url, key, chosen, documents=documents)
                else:
                    data = fetch(documents)
                methods = local.advertised(data) if transport.private(url) else {}
                remember(path, address, data, documents.validators, identity, entry,
                         connection, subscription=registration_id is not None)
        except BaseException as error:
            try:
                with _listing_lock:
                    if _listings.get(identity, (None, None))[1] is entry:
                        del _listings[identity]
                        if isinstance(error, Exception):
                            # A failed refresh is not evidence a configured host
                            # withdrew a utility. Throttle repeated offline starts.
                            fallback = offline(url, connection, error)
                            methods = entry.methods if transport.remote(url) else {}
                            unavailable = Listing(read_at=monotonic(), methods=methods)
                            unavailable.reply.set_result(fallback)
                            _listings[identity] = (fingerprint, unavailable)
            finally:
                entry.reply.set_exception(error)
        else:
            with _listing_lock:
                entry.methods = methods
                entry.read_at = monotonic()
            entry.reply.set_result(data)
    try:
        result = entry.reply.result()
    except Exception as error:
        if not cached or not (result := offline(url, connection, error)):
            raise
    if reply_only:
        return [row for row in result if is_reply_capable(row)]
    return list(result)


def offline(url, connection, error):
    transient = isinstance(error, (OSError, httpx2.TransportError, ModelConnectionError, ModelTimeoutError))
    if isinstance(error, ModelHTTPError):
        transient = error.status_code >= 500
    if transient and can_browse_offline(url):
        return list(inventory(connection).values())
    return []


def read_reports(path):
    try:
        record = json.loads(path.read_bytes())
        if record.get(paths.FILE_FORMAT_KEY) != FILE_FORMAT:
            return Reports()
        connections = record["connections"]
        if not all(isinstance(section, dict) for section in (
            record["endpoints"], connections, record["shown"]
        )):
            return Reports()
        if not all(isinstance(value, str) for value in record["endpoints"].values()):
            return Reports()
        if all(isinstance(item, dict) and isinstance(item.get("models"), dict)
               and type(item.get("checked_at")) in (int, float)
               and isinstance(item.get("validators"), dict)
               and all(isinstance(row, dict) and row.get("id") == name
                       for name, row in item["models"].items())
               for item in connections.values()):
            return Reports(record["endpoints"], connections, record["shown"])
    except (AttributeError, KeyError, OSError, TypeError, ValueError, RecursionError):
        pass
    return Reports()


def _reports_for(path):
    with _reports_lock:
        found = _saved_reports.get(path)
    if found is not None:
        return found
    rows = read_reports(path)
    with _reports_lock:
        if path not in _saved_reports:
            _saved_reports[path] = rows
            _bump_reports_version()
        return _saved_reports[path]


def reported_entry(url, model, connection=None):
    """A named account's exact report or the public metadata for an endpoint."""
    if not model:
        return {}
    reports = _reports_for(windows_file())
    key = endpoint_key(url)
    source = connection or reports.endpoints.get(key)
    record = reports.connections.get(source, {}).get("models", {}).get(model, {})
    shown = reports.shown.get(connection or key, {}).get(model)
    return _merge_entry(record, shown) if shown else dict(record)


def reported(url, model, connection=None):
    return TokenLimits.read(reported_entry(url, model, connection))


def capabilities(entry):
    """Extract normalized capability dict from a persisted model entry."""
    if not entry:
        return {}
    caps = dict(entry.get("capabilities") or {})
    if "reasoning" not in caps:
        reasoning = entry.get("reasoning")
        if isinstance(reasoning, bool):
            caps["reasoning"] = reasoning
        elif isinstance(reasoning, dict) and isinstance(
            reasoning.get("supported"), bool,
        ):
            caps["reasoning"] = reasoning["supported"]
    if isinstance(entry.get("reply_capable"), bool):
        caps["reply_capable"] = entry["reply_capable"]
    methods = entry.get("supported_methods")
    if isinstance(methods, list) and methods:
        caps["supported_methods"] = [m for m in methods if isinstance(m, str)]
    if "reasoning" not in caps and (levels := listed_efforts(entry)) is not None:
        caps["reasoning"] = any(level not in ("none", "off") for level in levels)
    return caps


def reported_capabilities(url, model, connection=None):
    return capabilities(reported_entry(url, model, connection))


def reported_methods(url, model, connection=None):
    methods = reported_entry(url, model, connection).get("supported_methods")
    if isinstance(methods, list):
        return tuple(m for m in methods if isinstance(m, str))
    return ()


def reported_efforts(connection, model, *, subscription=False):
    """Native levels last listed for this connection, or None when unknown."""
    row = inventory(connection).get(model, {})
    levels = listed_efforts(row)
    return effort_values(levels, subscription=subscription)


def effort_values(raw, *, subscription=False):
    """Validate a complete native list. Empty is a report, null is unknown."""
    if isinstance(raw, list) and all(
        is_effort(value) and value not in ("default", "model_default")
        for value in raw
    ):
        if subscription:
            raw = [wire for value in raw
                   if (wire := SUBSCRIPTION_EFFORT_ALIASES.get(value, value)) is not None]
        return list(dict.fromkeys(raw))
    return None


def listed_efforts(row):
    reported = row.get("supported_reasoning_levels")
    levels = None
    if isinstance(reported, list):
        levels = effort_values([
            level.get("effort") if isinstance(level, dict) else level
            for level in reported
        ])
    if levels is None and isinstance(reasoning := row.get("reasoning"), dict):
        levels = effort_values(reasoning.get("supported_efforts"))
    return levels


def connection_key(url, server, key, *, registration_id=None, provider_id=None):
    """Identify a named connection without saving its credentials."""
    if server is None:
        return None
    if registration_id is not None:
        route = (endpoint(url), server, provider_id, registration_id)
    else:
        route = (endpoint(url), server, sha256(key.encode()).hexdigest())
    return sha256(json.dumps(route).encode()).hexdigest()


def endpoint_key(url):
    # Keep user info and query strings out of the derived state file.
    return sha256(endpoint(url).encode()).hexdigest()


def _extract_record(row):
    """Extract persistable limits, capabilities, reasoning, and methods."""
    record = TokenLimits.read(row).as_dict()
    capabilities = row.get("capabilities")
    if isinstance(capabilities, dict) and capabilities:
        record["capabilities"] = capabilities
    reasoning = row.get("reasoning")
    if isinstance(reasoning, bool):
        record["reasoning"] = reasoning
    elif isinstance(reasoning, dict) and isinstance(reasoning.get("supported"), bool):
        record["reasoning"] = reasoning["supported"]
    methods = row.get("supported_methods")
    if isinstance(methods, list):
        clean = [m for m in methods if isinstance(m, str)]
        if clean:
            record["supported_methods"] = clean
    if row.get("reply_capable") is False:
        record["reply_capable"] = False
    return record


def _merge_entry(previous, update, *, drop_limits=False):
    """Merge updated model metadata over a previously persisted entry."""
    base = dict(previous) if isinstance(previous, dict) else {}
    if drop_limits:
        for key in LIMIT_KEYS:
            base.pop(key, None)
    if not update:
        return base
    merged = {**base, **update}
    if isinstance(base.get("capabilities"), dict) and isinstance(
        update.get("capabilities"), dict,
    ):
        prev_caps = dict(base["capabilities"])
        new_caps = update["capabilities"]
        for key, value in new_caps.items():
            if (
                key in ("input", "output")
                and isinstance(prev_caps.get(key), dict)
                and isinstance(value, dict)
            ):
                prev_caps[key] = {**prev_caps[key], **value}
            else:
                prev_caps[key] = value
        merged["capabilities"] = prev_caps
    return merged


def remember(path, url, models, validators, identity, listing, connection, *, subscription):
    rows = {row["id"]: row for row in models if isinstance(row, dict) and model_id(row.get("id"))}
    try:
        with paths.changing(path):
            with _listing_lock:
                if _listings.get(identity, (None, None))[1] is not listing:
                    return
            saved = read_reports(path)
            report = {"models": rows, "checked_at": time(), "validators": validators}
            key = endpoint_key(url)
            endpoints = dict(saved.endpoints)
            if identity[2]:
                endpoints["latest:" + binding(identity[2], url, None)] = connection
            if not subscription and (not identity[2] or connection == connection_key(
                url, identity[2], local.NO_KEY,
            )):
                endpoints[key] = connection
            shown = saved.shown
            if connection in shown:
                # An unloaded instance has no effective window, even after a past /show.
                kept = {model: item for model, item in shown[connection].items()
                        if model in rows and not rows[model].get("context_reported_on_load")
                        and not rows[model].get("context_window")}
                shown = {**shown, connection: kept}
            connections = dict(saved.connections)
            connections.pop(connection, None)
            connections[connection] = report
            _save_reports(path, Reports(endpoints, connections, shown))
    except OSError:
        # A cache failure does not discard the directory response.
        pass


def remember_model(url, model, metadata, *, connection=None):
    """Persist lazily discovered single-model limits and capabilities."""
    if not model or not isinstance(metadata, dict):
        return
    record = _extract_record(metadata)
    if not record:
        return
    path = windows_file()
    address = endpoint(url)
    try:
        with paths.changing(path):
            saved = read_reports(path)
            name = connection or endpoint_key(address)
            existing = dict(saved.shown.get(name, {}))
            updated = _merge_entry(existing.get(model), record)
            if updated == existing.get(model):
                return
            existing[model] = updated
            shown = dict(saved.shown)
            shown.pop(name, None)
            shown[name] = existing
            _save_reports(path, Reports(saved.endpoints, saved.connections, shown))
    except OSError:
        pass


def _save_reports(path, current):
    keep = retained(path, current)
    with _listing_lock:
        keep.update(identity[-1] for identity, (_, entry) in _listings.items()
                    if identity[0] == path and not entry.reply.done())
    current = Reports(
        {alias: key for alias, key in current.endpoints.items() if key in keep},
        {key: value for key, value in current.connections.items() if key in keep},
        {key: value for key, value in current.shown.items() if key in keep},
    )
    payload = {paths.FILE_FORMAT_KEY: FILE_FORMAT, "endpoints": current.endpoints,
               "connections": current.connections, "shown": current.shown}
    # Retain directory order across restarts. Publish only after the atomic write.
    paths.write_whole(path, json.dumps(payload, separators=(",", ":")))
    with _reports_lock:
        _saved_reports[path] = current
        _bump_reports_version()
