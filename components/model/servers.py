"""Which model, at which server, with which key.

The servers come from two files: ZERO's catalog (catalog.toml beside this
file: the ones it ships with) and the user's models.toml (paths.py: the
servers they added, and any line of a shipped one they changed, by naming
the same server). A model name picks its server by its prefix
("myserver/some-model"); a name without a known prefix goes to the catalog's
server for bare model names. A model's limits come from its own endpoint.
Saved windows can narrow those limits or supply a missing window. An
explicit API pin overrides the default reply adapter. Prices come from
the user's settings or the first-party directory for that connection.

An API key comes from the server's environment variable or credential store
straight into the client. ZERO keeps it out of the
environment its commands inherit (key_envs: what the sandbox strips).
"""

import json
import math
import os
import re
import sys
import tomllib
import urllib.error
import urllib.request
import uuid
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from hashlib import sha256
from pathlib import Path
from threading import RLock
from urllib.parse import urlsplit

import paths
from custody import CustodyError, CustodyStore, SignInError, SignInUnavailable
from core.llm import (
    model_errors, ModelAuthorizationError, ModelConnectionError, QuotaExhausted, UnsupportedModelRequest,
    complete, failure_text, request_error_details,
)
from components.model import (
    MODALITIES,
    ModelCapabilities,
    auth_providers,
    directory,
    features,
)
from components.model.apis import (
    APIS,
    DEFAULT,
    IMAGE_APIS,
    SEARCH_APIS,
    STT_APIS,
    TTS_APIS,
    VIDEO_APIS,
    discover_utility_services,
    adapter_capabilities,
    available_keyless_apis,
    chat_completions,
)
from components.model.apis.conversation import ProjectionCache
from components.model.apis.multimodal import (
    has_conversation_attachments,
    with_max_output_tokens,
)
from components.model.apis import transport
from components.model.providers import local, registry
from components.model.limits import (
    TokenLimits, endpoint, model_id, smaller, token_count,
)
from settings import is_effort, stamp

CATALOG = registry.CATALOG
SESSION_CACHE_NAMESPACE = uuid.UUID("5f7c2b3a-9d6e-4c4b-8a1f-7e9d2b6c4a10")
# A server's lines, and the ones a model may have of its own. context_stop
# set where the context guard stopped a turn until 0.6.3; read and left
# alone since, as the line is compact_at_tokens (context/)
SERVER_FIELDS = {
    "title": str, "url": str, "key_env": str, "api": str,
    "context_window": int, "context_stop": int, "price": list, "models": dict,
    "billing": str, "reference_price": list,
    "refuses_overlong_requests": bool,
    "search_api": str, "search_model": str, "bare_model_names": bool, "local_discovery": bool,
    "stt_api": str, "stt_model": str, "stt_live_model": str,
    "tts_api": str, "tts_model": str,
    "image_api": str, "image_model": str,
    "video_api": str, "video_model": str,
    "context_windows": dict,
    "max_input_tokens": int, "max_output_tokens": int,
    "reply_api": str, "responses_url": str, "chat_thinking_field": str,
    "responses_since_version": list,
    "ungoverned_effort": str, "reasoning_efforts": list, "chat_reasoning_efforts": list,
    "responses_reasoning_efforts": list,
    "chat_tool_efforts": list, "accepts_zero_temperature": bool,
    "thinking_toggle": bool,
    "replays_encrypted_reasoning": bool, "replays_response_items": bool,
    "requests_reasoning_summary": bool, "reports_reasoning_efforts": bool,
    "suggested_models": list,
    "capabilities": dict, "supports_model_show": bool,
    "auth": str, "tool_namespace": str, "supports_max_output_tokens": bool,
    "supports_input_token_count": bool,
}
MODEL_FIELDS = ("context_window", "max_input_tokens", "max_output_tokens",
                "context_stop", "price", "reference_price", "reply_api",
                "reasoning_efforts", "chat_reasoning_efforts", "chat_tool_efforts",
                "responses_reasoning_efforts",
                "accepts_zero_temperature", "requests_reasoning_summary",
                "chat_thinking_field", "thinking_toggle", "capabilities")
LIMIT_FIELDS = ("context_window", "max_input_tokens", "max_output_tokens")
REPLY_FIELDS = (
    "reply_api", "responses_url", "responses_since_version",
    "reasoning_efforts", "chat_reasoning_efforts",
    "responses_reasoning_efforts",
    "chat_tool_efforts", "thinking_toggle", "accepts_zero_temperature",
    "replays_encrypted_reasoning", "replays_response_items",
    "requests_reasoning_summary", "chat_thinking_field",
    "reports_reasoning_efforts", "ungoverned_effort",
    "suggested_models",
    "capabilities",
)
ENDPOINT_FIELDS = (
    "key_env", "search_api", "search_model",
    "stt_api", "stt_model", "stt_live_model",
    "tts_api", "tts_model",
    "image_api", "image_model",
    "video_api", "video_model",
    "refuses_overlong_requests", *LIMIT_FIELDS, *REPLY_FIELDS,
)
CAPABILITY_KEYS = frozenset({
    "input", "output", "reasoning", "tool_calling", "reply_capable",
})
# Lines named otherwise before 0.6.2.8, read under their names now
RENAMED = {"name": "title", "context": "context_window"}
# Lines a server had before 0.6.2.7: what a model honours is measured now;
# read and left out
RETIRED = ("json_format", "thinking")
# The file format stated at the top of models.toml.
MODELS_FILE_FORMAT = 1
# What a keyless server is sent for a key: the client needs one
NO_KEY = "none"
# Servers whose root answers no /tokenize, by URL
NO_COUNT = set()
# Seconds a token count may take; past it, counted by bytes this time
COUNT_SECONDS = 10
# A server's answer with no count in it
NONE = object()
# Counts kept by the text's hash, so a measure asks once for each text
COUNTS_KEPT = 512


# Each warm lookup reads its stamp and value together with one atomic
# dict.get. Writers replace whole snapshots under the publication lock.
CACHE = {}
_table_lock = RLock()
_local_discovery = None


def set_discovery(owner):
    global _local_discovery
    with _table_lock:
        _local_discovery = owner


def retire_discovery(owner):
    global _local_discovery
    with _table_lock:
        if _local_discovery is owner:
            _local_discovery = None
NO_RETRY_SCOPE = object()
RETRY_REGISTRATION = ContextVar("retry_registration", default=NO_RETRY_SCOPE)


class ModelServerError(Exception):
    """A model can't be reached as configured (no key, say): stop at startup."""


class ModelCredentialError(ModelServerError, ModelAuthorizationError):
    """A credential is unavailable for this model request."""


class SubscriptionNotReady(ModelServerError, ModelAuthorizationError):
    """The ChatGPT account is unavailable for inference."""


def reply_url(base, responses, api):
    if api.NAME != "responses" or responses is None:
        return base
    source, target = urlsplit(base), urlsplit(responses)
    if (source.scheme, source.netloc) != (target.scheme, target.netloc):
        raise ModelServerError("responses_url must use the API URL's origin")
    return responses


def reply_api(name, entry, model, line, report=None, *, negotiate=True):
    configured = entry.get("api") or line.get("reply_api") or entry.get("reply_api")
    if configured:
        return APIS[configured]
    if model:
        methods = (report if report is not None else metadata_for(name, entry, model)).get("supported_methods", ())
        if any(path.endswith("/chat/completions") for path in methods) and not any(
            path.endswith("/responses") for path in methods
        ):
            return APIS["chat_completions"]
    if transport.remote(entry["url"]):
        return APIS["chat_completions"]
    minimum = entry.get("responses_since_version")
    if model and minimum and canonical_endpoint(name, entry["url"]):
        version = (directory.server_version if negotiate else directory.cached_version)(entry["url"])
        if version is not None and version < tuple(minimum):
            return APIS["chat_completions"]
    return APIS[DEFAULT]


class ModelServer:
    """A server as one of its models sees it: the server's lines with the
    model's own over them."""

    def __init__(self, name, entry, model=None, *, refresh=True):
        line = entry.get("models", {}).get(model, {}) if model else {}
        merged = {**entry, **line}
        self.name = name
        self.auth = entry.get("auth")
        self.auth_adapter = require_subscription_route(name, entry)
        self.uses_oauth = self.auth_adapter is not None
        self.tool_namespace = entry.get("tool_namespace")
        self.supports_max_output_tokens = entry.get("supports_max_output_tokens", True)
        self.supports_input_token_count = entry.get("supports_input_token_count", True)
        # What the screens show
        self.title = entry.get("title", name)
        self.suggested_models = entry.get("suggested_models")
        self.url = entry["url"]
        # Only custom endpoints use the optional tokenizer at the server root.
        self.uses_root_tokenizer = not canonical_endpoint(name, self.url) and not self.url.startswith("ssh://")
        self._entry = entry
        self._model = model
        self.key_env = entry.get("key_env")
        self.metadata_key = self.metadata_connection() if model else None
        listed = self.listed_model()
        self.api = reply_api(name, entry, model, line, listed)
        self.reply_url = reply_url(self.url, entry.get("responses_url"), self.api)
        self._history_route = history_route(name, self.reply_url, self.api, model)
        self._report = with_observations(
            name, entry, model, self.api, self._history_route, self.metadata_key, listed,
        )
        self._caps_lock = RLock()
        self.set_limits(TokenLimits.read(self._report), refresh=refresh)
        self.ungoverned_effort = (entry.get("ungoverned_effort")
                                  if self.api.NAME == "responses" else None)
        self.accepts_zero_temperature = merged.get("accepts_zero_temperature", True)
        self.replays_encrypted_reasoning = entry.get(
            "replays_encrypted_reasoning", False,
        )
        self.replays_response_items = entry.get("replays_response_items", True)
        self.requests_reasoning_summary = merged.get(
            "requests_reasoning_summary", False,
        )
        # Whether it refuses a request longer than its context, where a
        # server may cut one silently: the context's estimate may then
        # learn from its counts
        # (context/room.py). Not known, not assumed
        self.refuses_overlong_requests = entry.get(
            "refuses_overlong_requests", False)
        self.billing = merged.get("billing", "api")
        self.refresh_terms()
        self._caps_cache = {}
        self.capabilities = self.capabilities_for("chat", refresh=refresh)
        self._caps_key = self._capability_revision()

    def metadata_connection(self):
        """Choose the active inventory from metadata alone, including on a cold start."""
        if self.uses_oauth:
            return self.connection_key_for_registration(self.registration_id())
        if key := environment_key(self):
            return directory.connection_key(self.url, self.name, key)
        try:
            saved = saved_entry(self.name, self.url, read_keys())
        except ModelServerError:
            saved = None
        if saved:
            return directory.saved_connection(self.name, self.url, saved["slot_id"])
        if not self.key_env:
            return directory.connection_key(self.url, self.name, NO_KEY)
        return None

    def listed_model(self):
        if not self._model or not self.metadata_key:
            return {}
        return directory.reported_entry(self.url, self._model, self.metadata_key)

    def refresh_terms(self):
        """Refresh mutable declarations together with the effective directory entry."""
        entry = self._entry
        line = entry.get("models", {}).get(self._model, {})
        merged = {**entry, **line}
        field = {
            "chat_completions": "chat_reasoning_efforts",
            "responses": "responses_reasoning_efforts",
        }.get(self.api.NAME, "reasoning_efforts")
        self.has_effort_override = field in line or "reasoning_efforts" in line
        self.reasoning_efforts = line.get(field, line.get("reasoning_efforts")) if self.has_effort_override else (
            entry.get(field, entry.get("reasoning_efforts"))
        )
        if self.reasoning_efforts is None and directory.capabilities(self._report).get("reasoning") is False:
            self.reasoning_efforts = []
        self.tool_efforts = None
        self.chat_thinking_field = None
        self.thinking_toggle = False
        if self.api.NAME == "chat_completions":
            self.tool_efforts = merged.get("chat_tool_efforts")
            self.chat_thinking_field = merged.get("chat_thinking_field")
            self.thinking_toggle = merged.get("thinking_toggle", False) and (
                self.chat_thinking_field in ("thinking", "enable_thinking")
            )
        self._configured_price = merged.get("price")
        reference = merged.get("reference_price")
        # Subscription usage is metered in tokens. A reference is never a bill.
        price = self._configured_price or self._report.get("price")
        self.price = tuple(price) if price and self.billing == "api" else None
        reference = reference or price
        self.reference_price = tuple(reference) if reference else None

    def call_price(self, reply):
        """Per-call rates can depend on request size and reported cache hits."""
        if self.billing != "api" or self._configured_price:
            return self.price
        report = self._report
        if threshold := report.get("long_context_threshold"):
            if reply.prompt_tokens is not None and reply.prompt_tokens > threshold:
                rates = report.get("long_context_price")
                return tuple(rates) if rates else None
        if not reply.cached_tokens and (rates := report.get("uncached_price")):
            return tuple(rates)
        return self.price

    def _capability_revision(self):
        with _table_lock:
            return CACHE.get("tables", (None,))[0], directory.reports_token()

    def directory_capabilities(self, model):
        """Use the current adapter for version-negotiated local servers. A list
        must not trigger an /api/version check for each installed model."""
        api = self.api if self._entry.get("responses_since_version") else None
        return model_capabilities(self.name, self._entry, model, api=api, refresh=False)

    def set_limits(self, reported, *, refresh=False):
        with self._caps_lock:
            entry, model = self._entry, self._model
            self._reported = reported
            self._caps_cache = {}
            self.verified_limits, limits = (
                model_limits(self.name, entry, model, refresh=refresh, reported=reported)
                if model is not None else (TokenLimits(), TokenLimits.read(entry))
            )
            self.context_window = limits.context_window
            self.max_input_tokens = limits.max_input_tokens
            self.max_output_tokens = limits.max_output_tokens
            # Legacy windows alone were compaction targets. Verified or scoped
            # windows bind requests, including any smaller saved cap.
            bounded = self.verified_limits.context_window or saved_window(entry, model)
            self.request_context_window = limits.context_window if bounded else None
            if hasattr(self, "api"):
                self.capabilities = self.capabilities_for("chat", refresh=False)
                self._caps_key = self._capability_revision()

    def refresh_limits(self):
        """Apply new endpoint observations or saved window edits to an open session."""
        with self._caps_lock:
            try:
                entry = table().get(self.name)
            except ModelServerError:
                entry = None
            if entry is not None and endpoint(entry["url"]) == endpoint(self.url):
                entry_changed = entry != self._entry
                self._entry = entry
            else:
                entry_changed = False
            self.metadata_key = self.metadata_connection()
            report = with_observations(
                self.name, self._entry, self._model, self.api, self._history_route,
                self.metadata_key, self.listed_model(),
            )
            if entry_changed or report != self._report:
                self._report = report
                self.refresh_terms()
                self.set_limits(TokenLimits.read(report))
            else:
                caps_key = self._capability_revision()
                if getattr(self, "_caps_key", None) != caps_key:
                    self._caps_cache = {}
                    self.capabilities = self.capabilities_for("chat", refresh=False)
                    self._caps_key = caps_key

    def capabilities_for(self, role="chat", *, api=None, refresh=False):
        """Effective passive ModelCapabilities for `(model, endpoint, api, role)`."""
        with self._caps_lock:
            use_api = api or self.api
            rev = self._capability_revision()
            cache_key = (role, use_api, rev)
            if not refresh:
                cached = self._caps_cache.get(cache_key)
                if cached is not None:
                    return cached
            if getattr(self, "_caps_key", None) != rev:
                self._caps_cache = {}
                self._caps_key = rev
            caps = model_capabilities(
                self.name,
                self._entry,
                self._model,
                api=use_api,
                role=role,
                refresh=refresh,
                reported=self._reported if self._model else None,
                metadata=self._report,
            )
            self._caps_cache[cache_key] = caps
            if role == "chat" and use_api is self.api:
                self.capabilities = caps
            return caps

    def connection_key(self, client=None):
        """The directory's credential fingerprint, from the client when supplied."""
        if self.uses_oauth:
            registration_id = (self.registration_id() if client is None
                               else getattr(client, "oauth_registration_id", None))
            return self.connection_key_for_registration(registration_id)
        if client is None:
            if connection := self.metadata_connection():
                return connection
            try:
                key = api_key(self)
            except ModelServerError:
                return None
        else:
            key = getattr(client, "api_key", None)
            if not isinstance(key, str):
                if self.key_env is not None:
                    return None
                key = NO_KEY
        return directory.connection_key(self.url, self.name, key)

    def connection_key_for_registration(self, registration_id):
        """The directory key for a specific OAuth registration."""
        if registration_id is not None:
            return directory.connection_key(
                self.url, self.name, None, registration_id=registration_id, provider_id=self.auth,
            )

    def feature_route(self, connection):
        """Evidence belongs to one connection and one provider model revision."""
        report = self._report
        if connection and connection != self.metadata_key and self._model:
            report = directory.reported_entry(self.url, self._model, connection)
        return observation_route(self._history_route, connection, report)

    def reported_efforts(self, connection=...):
        if connection is ...:
            connection = self.connection_key()
        return directory.reported_efforts(connection, self._model, subscription=self.uses_oauth)

    def registration_id(self):
        if self.uses_oauth:
            try:
                return self.auth_kernel.active_id()
            except CustodyError:
                pass
        return None

    @property
    def auth_kernel(self):
        return auth_providers.kernel_for(self.auth_adapter)

    def route_for(self, registration_id):
        if registration_id is not None:
            return sha256(f"{self._history_route}/{registration_id}".encode()).hexdigest()
        return self._history_route

    @property
    def history_route(self):
        return self.route_for(self.registration_id()) if self.uses_oauth else self._history_route

    def request_options(self, api=None, *, encrypted=False, zero_temperature=False,
                        cache_session_id=None):
        """Request kwargs for `api` (defaults to `self.api`) from server flags."""
        api = api or self.api
        options = {"cache_session_id": cache_session_id} if api.NAME == "responses" else {}
        return api.request_options(self, encrypted=encrypted, zero_temperature=zero_temperature, **options)

    def keeps_continuation(self, api=None):
        """Whether to keep route-scoped continuation items on `api`."""
        return (api or self.api).keeps_continuation(self)


def load(path, where, notes=None):
    """A servers file's tables, checked; no file, none. What this ZERO
    doesn't know of it (a newer format, a line it has no such name for, a
    line gone since an older release) is left out, and said in `notes`, a
    list, when one is given; a line it knows with a value no server can use
    stops it."""
    try:
        data = (dict(registry.templates()) if path == CATALOG
                else tomllib.loads(Path(path).read_text(encoding="utf-8")))
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        raise ModelServerError(f"can't read {where}: {e}") from e
    told = notes if notes is not None else []
    found = data.pop(paths.FILE_FORMAT_KEY, MODELS_FILE_FORMAT)
    if isinstance(found, int) and found > MODELS_FILE_FORMAT:
        told.append(paths.newer_note(where, found, MODELS_FILE_FORMAT))
    loose = [name for name, entry in data.items() if not isinstance(entry, dict)]
    if loose:
        told.append(paths.unknown_note(where, loose))
    data = {name: known_lines(name, renamed(entry), where, told)
            for name, entry in data.items() if name not in loose}
    for name, entry in data.items():
        problem = check(name, entry)
        if problem:
            raise ModelServerError(f"{where}: {problem}")
    return data


def known_lines(name, entry, where, notes):
    """A server's table less the lines this ZERO doesn't know, each said."""
    unknown = [field for field in entry if field not in SERVER_FIELDS]
    gone = [field for field in unknown if field in RETIRED]
    if gone:
        notes.append(
            f"{where} [{name}]: {', '.join(gone)} gone since 0.6.2.7 (what a "
            "model honours is measured now: zero model features MODEL), left "
            "as it is")
    if set(unknown) - set(gone):
        notes.append(paths.unknown_note(f"{where} [{name}]",
                                        set(unknown) - set(gone)))
    entry = {field: value for field, value in entry.items()
             if field not in unknown}
    models = entry.get("models")
    if isinstance(models, dict):
        lines = {}
        for model, line in models.items():
            if isinstance(line, dict):
                extra = [field for field in line if field not in MODEL_FIELDS]
                if extra:
                    notes.append(paths.unknown_note(
                        f"{where} [{name}.models] {model!r}", extra))
                line = {f: v for f, v in line.items() if f not in extra}
            lines[model] = line
        entry["models"] = lines
    return entry


def renamed(entry):
    """A server's table, its models' lines too, under today's names; a
    line under its new name beats its old one."""
    if not isinstance(entry, dict):
        return entry
    lines = {RENAMED.get(k, k): v for k, v in entry.items() if k not in RENAMED}
    for old, new in RENAMED.items():
        if old in entry and new not in entry:
            lines[new] = entry[old]
    if isinstance(lines.get("chat_tool_efforts"), list):
        lines["chat_tool_efforts"] = [
            "default" if effort == "model_default" else effort
            for effort in lines["chat_tool_efforts"]
        ]
    if isinstance(lines.get("models"), dict):
        lines["models"] = {model: renamed(line)
                           for model, line in lines["models"].items()}
    return lines


def check(name, entry):
    """What is wrong with a server's table, or None."""
    if not isinstance(entry, dict):
        return f"{name} isn't a server's table ([{name}] with its url)"
    for field, value in entry.items():
        kind = SERVER_FIELDS.get(field)
        if kind is None:
            return (f"[{name}] has no line {field!r}; known: "
                    f"{', '.join(SERVER_FIELDS)}")
        if not isinstance(value, kind) or (kind is int and value is True):
            return f"[{name}] {field} has the wrong type"
    if not all(map(model_id, entry.get("suggested_models", ()))):
        return f"[{name}] suggested_models takes a list of model IDs"
    if (entry.get("api") or DEFAULT) not in APIS:
        return f"[{name}] api is one of {', '.join(APIS)}"
    if entry.get("reply_api", DEFAULT) not in APIS:
        return f"[{name}] reply_api is one of {', '.join(APIS)}"
    if entry.get("billing", "api") not in ("api", "subscription"):
        return f"[{name}] billing is api or subscription"
    adapter = auth_providers.server_adapter(name)
    if entry.get("auth") is not None and (
        adapter is None or entry["auth"] != adapter.auth_id
    ):
        return f"[{name}] has an unsupported authentication method"
    if "tool_namespace" in entry and (
        adapter is None or entry["tool_namespace"] != adapter.tool_namespace
    ):
        return f"[{name}] does not take a tool_namespace override"
    version = entry.get("responses_since_version", [0, 0, 0])
    if len(version) != 3 or any(type(part) is not int or part < 0 for part in version):
        return f"[{name}] responses_since_version needs major, minor and patch numbers"
    for api_field, registry in (
        ("search_api", SEARCH_APIS),
        ("stt_api", STT_APIS),
        ("tts_api", TTS_APIS),
        ("image_api", IMAGE_APIS),
        ("video_api", VIDEO_APIS),
    ):
        if api_field in entry and entry[api_field] not in registry:
            known = ", ".join(registry) if registry else "(none registered)"
            return f"[{name}] {api_field} is one of {known}"
    for url, windows in entry.get("context_windows", {}).items():
        if not isinstance(windows, dict) or any(
            not model_id(model) or not token_count(window)
            for model, window in windows.items()
        ):
            return f"[{name}.context_windows] {url!r} needs model IDs and token counts"
    for model, line in entry.get("models", {}).items():
        if not isinstance(line, dict):
            return f"[{name}.models] {model!r} takes a table of its lines"
        for field, value in line.items():
            if field not in MODEL_FIELDS:
                return (f"[{name}.models] {model!r} has no line {field!r}; "
                        f"known: {', '.join(MODEL_FIELDS)}")
            if not isinstance(value, SERVER_FIELDS[field]):
                return f"[{name}.models] {model!r} {field} has the wrong type"
            if field == "reply_api" and value not in APIS:
                return (f"[{name}.models] {model!r} reply_api is one of "
                        f"{', '.join(APIS)}")
        problem = check_reasoning(line)
        if problem:
            return f"[{name}.models] {model!r} {problem}"
        problem = check_capabilities(line)
        if problem:
            return f"[{name}.models] {model!r} {problem}"
    if problem := check_reasoning(entry):
        return f"[{name}] {problem}"
    if problem := check_capabilities(entry):
        return f"[{name}] {problem}"
    return None


def check_capabilities(entry):
    """Validate optional `capabilities` table on a server or model entry."""
    caps = entry.get("capabilities")
    if caps is None:
        return None
    if not isinstance(caps, dict):
        return "capabilities must be a table"
    for key, value in caps.items():
        if key not in CAPABILITY_KEYS:
            return (
                f"capabilities has unknown key {key!r}; known: "
                f"{', '.join(sorted(CAPABILITY_KEYS))}"
            )
        if key in ("input", "output"):
            if isinstance(value, dict):
                for modality, flag in value.items():
                    if modality not in MODALITIES:
                        return (
                            f"capabilities.{key} has unknown modality "
                            f"{modality!r}"
                        )
                    if not isinstance(flag, bool):
                        return (
                            f"capabilities.{key}.{modality} must be a boolean"
                        )
            elif isinstance(value, list):
                if any(
                    not isinstance(item, str) or item not in MODALITIES
                    for item in value
                ):
                    return (
                        f"capabilities.{key} list may only name "
                        f"{', '.join(MODALITIES)}"
                    )
            else:
                return f"capabilities.{key} must be a table or list"
        elif not isinstance(value, bool):
            return f"capabilities.{key} must be a boolean"
    return None


def check_reasoning(entry):
    for field in ("reasoning_efforts", "chat_reasoning_efforts",
                  "responses_reasoning_efforts", "chat_tool_efforts"):
        reserved = ("model_default",) if field == "chat_tool_efforts" else (
            "default", "model_default",
        )
        if any(not is_effort(value) or value in reserved for value in entry.get(field, ())):
            return f"{field} needs a list of thinking effort tokens"
    if entry.get("chat_thinking_field") not in (
        None, "reasoning", "thinking", "enable_thinking",
    ):
        return "chat_thinking_field is reasoning, thinking or enable_thinking"
    return None


def without_endpoint_settings(entry):
    """Keep settings that can carry over to a different endpoint."""
    return {
        **{key: value for key, value in entry.items() if key not in ENDPOINT_FIELDS},
        "models": {
            model: {key: value for key, value in line.items()
                    if key not in LIMIT_FIELDS and key not in REPLY_FIELDS}
            for model, line in entry.get("models", {}).items()
        },
    }


def merge(shipped, mine, where):
    """The user's tables over the catalog's, a line at a time; a model's
    lines likewise. A server of their own needs its url."""
    table = {name: dict(entry) for name, entry in shipped.items()}
    for name, entry in mine.items():
        adapter = auth_providers.server_adapter(name)
        if adapter is not None and name in shipped:
            allowed = {"title", "context_windows", *LIMIT_FIELDS}
            if (any(key not in allowed | {"models"} for key in entry)
                    or any(line.keys() - set(LIMIT_FIELDS)
                           for line in entry.get("models", {}).values())):
                raise ModelServerError(adapter.fixed_connection)
        if name not in table:
            if "url" not in entry:
                raise ModelServerError(f"{where}: [{name}] needs its url")
            table[name] = dict(entry)
            continue
        previous = table[name]
        if endpoint(entry.get("url", previous["url"])) != endpoint(previous["url"]):
            previous = without_endpoint_settings(previous)
        models = {**previous.get("models", {})}
        for model, line in entry.get("models", {}).items():
            models[model] = {**models.get(model, {}), **line}
        table[name] = {**previous, **entry, "models": models}
    return table


def require_subscription_route(name, entry):
    adapter = auth_providers.server_adapter(name)
    if adapter is not None:
        if not adapter.matches_connection(name, entry):
            raise ModelServerError(adapter.fixed_connection)
    elif entry.get("auth") is not None:
        raise ModelServerError(f"[{name}] has an unsupported authentication method")
    return adapter


def catalog():
    """The installed catalog, read once."""
    with _table_lock:
        if "shipped" not in CACHE:
            CACHE["shipped"] = load(CATALOG, CATALOG)
        return CACHE["shipped"]


def _tables():
    """Publish the checked file, its effective table and its notes together."""
    # Concurrent schema readers can stat independently. A reload still
    # checks the stamp again under the publication lock.
    path = paths.models_file()
    key = (path, stamp(path))
    snapshot = CACHE.get("tables")
    if snapshot and snapshot[0] == key:
        return snapshot[1]
    with _table_lock:
        for _ in range(3):
            snapshot = CACHE.get("tables")
            if snapshot and snapshot[0] == key:
                return snapshot[1]
            found = []
            mine = load(path, path, found)
            merged = merge(catalog(), mine, path)
            current = (path, stamp(path))
            if current != key:
                key = current
                continue
            directory.configure(merged)
            tables = merged, mine, tuple(found)
            CACHE["tables"] = key, tables
            for note in found:
                print(f"ZERO: {note}", file=sys.stderr, flush=True)
            return tables
        raise ModelServerError("Model settings changed while being read. Try again.")


def table():
    """Every configured model server. Raises when models.toml can't be read."""
    return _tables()[0]


def user_table():
    """The user's own models.toml tables before merging over catalog.toml."""
    return _tables()[1]


def notes():
    """What the last read of the user's models.toml didn't know of it."""
    return list(_tables()[2])


def find(name):
    """A server by name, with no model's lines; None if there is none."""
    entry = table().get(name)
    return ModelServer(name, entry) if entry else None


def bare_server_name():
    """The catalog server that receives model names without a known prefix."""
    return next(name for name, entry in catalog().items()
                if entry.get("bare_model_names"))


def model_address(model, entries):
    """The catalog or configured server name and the model name it receives."""
    bare = bare_server_name()
    prefix, _, rest = model.partition("/")
    if rest and prefix in entries and prefix != bare:
        return prefix, rest
    return bare, model


def canonical_endpoint(name, url):
    shipped = catalog().get(name)
    return shipped is not None and endpoint(shipped["url"]) == endpoint(url)


def saved_window(entry, model):
    return entry.get("context_windows", {}).get(endpoint(entry["url"]), {}).get(model)


def window_details(name, entry, model, *, refresh=True, reported=None):
    """Verified limits, effective limits, and the source of the effective window."""
    url = entry["url"]
    verified = reported if reported is not None else TokenLimits.read(metadata_for(name, entry, model))
    line = entry.get("models", {}).get(model, {})
    manual = saved_window(entry, model)
    # The old per-model setting took precedence over the server-wide setting.
    # A new endpoint-specific entry supersedes either, preserving both on disk.
    saved = manual or token_count(line.get("context_window")) or token_count(
        entry.get("context_window"),
    )
    configured = TokenLimits(
        saved,
        token_count(line.get("max_input_tokens", entry.get("max_input_tokens"))),
        token_count(line.get("max_output_tokens", entry.get("max_output_tokens"))),
    )
    limits = verified.capped_by(configured)
    if limits.context_window is None:
        source = "unknown"
    elif saved is not None and (
        verified.context_window is None or saved <= verified.context_window
    ):
        source = "saved"
    else:
        source = "endpoint"
    return verified, limits, source


def model_limits(name, entry, model, *, refresh=True, reported=None):
    """Verified provider limits and the effective limits after user caps."""
    verified, limits, _ = window_details(
        name, entry, model, refresh=refresh, reported=reported,
    )
    return verified, limits


def _merge_caps_dict(base, override):
    """Merge model-level capabilities over server-level capabilities."""
    if not base and not override:
        return {}
    merged = dict(base or {})
    for key, value in (override or {}).items():
        if (
            key in ("input", "output")
            and isinstance(merged.get(key), dict)
            and isinstance(value, dict)
        ):
            merged[key] = {**merged[key], **value}
        else:
            merged[key] = value
    return merged


def _efforts_reasoning(entry, line, api_name):
    """Infer explicit reasoning bool from declared effort lists when absent."""
    merged = {**(entry or {}), **(line or {})}
    efforts = merged.get("reasoning_efforts")
    if api_name == "chat_completions":
        if merged.get("thinking_toggle"):
            return True
        efforts = merged.get("chat_reasoning_efforts", efforts)
    elif api_name == "responses":
        efforts = merged.get("responses_reasoning_efforts", efforts)
    if efforts is None:
        return None
    return bool(efforts)


def _entry_caps(entry, model, api_name):
    """Extract a capability dict from one server/model config layer."""
    if not isinstance(entry, dict):
        return {}
    line = entry.get("models", {}).get(model, {}) if model else {}
    caps = _merge_caps_dict(entry.get("capabilities"), line.get("capabilities"))
    if "reasoning" not in caps:
        inferred = _efforts_reasoning(entry, line, api_name)
        if inferred is not None:
            caps["reasoning"] = inferred
    return caps


def history_route(name, url, api, model):
    route = (name, endpoint(url), api.NAME, model)
    return sha256(json.dumps(route).encode()).hexdigest()


def observation_route(route, connection, report):
    if connection:
        identity = (route, connection, report.get("version"), report.get("created"))
        return sha256(json.dumps(identity).encode()).hexdigest()


def with_observations(name, entry, model, api, route, connection, report):
    if not model or not connection:
        return report
    address = model if entry.get("bare_model_names") else f"{name}/{model}"
    evidence = features.record(address, api, route=observation_route(route, connection, report))
    if not evidence:
        return report
    if inputs := evidence.get("input"):
        caps = _merge_caps_dict(directory.capabilities(report), {"input": inputs})
        report = {**report, "capabilities": caps}
    if limits := evidence.get("limits"):
        bounds = TokenLimits.read(report).capped_by(TokenLimits.read(limits))
        report = {**report, **bounds.as_dict()}
    return report


def metadata_for(name, entry, model, api=None):
    if not model:
        return {}
    server = ModelServer(name, entry, refresh=False)
    connection = server.metadata_connection()
    if not connection:
        return {}
    listed = directory.reported_entry(server.url, model, connection)
    api = api or reply_api(name, entry, model, entry.get("models", {}).get(model, {}), listed,
                           negotiate=False)
    url = reply_url(server.url, entry.get("responses_url"), api)
    route = history_route(name, url, api, model)
    return with_observations(name, entry, model, api, route, connection, listed)


def model_capabilities(
    name, entry, model, *, api=None, role="chat", refresh=False, reported=None, metadata=None,
):
    """Intersect the adapter with user declarations and first-party facts."""
    line = entry.get("models", {}).get(model, {}) if model else {}
    chosen_api = api or reply_api(name, entry, model, line)
    adapter = adapter_capabilities(chosen_api, role=role)
    if metadata is None:
        metadata = metadata_for(name, entry, model, chosen_api)
    endpoint_layer = directory.capabilities(metadata)
    if model is not None:
        _, limits = model_limits(
            name, entry, model, refresh=refresh,
            reported=reported if reported is not None else TokenLimits.read(metadata),
        )
    else:
        limits = TokenLimits.read(entry)
    return ModelCapabilities.resolve(
        adapter,
        _entry_caps(entry, model, chosen_api.NAME),
        endpoint_layer,
        context_window=limits.context_window,
        max_input_tokens=limits.max_input_tokens,
        max_output_tokens=limits.max_output_tokens,
        supported_methods=tuple(endpoint_layer.get("supported_methods", ())),
        role=role,
        api=chosen_api.NAME,
    )


def _has_configured_window(entry, model):
    line = entry.get("models", {}).get(model, {}) if model else {}
    return bool(
        saved_window(entry, model)
        or token_count(line.get("context_window"))
        or token_count(entry.get("context_window"))
    )


def read_directory(name, entry, model=None, registration_id=None):
    """Refresh deployed limits and lazy model metadata on endpoint selection."""
    server = ModelServer(name, entry, refresh=False)
    if server.uses_oauth:
        try:
            subscription_directory(server, registration_id=registration_id, cached=True)
        except (ModelServerError, *model_errors()):
            pass
        return
    try:
        key, stamp = directory_credential(server)
    except ModelServerError:
        return
    connection = directory.connection_key(server.url, name, key)
    fetch = None
    if (model and (entry.get("supports_model_show") or entry.get("local_discovery"))
            and transport.private(server.url) and not transport.remote(server.url)
            and not canonical_endpoint(name, server.url)):
        # The caller already chose a model. Skip probes for unrelated entries.
        def fetch(documents):
            return local.listing(server.url, key, directory.LIST_SECONDS, local=True, resolve_first=False)

    try:
        directory.listing(server.url, key, server=name, api=server.api, cached=True, fetch=fetch)
        if stamp != credential_stamp(server):
            return
        if stamp[0] == "custody":
            directory.bind_saved(name, server.url, stamp[2], key)
    except Exception:
        # Startup still uses verified and configured limits it already has.
        pass
    if model:
        load_selected(server, entry, model, key, stamp, connection)


def show_selected(entry, model, key, row):
    """Resolve one selected model, leaving the rest of a roster lazy."""
    if (not (entry.get("supports_model_show") or transport.private(entry["url"]))
            or row.get("context_window") or row.get("context_reported_on_load")
            or row.get("reply_capable") is False or _has_configured_window(entry, model)):
        return {}
    return local.show_model(entry["url"], model, key) or {}


def load_selected(server, entry, model, key, stamp, connection):
    if server.api.NAME not in ("chat_completions", "responses"):
        return False
    # Only the roster itself can make /show unnecessary. Persisted /show
    # evidence remains usable offline, but its freshness belongs to show_model.
    row = directory.inventory(connection).get(model, {})
    shown = show_selected(entry, model, key, row)
    if not shown or stamp != credential_stamp(server):
        return False
    directory.remember_model(server.url, model, shown, connection=connection)
    if stamp[0] == "custody":
        directory.bind_saved(server.name, server.url, stamp[2], key)
    return True


def load_window(name, entry, model, *, listed_only=False):
    url = entry["url"]
    if not (entry.get("supports_model_show") or transport.private(url)):
        return False
    server = ModelServer(name, entry, refresh=False)
    if server.uses_oauth:
        return False
    if listed_only and model not in directory.inventory(server.metadata_connection()):
        return False
    try:
        key, stamp = directory_credential(server)
    except ModelServerError:
        return False
    connection = directory.connection_key(url, name, key)
    return load_selected(server, entry, model, key, stamp, connection)


def subscription_directory(server, registration_id=None, *, cached=False, reply_only=True):
    kernel = server.auth_kernel
    try:
        active = kernel.require_ready(registration_id)
        found = directory.listing(
            server.url, None, server=server.name, api=server.api,
            registration_id=active, provider_id=server.auth,
            fetch=lambda documents: server.auth_adapter.models_directory(kernel, active, documents),
            cached=cached, reply_only=reply_only,
        )
        kernel.require_ready(active)
        return found
    except (SignInError, CustodyError) as error:
        raise ModelServerError(str(error)) from None
    except model_errors() as error:
        raise ModelServerError(failure_text(request_error_details(error))) from None


def check_model_name(model):
    """An explicit server prefix must name a configured route."""
    if not isinstance(model, str) or not model.strip():
        raise ModelServerError("A model needs a name.")
    prefix, slash, served = model.partition("/")
    if not slash:
        return
    available = table()
    if not served.strip() or prefix not in available:
        choices = ", ".join(sorted(available))
        raise ModelServerError(f"Unknown model {model!r}. Available model servers include {choices}.")


def check_selection(model, server, effort, *, client=None, authorize=True):
    """Validate the requested route and reasoning effort before admitting work."""
    if client is None and authorize:
        if server.uses_oauth:
            subscription_ready(server)
        elif server.key_env:
            api_key(server)
    if problem := features.tool_error(model, server):
        raise ModelServerError(problem)
    if effort in (None, "default"):
        return
    support = features.effort_support(model, server, effort, tools=True)
    if support is False:
        available = features.effort_capability(model, server, tools=True)
        choices = ["default"] if available["default_supported"] else []
        if available.get("thinking_toggle"):
            choices.append("off")
        choices.extend(available["values"])
        raise ModelServerError(
            f"Model {model!r} has no verified {effort} effort with tools. "
            f"Available efforts include {', '.join(choices) or 'none'}."
        )


def resolve(model, *, check_endpoint=False, refresh=True, registration_id=None):
    """(server, the server's own model name) for a model name."""
    entries = table()
    name, served_name = model_address(model, entries)
    entry = entries[name]
    if check_endpoint:
        if registration_id is not None:
            read_directory(name, entry, served_name, registration_id)
        else:
            read_directory(name, entry, served_name)
    server = ModelServer(name, entry, served_name, refresh=refresh)
    if (server.context_window is None and not check_endpoint
            and load_window(name, entry, served_name, listed_only=True)):
        server = ModelServer(name, entry, served_name, refresh=refresh)
    if server.context_window is None:
        raise ModelServerError(
            f"no context window for {model}: set context_window under [{name}] (or "
            f"for the model under [{name}.models]) in {paths.models_file()}"
        )
    return server, served_name


def tool_namespace_for(model):
    """Read a saved reply's author route without opening a model connection."""
    entries = table()
    name, _ = model_address(model, entries)
    return entries[name].get("tool_namespace")


def model_billing(model):
    """A route's billing from its declaration, without resolving its limits."""
    entries = table()
    name, _ = model_address(model, entries)
    return entries[name].get("billing", "api")


def fallback_route(model, billing, *, check_endpoint, refresh=True, turn_registration=None):
    if billing == "subscription" and model_billing(model) == "api":
        return None
    options = {"check_endpoint": check_endpoint, "refresh": refresh}
    if turn_registration is not None:
        entries = table()
        name, _ = model_address(model, entries)
        if name == turn_registration[0] and entries[name].get("auth") is not None:
            options["registration_id"] = turn_registration[1]
    return resolve(model, **options)


def key_envs():
    """Every environment variable a server's key may come from: what no
    command may see. Raises ModelServerError when models.toml can't be read,
    since a variable it names can't be known."""
    return sorted({entry["key_env"] for entries in (catalog(), table())
                   for entry in entries.values() if "key_env" in entry})


def credential_ref(name):
    return f"model:{name}"


def credential_url(url):
    if not isinstance(url, str) or any(not char.isprintable() or char.isspace() for char in url):
        raise ModelServerError("Enter a valid HTTP or HTTPS API URL.")
    try:
        parsed = urlsplit(url)
        if parsed.scheme == "ssh":
            transport.ssh_target(url)
            if re.fullmatch(r"/[0-9]{1,5}/v1/?", parsed.path) and not parsed.query and not parsed.fragment:
                return endpoint(url)
        if (parsed.scheme in ("http", "https") and parsed.hostname
                and parsed.username is None and parsed.password is None
                and parsed.port != 0 and "?" not in url and "#" not in url
                and "\\" not in url):
            return endpoint(url)
    except ValueError:
        pass
    raise ModelServerError("Enter an HTTP or HTTPS API URL without credentials, query or fragment, or an SSH host.")


def credential_labels(name, url):
    url = credential_url(url)
    return {
        "ref_id": credential_ref(name), "owner": "model", "kind": "api_key",
        "label": f"{name} API key", "target": name, "url": url,
        "sites": [urlsplit(url).hostname], "username": "",
        "description": f"API key for model server {name}", "parts": ["api_key"],
    }


def is_model_key(row, name):
    return (row is not None and row["ref_id"] == credential_ref(name)
            and row["owner"] == "model" and row["target"] == name
            and row["kind"] == "api_key" and row["parts"] == ["api_key"])


def credentials_stamp():
    try:
        return CustodyStore().stamp()
    except CustodyError as error:
        raise ModelServerError(str(error)) from None


def read_keys(store=None, *, file_stamp=None):
    """Saved model-key metadata, cached by the registry and secret files."""
    store = CustodyStore() if store is None else store
    try:
        for _ in range(3):
            file_stamp = store.stamp() if file_stamp is None else file_stamp
            cached = CACHE.get("keys")
            if cached is not None and cached[0] == file_stamp:
                return cached[1]
            found = {row["target"]: row for row in store.entries().values()
                     if is_model_key(row, row["target"])}
            if file_stamp == store.stamp():
                with _table_lock:
                    if CACHE.get("keys") is cached:
                        CACHE["keys"] = (file_stamp, found)
                return found
            file_stamp = None
    except CustodyError as error:
        raise ModelServerError(str(error)) from None
    raise ModelServerError("Credentials changed while being read. Try again.")


def saved_entry(name, url, keys):
    row = keys.get(name)
    if row is not None and row["url"] and endpoint(row["url"]) == endpoint(url):
        return row
    return None


def saved_credential(name, url):
    """Open a matching metadata row and immutable slot together."""
    try:
        found = CustodyStore().get_credential(credential_ref(name))
    except CustodyError as error:
        raise ModelCredentialError(str(error)) from None
    if found is None:
        return None
    row, values = found
    if not is_model_key(row, name):
        raise ModelCredentialError(f"The credential reference for {name} belongs to another connection.")
    if not saved_entry(name, url, {name: row}):
        raise ModelCredentialError(f"Save an API key for {name}'s current URL.")
    return row, values["api_key"]


def saved_key(name, url):
    credential = saved_credential(name, url)
    return credential[1] if credential else None


def directory_credential(server):
    """Reserve the credential and its immutable publication identity together."""
    if server.uses_oauth:
        return subscription_ready(server), None
    if key := environment_key(server):
        return key, ("env", sha256(key.encode()).digest())
    if credential := saved_credential(server.name, credential_url(server.url)):
        row, key = credential
        return key, saved_stamp(row)
    if server.key_env is None:
        return NO_KEY, ("none",)
    raise ModelCredentialError(
        f"no API key for {server.name}: set {server.key_env} or save an API key in ZERO"
    )


def saved_stamp(row):
    return "custody", row["revision"], row["slot_id"], row["url"]


def invalidate_utilities():
    with _table_lock:
        CACHE.pop("utility_table", None)
        CACHE.pop("utility_services", None)


def private_service(name, entry):
    return (not entry.get("key_env") and transport.private(entry["url"])
            and (entry.get("local_discovery") or name in user_table()))


def saved_directory(name, entry, saved, *, verify=False):
    """Refresh the saved account even if an environment key shadows it for chat."""
    url = entry["url"]
    if not verify:
        bound = directory.saved_connection(name, url, saved["slot_id"])
        if directory.fresh(directory.snapshot(bound)):
            return bound
    credential = saved_credential(name, url)
    if not credential or saved_stamp(credential[0]) != saved_stamp(saved):
        return None
    _, key = credential
    connection = directory.connection_key(url, name, key)
    directory.listing(url, key, server=name, api=reply_api(name, entry, None, {}),
                      cached=not verify, reply_only=False)
    if saved_entry(name, url, read_keys()) != saved:
        return None
    directory.bind_saved(name, url, saved["slot_id"], key)
    return connection


def utility_table(*, refresh=False, keys=None):
    """User settings override reported service roles for the exact utility credential."""
    if keys is None:
        keys = read_keys()
    entries = table()
    connections = {}
    for name in keys:
        if name not in entries:
            continue
        entry = entries[name]
        url = entry["url"]
        saved = saved_entry(name, url, keys)
        if saved:
            connection = directory.saved_connection(name, url, saved["slot_id"])
            if refresh and any(entry.get(role + "_api") and not entry.get(role + "_model")
                               for role in ("search", "stt", "tts", "image", "video")):
                try:
                    connection = saved_directory(name, entry, saved)
                except (ModelServerError, *model_errors(), OSError, ValueError):
                    # Only previously observed models from this slot remain eligible.
                    pass
            connections[name] = connection
    for name, entry in entries.items():
        if name not in connections and (key := variable_key(entry.get("key_env"))):
            connections[name] = directory.connection_key(entry["url"], name, key)

    # All tool descriptions read the same projection. Keep refresh and credential
    # selection above this lookup so rotations and expired reports take effect.
    revision = entries, connections, directory.utility_revision()
    cached = CACHE.get("utility_table")
    if cached is not None and cached[0] == revision:
        return cached[1]
    result = {}
    for name, entry in entries.items():
        url = entry["url"]
        connection = (connections[name] if name in connections
                      else directory.connection_key(url, name, NO_KEY))
        reported = directory.utility_fields(name, url, connection)
        result[name] = {**reported, **entry} if reported else entry
    with _table_lock:
        if CACHE.get("utility_table") is cached:
            CACHE["utility_table"] = revision, result
    return result


def utility_services(capability, *, refresh=True):
    """A live selection refreshes loopback evidence on the shared scan cadence."""
    if refresh:
        with _table_lock:
            owner = _local_discovery
        if owner is not None:
            # Listener withdrawal is synchronous. Keep the previous methods
            # while the same listener's new inventory is in flight.
            owner.refresh(wait_for_models=False)
    file_stamp = credentials_stamp()
    try:
        keys = read_keys(file_stamp=file_stamp)
    except ModelServerError:
        keys = {}
    tbl = utility_table(refresh=refresh, keys=keys)
    env_present = frozenset(
        name for name, entry in tbl.items()
        if entry.get("key_env") and os.environ.get(entry["key_env"]) not in (None, "", NO_KEY)
    )
    keyless_apis = available_keyless_apis(capability)
    cache_key = (tbl, file_stamp, env_present, keyless_apis)
    with _table_lock:
        bucket = CACHE.setdefault("utility_services", {})
        cached = bucket.get(capability)
    if cached is not None and cached[0] == cache_key:
        return dict(cached[1])
    def source_for(name, entry):
        if saved_entry(name, entry["url"], keys) is not None:
            return "custody"
        if name in env_present:
            return "environment"
        if name not in keys and private_service(name, entry):
            return "private"
        return None

    found = discover_utility_services(
        capability, tbl, source_for,
        keyless_apis=keyless_apis,
    )
    # Discovery may block on the credential store. An intervening refresh wins.
    with _table_lock:
        if CACHE.get("utility_services") is bucket and bucket.get(capability) is cached:
            bucket[capability] = (cache_key, found)
    return dict(found)


def variable_key(name):
    return os.environ.get(name) if name else None


def environment_key(server):
    return variable_key(server.key_env)


def api_key(server):
    """The server's environment key, then its saved key, or its keyless marker."""
    if server.uses_oauth:
        raise ModelServerError(f"This server uses sign-in with {server.auth_adapter.title}.")
    return directory_credential(server)[0]


def credential_stamp(server, *, include_secret_file=False):
    """A server's own credential generation, without opening its secret slot."""
    if key := environment_key(server):
        return ("env", sha256(key.encode()).digest())
    try:
        file_stamp = credentials_stamp()
        row = saved_entry(server.name, server.url, read_keys(file_stamp=file_stamp))
    except ModelServerError as error:
        raise ModelCredentialError(str(error)) from None
    if row is not None:
        if include_secret_file:
            _, parent_id, folder_id, _, secret_stamps = file_stamp
            return ("custody", row["revision"], row["slot_id"], row["url"],
                    parent_id, folder_id, secret_stamps)
        return saved_stamp(row)
    return ("none",)


def make_client(model, timeout, *, server=None):
    """The API adapter's client. Its timeout counts per read, a backstop for a
    connection that never opens; complete's clock is the one that counts."""
    server = server or resolve(model, check_endpoint=True)[0]
    if server.uses_oauth:
        kernel = server.auth_kernel
        try:
            registration_id, key = kernel.access()
        except (SignInError, CustodyError) as error:
            raise ModelServerError(str(error)) from None
        return server.auth_adapter.responses_client(kernel, registration_id, key, timeout)
    return server.api.make_client(server.reply_url, api_key(server), timeout)


def subscription_ready(server):
    if server.uses_oauth:
        try:
            return server.auth_kernel.require_ready()
        except (SignInError, CustodyError) as error:
            raise SubscriptionNotReady(str(error)) from None


def subscription_client(server, client, timeout, previous_timeout, *, registration_id=None):
    """Refresh a subscription client when its bearer, account or timeout changes."""
    kernel = server.auth_kernel
    try:
        registration_id, key = kernel.access(registration_id=registration_id)
    except SignInUnavailable as error:
        raise ModelConnectionError(str(error)) from None
    except (SignInError, CustodyError) as error:
        raise ModelAuthorizationError(str(error)) from None
    if (client is not None and client.oauth_registration_id == registration_id
            and client.oauth_credential_digest == sha256(key.encode()).digest()
            and timeout == previous_timeout):
        return client
    return server.auth_adapter.responses_client(kernel, registration_id, key, timeout)


def cache_session_id(session_id) -> str | None:
    """Give a local session a stable UUID for its subscription cache."""
    if isinstance(session_id, str) and session_id.strip():
        return str(uuid.uuid5(SESSION_CACHE_NAMESPACE, session_id))
    return None


class Model:
    """A model at its server, called through complete. `timeout`: the seconds
    it may stay silent (complete's `silence`), or a function giving them at
    each call (a session's limits as they stand)."""

    def __init__(self, name, client=None, *, timeout, effort=None, resolved=None,
                 defer_authorization=False, session_id=None):
        self.name = name
        self.timeout = timeout
        self.cache_session_id = cache_session_id(session_id)
        self.server, self.served_name = (
            resolved or resolve(name, check_endpoint=client is None)
        )
        self.api = self.server.api
        # What its calls cost: USD per 1M tokens (hit, miss, output)
        self.price = self.server.price
        self.reference_price = self.server.reference_price
        self.billing = self.server.billing
        # The SDK's client and the per-read timeout it was made with, made
        # again when the silence changes, so neither cuts the other short
        self._client_seconds = self.silence()
        self.client = client
        self._client_credential_stamp = None
        self._scripted = client is not None
        self.required_registration_id = None
        if client is None and not defer_authorization:
            if self.server.uses_oauth:
                subscription_ready(self.server)
            else:
                self.client_for(self._client_seconds)
        # Thinking effort selected for this model route.
        self.effort = effort
        self._counts = {}
        self.projections = ProjectionCache()

    def admit_resume(self, registration_id):
        """Check the recorded route before any resumed work can run."""
        if self.server.uses_oauth:
            try:
                active_id = self.server.auth_kernel.require_ready(registration_id)
            except (SignInError, CustodyError) as error:
                raise SubscriptionNotReady(str(error)) from None
            if self._scripted and getattr(self.client, "oauth_registration_id", None) != active_id:
                raise ModelAuthorizationError("The model connection changed before this turn.")
            return active_id
        if registration_id is not None:
            raise ModelAuthorizationError("The model connection changed before this turn.")
        return None

    def count_tokens(self, text):
        """`text`'s tokens as this model's server counts them (/tokenize
        at the server's root), or None where it has no count; a
        server that doesn't answer is asked no more."""
        if not self.server.supports_input_token_count:
            return None
        if self._scripted:
            count = getattr(self.client, "count_tokens", None)
            return count(text) if count else None
        key = hash(text)
        with _table_lock:
            if not self.server.uses_root_tokenizer or self.server.url in NO_COUNT:
                return None
            if key in self._counts:
                return self._counts[key]
        found = self._ask_count(text)
        with _table_lock:
            if found is NONE:
                NO_COUNT.add(self.server.url)
                return None
            if found is None:
                return None
            if len(self._counts) >= COUNTS_KEPT:
                self._counts.clear()
            self._counts[key] = found
            return found

    def _ask_count(self, text):
        root = self.server.url.rstrip("/").removesuffix("/v1")
        body = json.dumps({"model": self.served_name, "content": text}).encode()
        request = urllib.request.Request(
            f"{root}/tokenize", body, {"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=COUNT_SECONDS) as reply:
                tokens = json.load(reply).get("tokens")
        except urllib.error.HTTPError:
            # It answered, with no count to give
            return NONE
        except (OSError, ValueError):
            # Slow or gone this time: counted by bytes, and asked again later
            return None
        return len(tokens) if isinstance(tokens, list) else NONE

    def silence(self):
        """The seconds the model may stay silent now."""
        return self.timeout() if callable(self.timeout) else self.timeout

    def client_for(self, seconds, *, registration_id=None):
        """The SDK's client for a call that may stay silent `seconds`: a
        stand-in as it is; a real one made again when the seconds changed."""
        registration_id = self.required_registration_id or registration_id
        if registration_id is not None and (
            not self.server.uses_oauth
            or (self._scripted and getattr(self.client, "oauth_registration_id", None)
                != registration_id)
        ):
            raise ModelAuthorizationError("The model connection changed before this turn.")
        if self._scripted:
            return self.client
        client = self.client
        if self.server.uses_oauth:
            pinned = RETRY_REGISTRATION.get()
            if pinned is None:
                if registration_id is None:
                    try:
                        registration_id = self.server.auth_kernel.active_id()
                    except CustodyError as error:
                        raise ModelAuthorizationError(str(error)) from None
                    if registration_id is None:
                        raise ModelAuthorizationError(self.server.auth_adapter.provider.signed_out)
                # The first refresh can fail before the client is available.
                RETRY_REGISTRATION.set(registration_id)
            elif pinned is not NO_RETRY_SCOPE:
                if registration_id is not None and registration_id != pinned:
                    raise ModelAuthorizationError("The model connection changed before this turn.")
                registration_id = pinned
            client = subscription_client(self.server, client, seconds, self._client_seconds,
                                         registration_id=registration_id)
        else:
            try:
                stamp = credential_stamp(self.server, include_secret_file=True)
                if (client is None or seconds != self._client_seconds
                        or stamp != self._client_credential_stamp):
                    self._close_client()
                    client = make_client(self.name, seconds, server=self.server)
                    self._client_credential_stamp = stamp
            except ModelServerError:
                self._close_client()
                raise
        self.client, self._client_seconds = client, seconds
        return client

    def _close_client(self):
        client, self.client = self.client, None
        if close := getattr(client, "close", None):
            with suppress(OSError):
                close()

    @contextmanager
    def retry_scope(self):
        """Keep the first ChatGPT registration through this request's retries."""
        token = RETRY_REGISTRATION.set(None)
        try:
            yield
        finally:
            RETRY_REGISTRATION.reset(token)

    @contextmanager
    def require_registration(self, registration_id):
        """Keep a turn on its admitted ChatGPT registration."""
        previous = self.required_registration_id
        self.required_registration_id = registration_id
        try:
            yield
        finally:
            self.required_registration_id = previous

    def request_options(self, *, encrypted=False, zero_temperature=False):
        """Request kwargs for this model's API from its server capabilities."""
        return self.server.request_options(
            self.api, encrypted=encrypted, zero_temperature=zero_temperature,
            cache_session_id=self.cache_session_id,
        )

    def quiet_effort(self):
        return features.quiet_effort(
            self.name, self.server, connection=self.server.connection_key(self.client),
        )

    def json_request(self, schema):
        """How to ask this model for JSON fitting `schema` (features.py)."""
        connection = self.server.connection_key(self.client)
        return features.json_request(
            self.name, self.api, schema, route=self.server.feature_route(connection),
        )

    @property
    def capabilities(self):
        """Effective passive ModelCapabilities for this model's chat role."""
        return self.capabilities_for("chat")

    def capabilities_for(self, role="chat"):
        """Effective passive ModelCapabilities for `(model, endpoint, api, role)`."""
        return self.server.capabilities_for(role, api=self.api)

    def _native_count_client(self, client):
        """Return a client suitable for native input-token counting, or None."""
        if not self.server.supports_input_token_count:
            return None
        if not self._scripted:
            return client
        if (getattr(client, "supports_native_counting", False)
                or hasattr(client, "post_json")
                or (hasattr(client, "post") and hasattr(client, "base_url"))):
            return client
        return None

    def prepare_request(self, conversation, schemas, *, max_output_tokens=None,
                        tool_choice=None, media_budget=None, total_budget=None):
        """Build the exact route-specific prepared request and accounting plan."""
        client = self.client_for(self.silence())
        connection = self.server.connection_key(client)
        effort = features.request_effort(self.name, self.server, self.effort,
                                         tools=bool(schemas), connection=connection)
        capped = smaller(max_output_tokens, self.server.max_output_tokens)
        try:
            return self.api.prepare_request(
                self.served_name,
                conversation,
                route=self._call_route(client),
                project=self.projections.project,
                tools=schemas,
                tool_choice=tool_choice,
                effort=effort,
                max_output_tokens=capped,
                capabilities=self.capabilities,
                media_budget=media_budget,
                total_budget=total_budget,
                client=self._native_count_client(client),
                **self.progress(connection=connection),
                **self.request_options(encrypted=True),
            )
        except QuotaExhausted as error:
            raise QuotaExhausted({
                **error.report, "server": self.server.name, "server_title": self.server.title,
            }) from None

    def call(self, conversation, schemas, check=None, on_delta=None,
             max_output_tokens=None, tool_choice=None, prepared=None):
        """One model call, streamed (complete). API errors, a silence past the
        timeout and replies that didn't complete are raised for the loop to
        handle (model_errors()); what `check` raises ends it at once. The
        effort is checked for the model, endpoint and attached tools.
        `max_output_tokens`: a cap on the reply (a compaction's handoff); None
        sends none. `tool_choice`: optional native tool-choice directive (e.g.
        "none" for cache-preserving handoffs). `prepared`: optional pre-built
        PreparedRequest so the exact counted request is sent."""
        if prepared is None and has_conversation_attachments(conversation):
            prepared = self.prepare_request(
                conversation, schemas, max_output_tokens=max_output_tokens, tool_choice=tool_choice,
            )
        seconds = self.silence()
        client = self.client_for(seconds)
        route = self._call_route(client)
        capped = smaller(max_output_tokens, self.server.max_output_tokens)
        connection = self.server.connection_key(client)
        effort = features.request_effort(self.name, self.server, self.effort,
                                         tools=bool(schemas), connection=connection)
        if prepared is not None:
            if prepared.route != route:
                raise UnsupportedModelRequest(
                    "The model connection changed after its request was prepared. Try again."
                )
            options = {"prepared_body": with_max_output_tokens(
                self.api.NAME, prepared.body, capped, supported=self.server.supports_max_output_tokens,
            )}
        else:
            options = dict(
                project=self.projections.project,
                tools=schemas, tool_choice=tool_choice, effort=effort, max_output_tokens=capped,
                **self.progress(connection=connection),
            )
        evidence = self.server.feature_route(connection)
        if self._scripted and not hasattr(client, "api_key"):
            evidence = None
        try:
            reply = complete(
                self.api, client, self.served_name, conversation,
                route=route,
                keep_continuation=self.server.keeps_continuation(self.api),
                silence=seconds, check=check, on_delta=on_delta,
                **options,
                **self.request_options(encrypted=True),
            )
        except model_errors() as error:
            features.observe(self.name, self.api, evidence, effort, bool(schemas), prepared, error)
            raise
        features.observe(self.name, self.api, evidence, effort, bool(schemas), prepared)
        reply.price = self.server.call_price(reply)
        cost = reply.reported_cost
        if (self.billing == "api" and type(cost) in (float, int) and 0 <= cost < 2**53
                and math.isfinite(cost) and registry.reports_usd(self.server.url)):
            reply.billed_dollars = cost
        return reply

    def _call_route(self, client):
        registration_id = None
        if self.server.uses_oauth:
            registration_id = getattr(client, "oauth_registration_id", None)
            if not registration_id:
                raise UnsupportedModelRequest("The sign-in client has no account registration.")
        return self.server.route_for(registration_id)

    def progress(self, *, connection=...):
        """The prompt progress field, where this model is measured to honour
        it: a long prompt's reading then keeps the call alive."""
        if connection is ...:
            connection = self.server.connection_key(self.client)
        if connection is not None and features.prefill_progress_sent(
            self.name, self.api, route=self.server.feature_route(connection),
        ):
            return {"prefill_progress": True}
        return {}
