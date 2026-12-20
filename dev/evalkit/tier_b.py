"""Budget, wire evidence, and disposable custody for live model proofs.

Use one TierBLedger per output directory and a WireBodyObserver around the
calls in the process. The observer tests every transport before admitting work.
"""

import base64
import json
import math
import os
import stat
import subprocess
import time
import tomllib
from collections.abc import Mapping
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import cache, wraps
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from threading import Lock
from unittest.mock import patch
from uuid import uuid4

import httpx2
from cryptography.fernet import Fernet, InvalidToken
from openai import OpenAI

import paths
from components.model import connect, features, servers
from components.model.apis import chat_completions, google_interactions, responses
from components.model.apis.multimodal import with_max_output_tokens
from components.usage.spend import call_dollars, call_weighted_tokens
from core import llm
from custody import CustodyError, CustodyLockedError, CustodyStore, FILE_FORMAT
from dev import lab
from operating_system.keyring import Keyring


DEFAULT_MAX_USD = 0.60
LEDGER_FILE = "usage-ledger.jsonl"
TOKEN_FIELDS = ("input_tokens", "cached_tokens", "output_tokens", "reasoning_tokens")
REPLY_PATHS = frozenset({"/responses", "/interactions", "/chat/completions"})
AUTH_HEADERS = frozenset({"authorization", "proxy-authorization", "x-goog-api-key", "x-api-key"})


class UnknownPriceError(ValueError):
    """A paid route has no usable catalog price."""


class BudgetExceeded(RuntimeError):
    """The proposed call would exceed the remaining spend cap."""


@dataclass(frozen=True)
class Price:
    billing: str
    rates: tuple | None
    reference_rates: tuple | None


def _nonnegative_number(value):
    return type(value) in (int, float) and 0 <= value < math.inf


def _rates(price):
    if isinstance(price, (tuple, list)) and len(price) == 3 and all(map(_nonnegative_number, price)):
        return tuple(price)
    return None


def price_for(model_name):
    """Resolve billed and reference USD per million tokens without network discovery."""
    if not isinstance(model_name, str) or not model_name:
        raise UnknownPriceError("An exact model name is required before dispatch.")
    try:
        server, _ = servers.resolve(model_name, check_endpoint=False, refresh=False)
    except servers.ModelServerError as error:
        raise UnknownPriceError(f"Cannot resolve a billed token price for {model_name}: {error}") from error
    billed = _rates(server.price) if server.billing != "subscription" else None
    if server.billing != "subscription" and billed is None:
        raise UnknownPriceError(f"No billed token price for {model_name}.")
    return Price(server.billing, billed, _rates(server.reference_price) or billed)


def _token_counts(usage):
    def read(*names):
        for name in names:
            value = usage.get(name) if isinstance(usage, Mapping) else getattr(usage, name, None)
            if type(value) is int and value >= 0:
                return value
        return None

    counts = {
        "input_tokens": read("input_tokens", "prompt_tokens"),
        "cached_tokens": read("cached_tokens"),
        "output_tokens": read("output_tokens", "completion_tokens"),
        "reasoning_tokens": read("reasoning_tokens"),
    }
    prompt, cached, output, reasoning = counts.values()
    if prompt is not None and cached is not None and cached > prompt:
        counts["cached_tokens"] = None
    if output is not None and reasoning is not None and reasoning > output:
        counts["reasoning_tokens"] = None
    return counts


def _usage_row(price, usage):
    counts = _token_counts(usage)
    prompt, cached, output, _ = counts.values()
    known = prompt is not None and output is not None and prompt + output > 0
    # Missing cache detail is billed at the higher input rate.
    billed_cache = cached if cached is not None else (
        prompt if price.rates and price.rates[0] > price.rates[1] else 0
    )
    dollars = (
        0.0 if price.billing == "subscription" else
        call_dollars(prompt, billed_cache, output, price.rates) if known else None
    )
    return {
        **counts, "cost_usd": dollars, "raw_tokens": prompt + output if known else None,
        "weighted_tokens": call_weighted_tokens(prompt, cached, output) if known else None,
    }


def cost_usd(model_name, usage):
    """Return billed USD for the reported usage, or None for unknown API usage.

    Output tokens include reasoning tokens. Cached tokens are a subset of input.
    """
    return _usage_row(price_for(model_name), usage)["cost_usd"]


def logged_usage(records, model_name=None):
    """Yield priced replies and compaction calls in log order, including fallbacks."""
    primary = model_name
    fallback = None
    prices = {}
    for record in records:
        entry = record.get("entry", record) if isinstance(record, Mapping) else getattr(record, "entry", record)
        kind, fields = (entry["type"], entry.get("fields", {})) if isinstance(entry, Mapping) else (
            entry.type, entry.fields or {},
        )
        if kind == "sessions/header":
            primary, fallback = fields.get("model", primary), None
        elif kind == "sessions/turn_end":
            fallback = None
        elif kind in ("sessions/switch_note", "sessions/harness_note"):
            change = fields.get("to")
            if isinstance(change, Mapping):
                change = change.get("model")
            if isinstance(change, str) and change:
                primary, fallback = change, None
            if fields.get("kind") == "fallback":
                fallback = fields.get("fallback") or (fields.get("model_failure") or {}).get("fallback")
        elif kind in ("chat/assistant_reply", "context/compaction_handoff"):
            handoff = kind == "context/compaction_handoff"
            usage = fields.get("handoff_call") if handoff else fields
            if usage is None:
                continue
            model = usage.get("fallback") or usage.get("model") or fallback or primary
            if not model:
                raise ValueError("A model is required to price logged usage.")
            if model not in prices:
                prices[model] = price_for(model)
            yield {"model": model, "kind": "handoff" if handoff else "reply",
                   **_usage_row(prices[model], usage)}


@cache
def _protected_homes():
    path = lab.required() / "scripts/protected_homes.py"
    spec = spec_from_file_location("zero_eval_protected_homes", path)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ProtectedHomesGuard:
    """Fingerprint all four homes immediately around the live work."""

    def __init__(self, receipt_path=None):
        self.receipt_path = Path(receipt_path) if receipt_path is not None else None
        self.homes = None
        self.before = None
        self.results = None
        self.differences = None

    def __enter__(self):
        self.homes = _protected_homes()
        if self.receipt_path is not None:
            self.homes.output_path(self.receipt_path.parent, Path.home(), None)
            self.homes.output_path(self.receipt_path, Path.home(), None)
        self.before = self.homes.snapshot_homes(self.homes.protected_paths(Path.home(), None))
        return self

    def __exit__(self, exc_type, _exc_val, _exc_tb):
        self.results, differences = self.homes.compare_homes(self.before)
        self.differences = list(differences)
        if self.receipt_path is not None:
            receipt = {
                "protected_homes": self.results,
                "unchanged": not differences,
                "unchanged_count": sum(1 for row in self.results.values() if row["unchanged"]),
                "total_count": len(self.results),
                "differences": self.differences,
                "block_exception": None if exc_type is None else exc_type.__name__,
            }
            payload = (json.dumps(receipt, indent=2, allow_nan=False) + "\n").encode("utf-8")
            with self.homes.open_output(self.receipt_path.parent, Path.home(), None) as directory:
                paths.write_whole_inside(directory.fd, self.receipt_path.name, payload, mode=0o600)
        if differences:
            raise RuntimeError(f"Protected homes changed: {', '.join(differences)}")


class TierBLedger:
    """Reserve before sending and atomically settle the same JSONL row.

    An interrupted process leaves a durable reservation. A new run needs a
    fresh ledger, so another runner cannot reuse the same spend allowance.
    """

    def __init__(self, out_dir, *, max_usd=DEFAULT_MAX_USD, check_home=None):
        if not _nonnegative_number(max_usd) or max_usd == 0:
            raise ValueError("max_usd must be a finite positive USD amount.")
        self.out_dir = Path(out_dir)
        self.max_usd = max_usd
        self.check_home = check_home
        self.spent_usd = 0.0
        self.reserved_usd = 0.0
        self._prices = {}
        self._rows = []
        self._lock = Lock()
        self._directory = None
        self._faulted = False

    @property
    def rows(self):
        with self._lock:
            return [dict(row) for row in self._rows]

    def __enter__(self):
        with ExitStack() as opened:
            directory = opened.enter_context(
                _protected_homes().open_output(self.out_dir, Path.home(), self.check_home),
            )
            fd = os.open(LEDGER_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                         0o600, dir_fd=directory.fd)
            try:
                os.fsync(fd)
                os.fsync(directory.fd)
            finally:
                os.close(fd)
            self._directory = directory.fd
            self._opened = opened.pop_all()
        return self

    def __exit__(self, *_):
        with self._lock:
            self._directory = None
            self._opened.close()

    def _write(self, rows):
        if self._directory is None:
            raise RuntimeError("Open the Tier B ledger before dispatch.")
        if self._faulted:
            raise RuntimeError("The Tier B ledger could not persist a previous attempt.")
        try:
            paths.write_whole_inside(
                self._directory, LEDGER_FILE,
                (json.dumps(row, allow_nan=False).encode() + b"\n" for row in rows), mode=0o600,
            )
        except BaseException:
            self._faulted = True
            raise
        self._rows = rows

    def _estimate(self, price, model_name, *, payload_bytes, max_output_tokens):
        if type(payload_bytes) is not int or payload_bytes < 0:
            raise ValueError("payload_bytes must be a nonnegative integer.")
        if price.rates is None:
            return 0.0
        if type(max_output_tokens) is not int or max_output_tokens <= 0:
            raise ValueError(f"Paid model {model_name} needs a wire output token limit.")
        hit, miss, output = price.rates
        return ((max(1, payload_bytes) + 4096) * max(hit, miss)
                + max(128, max_output_tokens) * output) / 1_000_000

    def reserve(self, model_name, route, *, payload_bytes, max_output_tokens):
        """Reserve at the worst input rate, using one token per byte plus framing."""
        price = price_for(model_name)
        estimated = self._estimate(
            price, model_name, payload_bytes=payload_bytes, max_output_tokens=max_output_tokens,
        )
        with self._lock:
            projected = self.spent_usd + self.reserved_usd + estimated
            if projected > self.max_usd:
                raise BudgetExceeded(f"{model_name} would spend ${projected:.6f} against a ${self.max_usd:g} cap.")
            attempt = len(self._rows) + 1
            row = {"attempt": attempt, "model": model_name, "route": route,
                   "reserved_usd": estimated, "cumulative_usd": self.spent_usd,
                   "status": "reserved", **_usage_row(price, None)}
            self._write([*self._rows, row])
            self._prices[attempt] = price
            self.reserved_usd += estimated
            return attempt

    def revalidate(self, attempt, *, payload_bytes, max_output_tokens):
        """Raise an open reservation atomically if the finalized wire request costs more."""
        with self._lock:
            if self._faulted:
                raise RuntimeError("The Tier B ledger could not persist a previous attempt.")
            if attempt not in self._prices:
                raise ValueError(f"Attempt {attempt} is not reserved or was already settled.")
            price = self._prices[attempt]
            current = self._rows[attempt - 1]
            estimated = self._estimate(
                price, current["model"], payload_bytes=payload_bytes, max_output_tokens=max_output_tokens,
            )
            if estimated <= current["reserved_usd"]:
                return current["reserved_usd"]
            other_reserved = sum(
                self._rows[index - 1]["reserved_usd"] for index in self._prices if index != attempt
            )
            projected = self.spent_usd + other_reserved + estimated
            if projected > self.max_usd:
                raise BudgetExceeded(
                    f"{current['model']} would spend ${projected:.6f} against a ${self.max_usd:g} cap."
                )
            rows = self._rows.copy()
            rows[attempt - 1] = {**current, "reserved_usd": estimated}
            self._write(rows)
            self.reserved_usd = sum(rows[index - 1]["reserved_usd"] for index in self._prices)
            return estimated

    def settle(self, attempt, usage=None, *, status="completed"):
        """Replace one reservation, retaining its estimated cost when usage is unavailable."""
        with self._lock:
            if attempt not in self._prices:
                raise ValueError(f"Attempt {attempt} is not reserved or was already settled.")
            price = self._prices[attempt]
            current = self._rows[attempt - 1]
            used = _usage_row(price, usage)
            actual = used["cost_usd"]
            reserved = current["reserved_usd"]
            spent = self.spent_usd + (reserved if actual is None else actual)
            if status == "completed" and used["raw_tokens"] is None:
                status = "missing_usage"
            row = {**current, **used, "cumulative_usd": spent, "status": status}
            rows = self._rows.copy()
            rows[attempt - 1] = row
            self._write(rows)
            del self._prices[attempt]
            self.reserved_usd = sum(rows[index - 1]["reserved_usd"] for index in self._prices)
            self.spent_usd = spent
            return dict(row)


def _value(row, field):
    return row.get(field) if isinstance(row, Mapping) else getattr(row, field, None)


def _event_usage(api_name, event):
    if api_name == google_interactions.NAME:
        usage = _value(_value(event, "interaction"), "usage")
        if usage is not None:
            prompt = usage.get("total_input_tokens")
            if prompt is None:
                prompt = usage.get("raw_prompt_token")
            thoughts = usage.get("total_thought_tokens")
            output = usage.get("total_output_tokens")
            return {"input_tokens": prompt,
                    "cached_tokens": usage.get("total_cached_tokens"), "reasoning_tokens": thoughts,
                    "output_tokens": (output + (thoughts or 0) if type(output) is int else None)}
        return None
    is_responses = api_name == responses.NAME
    upstream = _value(event, "response") if is_responses else event
    usage = _value(upstream, "usage")
    if usage is None:
        return None
    input_field, output_field = ("input", "output") if is_responses else ("prompt", "completion")
    cached = _value(_value(usage, f"{input_field}_tokens_details"), "cached_tokens")
    if cached is None and not is_responses:
        cached = _value(usage, "prompt_cache_hit_tokens")
    return {"input_tokens": _value(usage, f"{input_field}_tokens"),
            "output_tokens": _value(usage, f"{output_field}_tokens"),
            "cached_tokens": cached,
            "reasoning_tokens": _value(_value(usage, f"{output_field}_tokens_details"), "reasoning_tokens")}


def _output_limit(body, api_name):
    if api_name == google_interactions.NAME:
        config = body.get("generation_config")
        return config.get("max_output_tokens") if isinstance(config, Mapping) else None
    if api_name == chat_completions.NAME:
        return body.get("max_completion_tokens", body.get("max_tokens"))
    return body.get("max_output_tokens")


def _bound_request(api_name, request, limit):
    if (body := request.get("prepared_body")) is None:
        request["max_output_tokens"] = min(request.get("max_output_tokens") or limit, limit)
        return
    limit = min(_output_limit(body, api_name) or limit, limit)
    if api_name == chat_completions.NAME and "max_tokens" in body and "max_completion_tokens" not in body:
        request["prepared_body"] = {**body, "max_tokens": limit}
    else:
        request["prepared_body"] = with_max_output_tokens(api_name, body, limit)


class _MeasuredCall:
    """Carry a call's identity into the streaming thread and observe its usage."""

    def __init__(self, api, observer, model, route):
        self.api = api
        self.observer = observer
        self.model = model
        self.route = route
        self.usage = None
        self.attempt = None
        self.closed = False
        self.lock = Lock()

    def __getattr__(self, key):
        return getattr(self.api, key)

    def open_stream(self, client, *args, **kwargs):
        token = self.observer._current_call.set(self)
        try:
            # Keep the spend check on this client even if a cancelled reader outlives the observer.
            return self.api.open_stream(_ObservedClient(client, self.dispatch, self.observer._active_request), *args, **kwargs)
        finally:
            self.observer._current_call.reset(token)

    def fold(self, draft, event):
        if (usage := _event_usage(self.api.NAME, event)) is not None:
            self.usage = usage
        return self.api.fold(draft, event)

    def dispatch(self, path, body, headers):
        if path not in REPLY_PATHS:
            return None
        with self.lock:
            if self.closed or self.attempt is not None:
                raise RuntimeError("The model call is closed or has already dispatched.")
            self.attempt = self.observer.ledger.reserve(
                self.model, self.route,
                payload_bytes=len(json.dumps(body).encode()), max_output_tokens=_output_limit(body, self.api.NAME),
            )
            return self.observer._record(path, body, headers)

    def revalidate(self, payload_bytes, max_output_tokens):
        with self.lock:
            if self.closed or self.attempt is None:
                raise RuntimeError("The model call is closed or has not reserved an attempt.")
            return self.observer.ledger.revalidate(
                self.attempt, payload_bytes=payload_bytes, max_output_tokens=max_output_tokens,
            )

    def settle(self, status):
        with self.lock:
            self.closed = True
            if self.attempt is not None:
                self.observer.ledger.settle(self.attempt, self.usage, status=status)


@dataclass(frozen=True, repr=False)
class WireRequest:
    path: str
    body: object
    headers: dict


def _finalized_body(request):
    if isinstance(request.stream, httpx2.SyncByteStream):
        raw = b"".join(request.stream)
        request._content = raw
        if not isinstance(request.stream, httpx2.ByteStream):
            request.stream = httpx2.ByteStream(raw)
    else:
        raw = request.read()
    if not raw:
        return raw, raw
    try:
        return raw, json.loads(raw)
    except (ValueError, UnicodeError):
        return raw, raw


def _safe_headers(headers):
    items = headers.multi_items() if hasattr(headers, "multi_items") else headers.items()
    safe = {}
    for key, value in items:
        lower = key.lower()
        if lower in AUTH_HEADERS:
            continue
        safe[lower] = f"{safe[lower]}, {value}" if lower in safe else value
    return safe


class _ObservedClient:
    def __init__(self, client, observe, active_request):
        self.client = client
        self.observe = observe
        self.active_request = active_request

    def __getattr__(self, key):
        return getattr(self.client, key)

    def post(self, path, **options):
        headers = (options.get("options") or {}).get("headers", {})
        slot = self.observe(path, options["body"], headers)
        if slot is None:
            return self.client.post(path, **options)
        token = self.active_request.set(slot)
        try:
            return self.client.post(path, **options)
        finally:
            self.active_request.reset(token)

    def post_stream(self, path, body):
        slot = self.observe(path, body, self.client.headers())
        if slot is None:
            return self.client.post_stream(path, body)
        token = self.active_request.set(slot)
        try:
            return self.client.post_stream(path, body)
        finally:
            self.active_request.reset(token)


_OBSERVER_LOCK = Lock()


class WireBodyObserver:
    """Observe final JSON sends, with optional spend admission for inference."""

    def __init__(self, *, ledger=None, max_output_tokens=1024):
        if type(max_output_tokens) is not int or max_output_tokens <= 0:
            raise ValueError("max_output_tokens must be a positive integer.")
        self.ledger = ledger
        self.max_output_tokens = max_output_tokens
        self.requests = []
        self.observer_sentinel_self_test = None
        self._stack = None
        self._sentinel = ContextVar("tier_b_sentinel", default=None)
        self._model = ContextVar("tier_b_model", default=None)
        self._current_call = ContextVar("tier_b_call", default=None)
        self._active_request = ContextVar("tier_b_active_request", default=None)
        self._lock = Lock()

    def __enter__(self):
        if not _OBSERVER_LOCK.acquire(blocking=False):
            raise RuntimeError("A Tier B wire observer is already active in this process.")
        stack = ExitStack()
        stack.callback(_OBSERVER_LOCK.release)
        self.observer_sentinel_self_test = None
        try:
            for module, names in ((responses, ("stream_response", "count_input_tokens")),
                                  (chat_completions, ("stream_completion",))):
                for name in names:
                    stack.enter_context(patch.object(module, name, self._observe_post(getattr(module, name))))
            client = google_interactions.InteractionsClient
            for name in ("post_stream", "post_json"):
                stack.enter_context(patch.object(client, name, self._observe_interactions(getattr(client, name))))
            stack.enter_context(
                patch.object(
                    httpx2.Client,
                    "_send_single_request",
                    self._observe_transport_send(httpx2.Client._send_single_request),
                )
            )
            self._stack = stack
            self.run_sentinel_self_test()
            if self.ledger is not None:
                self._measure_model_calls(stack)
            return self
        except BaseException:
            self._stack = None
            stack.close()
            raise

    def __exit__(self, *exc):
        stack, self._stack = self._stack, None
        return stack.__exit__(*exc)

    def _observe_post(self, operation):
        @wraps(operation)
        def send(client, *args, **kwargs):
            return operation(_ObservedClient(client, self._capture, self._active_request), *args, **kwargs)
        return send

    def _observe_interactions(self, operation):
        @wraps(operation)
        def send(client, path, body):
            slot = self._capture(path, body, client.headers())
            if slot is None:
                return operation(client, path, body)
            token = self._active_request.set(slot)
            try:
                return operation(client, path, body)
            finally:
                self._active_request.reset(token)
        return send

    def _observe_transport_send(self, operation):
        @wraps(operation)
        def send(http_client, request):
            if (slot := self._active_request.get()) is not None:
                container, index = slot
                raw_bytes, body = _finalized_body(request)
                safe = _safe_headers(request.headers)
                if container is self.requests:
                    with self._lock:
                        existing = container[index]
                        container[index] = WireRequest(existing.path, body, safe)
                else:
                    existing = container[index]
                    container[index] = WireRequest(existing.path, body, safe)
                if (
                    self.ledger is not None
                    and (call := self._current_call.get()) is not None
                    and existing.path in REPLY_PATHS
                    and call.attempt is not None
                ):
                    finalized_limit = _output_limit(body, call.api.NAME) if isinstance(body, Mapping) else None
                    call.revalidate(payload_bytes=len(raw_bytes), max_output_tokens=finalized_limit)
            return operation(http_client, request)
        return send

    def _capture(self, path, body, headers):
        if self._sentinel.get() is None and self.observer_sentinel_self_test != "passed":
            raise RuntimeError("Run the wire observer sentinel test before dispatch.")
        if self._sentinel.get() is None and self.ledger is not None and path in REPLY_PATHS:
            if self._current_call.get() is None:
                raise RuntimeError("Use the wire observer's complete() for standalone inference.")
            return None
        return self._record(path, body, headers)

    def _record(self, path, body, headers):
        request = WireRequest(path, json.loads(json.dumps(body)), _safe_headers(headers))
        if (sentinel := self._sentinel.get()) is not None:
            sentinel.append(request)
            return sentinel, len(sentinel) - 1
        with self._lock:
            self.requests.append(request)
            return self.requests, len(self.requests) - 1

    def run_sentinel_self_test(self):
        """Check all five sends through the actual adapters on a mock transport."""
        if self._stack is None:
            with self:
                return self.observer_sentinel_self_test
        captured, delivered = [], []
        sent_session_ids = []
        sent_late_headers = []
        sent_late_bodies = []
        token = self._sentinel.set(captured)
        sentinel = f"observer-{uuid4().hex}"
        late_header = "x-tier-b-late-sentinel"
        late_value = f"late-{sentinel}"
        late_body_key = "tier_b_late_body_sentinel"
        late_body_value = f"body-{sentinel}"
        root = "https://wire-observer.test"
        count_path = f"/models/{sentinel}:countTokens"
        expected = ["/responses", "/responses/input_tokens", "/interactions", count_path, "/chat/completions"]

        def inject_late_header(request):
            request.headers[late_header] = late_value

        def inject_late_body(request):
            payload = json.loads(request.read())
            payload[late_body_key] = late_body_value
            encoded = json.dumps(payload).encode("utf-8")
            request._content = encoded
            request.stream = httpx2.ByteStream(encoded)
            request.headers["content-length"] = str(len(encoded))

        def fake(request):
            delivered_body = json.loads(request.content)
            delivered.append((request.url.path, delivered_body))
            sent_late_headers.append(request.headers.get(late_header))
            sent_late_bodies.append(delivered_body.get(late_body_key))
            if request.url.path == "/responses":
                sent_session_ids.append(request.headers.get("session_id"))
            if request.url.path.endswith("/input_tokens"):
                return httpx2.Response(200, json={"input_tokens": 1})
            if request.url.path == count_path:
                return httpx2.Response(200, json={"totalTokens": 1})
            return httpx2.Response(200, text="data: [DONE]\n\n", headers={"Content-Type": "text/event-stream"})

        try:
            with httpx2.Client(
                transport=httpx2.MockTransport(fake),
                event_hooks={"request": [inject_late_header, inject_late_body]},
            ) as http:
                openai = OpenAI(base_url=root, api_key="sentinel", max_retries=0, http_client=http)
                body = {"model": sentinel, "input": []}
                responses.open_stream(openai, sentinel, (), prepared_body=body, tool_namespace="zero",
                                      cache_session_id=sentinel).close()
                responses.count_input_tokens(openai, body, route=sentinel)
                google = google_interactions.InteractionsClient(root, "sentinel", 2)
                google._http.close()
                google._http = http
                google_interactions.open_stream(google, sentinel, (), prepared_body=body).close()
                google_interactions.count_input_tokens(google, body, route=sentinel)
                chat_completions.open_stream(openai, sentinel, (), prepared_body={
                    "model": sentinel, "messages": [], "extra_body": {"return_progress": True},
                }).close()
            for path in expected:
                observed = [row for row in captured if row.path == path]
                sent = [body for endpoint, body in delivered if endpoint == path]
                if len(observed) != 1 or sentinel not in json.dumps(observed[0].body):
                    raise AssertionError(f"Wire observer sentinel missed the final {path} send.")
                if observed[0].headers.get(late_header) != late_value:
                    raise AssertionError(f"Wire observer sentinel missed late-added header on {path}.")
                if (not isinstance(observed[0].body, Mapping)
                        or observed[0].body.get(late_body_key) != late_body_value):
                    raise AssertionError(f"Wire observer sentinel missed late-mutated body on {path}.")
                if sent != [observed[0].body]:
                    raise AssertionError(f"Wire observer sentinel body diverged from delivered {path} send.")
                if observed[0].headers.keys() & AUTH_HEADERS:
                    raise AssertionError(f"Wire observer sentinel captured an auth header on {path}.")
            if sent_late_headers != [late_value] * len(expected):
                raise AssertionError("Wire observer sentinel hook did not attach the late-added header.")
            if sent_late_bodies != [late_body_value] * len(expected):
                raise AssertionError("Wire observer sentinel hook did not attach the late-mutated body.")
            if captured[0].headers.get("session_id") != sentinel or sent_session_ids != [sentinel]:
                raise AssertionError("Wire observer sentinel missed the Responses session_id header.")
        except BaseException:
            self.observer_sentinel_self_test = "failed"
            raise
        finally:
            self._sentinel.reset(token)
        self.observer_sentinel_self_test = "passed"
        return self.observer_sentinel_self_test

    def _measure_model_calls(self, stack):
        def name_of(model, *_args, **_options):
            return model.name

        def connection_name(_url, _key, model, _api, *, server=None, route=None, **_options):
            server = route.name if route is not None else server
            return f"{server}/{model}" if server else model

        def feature_name(model, *_args, **_options):
            return model

        bindings = ((servers.Model, "call", name_of), (connect, "test_call", connection_name),
                    (features, "measure", feature_name))
        for owner, name, identify in bindings:
            stack.enter_context(patch.object(owner, name, self._name_call(getattr(owner, name), identify)))
        for owner in (servers, connect, features):
            stack.enter_context(patch.object(owner, "complete", self._measure_complete(owner.complete)))

    def _name_call(self, operation, identify):
        @wraps(operation)
        def call(*args, **kwargs):
            token = self._model.set(identify(*args, **kwargs))
            try:
                return operation(*args, **kwargs)
            finally:
                self._model.reset(token)
        return call

    def _measure_complete(self, complete):
        @wraps(complete)
        def call(api, client, model, conversation, **request):
            return self._complete(complete, self._model.get(), api, client, model, conversation, request)
        return call

    def complete(self, model_name, api, client, served_name, conversation, **request):
        """Measure a standalone low-level call with its exact configured model name."""
        return self._complete(llm.complete, model_name, api, client, served_name, conversation, request)

    def _complete(self, complete, model_name, api, client, served_name, conversation, request):
        if self.ledger is None:
            return complete(api, client, served_name, conversation, **request)
        if self._stack is None:
            raise RuntimeError("Open the wire observer before dispatch.")
        if api.NAME not in (responses.NAME, chat_completions.NAME, google_interactions.NAME):
            raise ValueError(f"Tier B cannot account for the {api.NAME} transport.")
        if getattr(client, "max_retries", 0) != 0:
            raise ValueError("Tier B accounts for each attempt. Set SDK max_retries=0.")
        price = price_for(model_name)
        if price.rates is not None:
            _bound_request(api.NAME, request, self.max_output_tokens)
        route = request.get("route") or model_name.partition("/")[0]
        call = _MeasuredCall(api, self, model_name, route)
        try:
            reply = complete(call, client, served_name, conversation, **request)
        except (KeyboardInterrupt, SystemExit):
            call.settle("aborted")
            raise
        except BaseException:
            call.settle("failed")
            raise
        call.settle("completed")
        return reply

    def count_secret_matches(self, secrets, *, disk_roots=(), disposable_home=None, extra=(), argv=()):
        """Count leaks without including the secret values in the evidence."""
        needles = {value for value in secrets if isinstance(value, str) and value}
        if not needles:
            return 0
        disk_needles = {form.encode() for value in needles for form in (
            value, json.dumps(value, ensure_ascii=True)[1:-1], json.dumps(value, ensure_ascii=False)[1:-1],
        )}
        excluded = Path(disposable_home).absolute() / "custody" / "auth.local.json" if disposable_home else None

        def count_value(value):
            if isinstance(value, str):
                return sum(value.count(needle) for needle in needles)
            if isinstance(value, bytes):
                return sum(value.count(needle) for needle in disk_needles)
            if isinstance(value, os.PathLike):
                return count_value(os.fspath(value))
            if isinstance(value, Mapping):
                return sum(count_value(key) + count_value(child) for key, child in value.items())
            if isinstance(value, (list, tuple)):
                return sum(count_value(child) for child in value)
            return 0

        def count_path(path):
            if path == excluded:
                return 0
            mode = path.lstat().st_mode
            if stat.S_ISDIR(mode):
                return sum(count_path(child) for child in path.iterdir())
            if stat.S_ISREG(mode):
                data = path.read_bytes()
                return sum(data.count(needle) for needle in disk_needles)
            return 0

        with self._lock:
            captures = tuple(self.requests)
        return (sum(count_path(Path(root).absolute()) for root in disk_roots)
                + sum(count_value(row.body) + count_value(row.headers) for row in captures)
                + count_value(extra)
                + count_value(argv))


def assert_followup_replays_call(followup_body, call_id):
    """Verify one stateless follow-up body replays `call_id` with zero unsent top-level IDs."""
    if not isinstance(followup_body, Mapping):
        raise AssertionError("Follow-up request body must be a JSON object.")
    if not isinstance(call_id, str) or not call_id:
        raise AssertionError("A non-empty call_id is required to verify follow-up replay.")
    if followup_body.get("store") is not False:
        raise AssertionError("Stateless follow-up body must set store=False.")
    items = followup_body.get("input")
    if not isinstance(items, (list, tuple)):
        raise AssertionError("Follow-up request body is missing its input list.")
    matched_call = False
    for item in items:
        if not isinstance(item, Mapping):
            continue
        item_type = item.get("type")
        if item_type in responses.UNSENT_ID_TYPES and "id" in item:
            raise AssertionError(f"Found a top-level id on a stateless {item_type} item.")
        if item_type == "function_call" and item.get("call_id") == call_id:
            if not item.get("name"):
                raise AssertionError(f"Replayed function_call for {call_id} is missing its name.")
            matched_call = True
    if not matched_call:
        raise AssertionError(f"Follow-up body did not replay function_call with call_id={call_id!r}.")


def assert_stateless_replay_clean(bodies):
    """Require a replayed assistant item and an absence of unsent server IDs."""
    replayed = 0
    for body in bodies:
        if body.get("store") is not False:
            continue
        for item in body.get("input", ()):
            if not isinstance(item, Mapping) or item.get("type") not in responses.UNSENT_ID_TYPES:
                continue
            if "id" in item:
                raise AssertionError(f"Found a top-level id on a stateless {item['type']} item.")
            match item["type"]:
                case "message":
                    replayed += bool(item.get("role") == "assistant" and item.get("content"))
                case "function_call":
                    replayed += bool(item.get("call_id") and item.get("name"))
                case "reasoning":
                    replayed += responses._sanitize_replay_item(dict(item), encrypted_reasoning=False) is not None
    if not replayed:
        raise AssertionError("No replayed assistant items survived in stateless Responses input.")


def _source_store(directory):
    keyring = (Keyring(directory, "zero-auth-custody")
               if (directory / "auth.sealed").exists(follow_symlinks=False) else None)
    return CustodyStore(directory, keyring=keyring)


def _read_regular(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise ValueError(f"Expected an owned regular credential file at {path}.")
        return stream.read()


def _read_registry_json(directory):
    try:
        raw = _read_regular(directory / "auth.json")
    except FileNotFoundError:
        return None
    except OSError:
        raise CustodyError("Cannot open credential file auth.json.") from None
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeError, RecursionError):
        raise CustodyError("Credential file auth.json is corrupt.") from None
    if not isinstance(data, dict):
        raise CustodyError("Credential file auth.json has an unsupported format.")
    return data


def _custody_file_format(registry):
    value = registry.get(paths.FILE_FORMAT_KEY)
    if type(value) is not int:
        raise CustodyError("Credential file auth.json has an unsupported format.")
    return value


def _unseal_custody(token, directory):
    try:
        key = Keyring(directory, "zero-auth-custody").get()
        if key is not None:
            return Fernet(key).decrypt(token)
    except (OSError, TypeError, ValueError, InvalidToken, subprocess.TimeoutExpired):
        pass
    raise CustodyLockedError("Credential store is locked. Unlock the OS keyring.")


def _read_v1_static_api_keys(directory, registry, approved):
    # Read baseline file_format 1 custody stores without mutating or locking the source home.
    if (set(registry) != {paths.FILE_FORMAT_KEY, "storage_backend", "entries", "receipts"}
            or registry["storage_backend"] not in ("keyring", "local_file")
            or not isinstance(registry["entries"], dict)
            or not isinstance(registry["receipts"], dict)):
        raise CustodyError("Credential registry is invalid.")
    backend = registry["storage_backend"]
    secret_files = {"keyring": "auth.sealed", "local_file": "auth.local.json"}
    secret_name = secret_files[backend]
    other_name = secret_files["local_file" if backend == "keyring" else "keyring"]
    if (directory / other_name).exists(follow_symlinks=False):
        raise CustodyError("Credential files conflict with the recorded storage backend.")
    matches = []
    for ref, row in registry["entries"].items():
        if not isinstance(row, dict) or row.get("ref_id") != ref:
            raise CustodyError("Credential registry entry is invalid.")
        name = row.get("target")
        if (isinstance(name, str) and (approved is None or name in approved)
                and {"owner", "kind", "parts", "url", "slot_id"} <= row.keys()
                and servers.is_model_key(row, name)):
            if not isinstance(row["url"], str) or not isinstance(row["slot_id"], str) or not row["slot_id"]:
                raise CustodyError("Credential registry entry is invalid.")
            matches.append((name, row))
    if not matches:
        return {}
    try:
        raw_slots = _read_regular(directory / secret_name)
    except FileNotFoundError:
        raise CustodyError("Credential secret file is missing.") from None
    except OSError:
        raise CustodyError(f"Cannot open credential file {secret_name}.") from None
    if backend == "keyring":
        raw_slots = _unseal_custody(raw_slots, directory)
    try:
        slot_data = json.loads(raw_slots)
    except (ValueError, UnicodeError, RecursionError):
        raise CustodyError(f"Credential file {secret_name} is corrupt.") from None
    if (not isinstance(slot_data, dict)
            or set(slot_data) != {paths.FILE_FORMAT_KEY, "slots"}
            or type(slot_data[paths.FILE_FORMAT_KEY]) is not int
            or slot_data[paths.FILE_FORMAT_KEY] != 1
            or not isinstance(slot_data["slots"], dict)):
        raise CustodyError(f"Credential file {secret_name} has an unsupported format.")
    slots = slot_data["slots"]
    keys = {}
    for name, row in matches:
        values = slots.get(row["slot_id"])
        if (not isinstance(values, dict) or set(values) != {"api_key"}
                or not isinstance(values["api_key"], str) or not values["api_key"]):
            raise CustodyError("A saved credential is missing its secret slot.")
        keys[name] = {"url": row["url"], "api_key": values["api_key"]}
    return keys


def read_static_api_keys(source, providers=None):
    """Read approved provider keys by reference without opening a custody writer."""
    if source is None:
        return {}
    path = Path(source).expanduser()
    if path.is_dir() and not (path / "auth.json").exists(follow_symlinks=False):
        home = path.parent if path.name == "custody" else path
        path = (home / "custody" if (home / "custody" / "auth.json").exists(follow_symlinks=False)
                else home / "keys.toml")
    approved = None if providers is None else frozenset(providers)
    if path.is_dir():
        registry = _read_registry_json(path)
        if registry is None:
            return {}
        file_format = _custody_file_format(registry)
        if file_format == 1:
            return _read_v1_static_api_keys(path, registry, approved)
        if file_format != FILE_FORMAT:
            raise CustodyError("Credential file auth.json has an unsupported format.")
        store = _source_store(path)
        keys = {}
        for ref, row in store.entries().items():
            name = row["target"]
            if (approved is None or name in approved) and servers.is_model_key(row, name):
                saved = store.get_credential(ref)
                if saved is not None and servers.is_model_key(saved[0], name):
                    keys[name] = {"url": saved[0]["url"], "api_key": saved[1]["api_key"]}
        return keys
    try:
        table = tomllib.loads(_read_regular(path.resolve(strict=True)).decode())
    except FileNotFoundError:
        return {}
    return {name: {part: row[part] for part in ("api_key", "url") if part in row}
            for name, row in table.items() if isinstance(row, dict)
            and (approved is None or name in approved) and isinstance(row.get("api_key"), str)}


def disposable_environment(home, base_env=None, *, key_envs=()):
    """Environment for a disposable, file-backed custody home."""
    environment = dict(os.environ if base_env is None else base_env)
    omitted = {"ZERO_CUSTODY_DIR", "ZERO_APP_NAME", "ZERO_DEVICE_NAME", *key_envs}
    omitted.update(row["key_env"] for row in servers.catalog().values() if "key_env" in row)
    for name in omitted:
        environment.pop(name, None)
    environment.update(ZERO_HOME=str(home), ZERO_CUSTODY_BACKEND="local_file")
    return environment


def seed_disposable_custody(source_home, disposable_home, *, providers, base_env=None):
    """Seed only approved saved model keys. Return the isolated env and scan values."""
    home = Path(disposable_home).resolve()
    if home == Path("/tmp") or not home.is_relative_to("/tmp"):
        raise ValueError("Disposable custody needs a fresh home under /tmp.")
    _protected_homes().output_path(home, Path.home(), None)
    home.mkdir(mode=0o700)
    paths.prepare_home(home)
    seeds = read_static_api_keys(source_home, providers)
    catalog = servers.catalog()
    secrets = []
    with CustodyStore(home / "custody").changing() as change:
        change.prepare()
        for name, row in seeds.items():
            provider = catalog.get(name, {})
            if provider.get("auth") is not None or row["api_key"] in ("", servers.NO_KEY):
                continue
            url = servers.credential_url(row.get("url") or provider.get("url"))
            key = connect.check_api_key(row["api_key"])
            change.save("add", servers.credential_labels(name, url), {"api_key": key})
            secrets.append(key)
    return disposable_environment(home, base_env), secrets


@dataclass(frozen=True)
class SiwcAccessToken:
    expires_at: int | float | None = None
    access_token: str | None = field(default=None, repr=False)
    has_refresh: bool = False


def _unseal_siwc(token, home):
    try:
        key = Keyring(home, "zero-siwc").get()
        if key is not None:
            return json.loads(Fernet(key).decrypt(token))
    except (OSError, TypeError, ValueError, InvalidToken, subprocess.TimeoutExpired):
        pass
    raise ValueError("Cannot read sealed ChatGPT sign-in. Unlock its OS keyring.")


def _legacy_siwc_token(path, provider):
    source = path.resolve(strict=True)
    raw = _read_regular(source)
    data = _unseal_siwc(raw.strip(), source.parent) if raw.startswith(b"gAAAA") else json.loads(raw)
    if not isinstance(data, dict):
        return None
    registrations = data.get("registrations")
    if not isinstance(registrations, dict):
        return None
    active_id = data.get("active_registration_id")
    active = registrations.get(active_id) if isinstance(active_id, str) else None
    if not isinstance(active, dict) or active.get("signing_out") or active.get("reauthorize"):
        return None
    if "scopes" in active:
        scopes = active["scopes"]
        if (not isinstance(scopes, list)
                or any(not isinstance(scope, str) for scope in scopes)
                or not provider.allows_inference(scopes)):
            return None
    credentials = active.get("credentials")
    if isinstance(credentials, str):
        credentials = _unseal_siwc(credentials.encode("ascii"), source.parent)
    return _value(credentials, "access_token")


def inspect_siwc_access_token_expiry(source_home):
    """Read JWT expiry and expose only an access token with more than 120s left."""
    from components.model.auth_providers import OPENAI_SIWC

    home = Path(source_home).resolve()
    directory = home / "custody"
    token = None
    registry_data = _read_registry_json(directory)
    file_format = _custody_file_format(registry_data) if registry_data is not None else None
    if file_format == FILE_FORMAT:
        store = _source_store(directory)
        registry = store.registry()
        provider = registry["providers"].get(OPENAI_SIWC.auth_id, {})
        if (ref := provider.get("active_ref_id")) is not None:
            saved = store.get_credential(ref)
            if saved is not None and OPENAI_SIWC.provider.not_ready_reason(saved[0]) is None:
                token = saved[1].get("access_token")
        if OPENAI_SIWC.auth_id not in registry["providers"] and (home / "siwc.json").is_file():
            token = _legacy_siwc_token(home / "siwc.json", OPENAI_SIWC.provider)
    elif file_format in (None, 1):
        if (home / "siwc.json").is_file():
            token = _legacy_siwc_token(home / "siwc.json", OPENAI_SIWC.provider)
    else:
        raise CustodyError("Credential file auth.json has an unsupported format.")
    if not isinstance(token, str):
        return SiwcAccessToken()
    try:
        _, payload, _ = token.split(".")
        claims = json.loads(base64.b64decode(payload + "=" * (-len(payload) % 4), b"-_", validate=True))
        expiry = claims.get("exp") if isinstance(claims, dict) else None
    except ValueError:
        return SiwcAccessToken()
    if not _nonnegative_number(expiry):
        return SiwcAccessToken()
    return SiwcAccessToken(expiry, token if expiry > time.time() + 120 else None)
