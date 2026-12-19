"""One streamed call to a model server, in whichever API the server speaks.

Every call streams through `complete`, with one clock on the model's silence,
a stop that returns at once, and each event handed on as it comes. The API is
given, as the model component has it (model/apis/: each API's request, and
how its events fold into the draft); which model, at which server, with
which key, is the model component's too.
"""

import queue
import threading
import time
import unicodedata
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit, urlunsplit

from core import entries

import httpx2


NO_KEY = "none"
STREAM_QUEUE_MAX = 256

QUOTA_CODES = frozenset({
    "subscription_sharing_usage_limit_exceeded",
    "usage_limit_reached",
    "insufficient_quota",
    "quota_exhausted",
    "usage_not_included",
    "workspace_member_usage_limit_reached",
})


class InvalidHistory(ValueError):
    """A model request would split a call from its result."""


def tool_entries(entry):
    calls, results = [], []
    for node, origin, _, _ in entries.walk(
        entry, include_private=False, stop_at="tool_result"
    ):
        if origin == "model" and entries.has(node, "tool_call"):
            calls.append(node)
        if origin == "tool" and entries.has(node, "tool_result"):
            results.append(node)
    return tuple(calls), tuple(results)


def tool_timeline(conversation, tools_of=tool_entries):
    """Pair each result to its call in timeline order, using the wire ID."""
    pending = {}
    for entry in conversation:
        calls, results = tools_of(entry)
        if calls and pending:
            break
        for call in calls:
            call_id = entries.call_id(call)
            entry_id = call.id or call_id
            aliases = {entry_id, call_id}
            if not entries.nonempty(call_id) or aliases & pending.keys():
                raise InvalidHistory("tool calls need distinct nonempty ids")
            pending.update((alias, (entry_id, call_id)) for alias in aliases)
        paired = []
        for result in results:
            target = entries.linked_to(result, "answers")
            if target not in pending:
                raise InvalidHistory(f"tool result has no matching call: {target}")
            entry_id, call_id = pending[target]
            pending.pop(entry_id)
            pending.pop(call_id, None)
            paired.append((result, call_id))
        yield entry, calls, tuple(paired), bool(pending)
    if pending:
        missing = ", ".join(sorted({call_id for _, call_id in pending.values()}))
        raise InvalidHistory(f"missing tool results: {missing}")


def tool_batches(conversation, tools_of=tool_entries):
    """Keep all results adjacent to their call on the wire, deferring intervening messages."""
    batch = None
    results, intervening = [], []
    for entry, calls, paired, pending in tool_timeline(conversation, tools_of):
        if calls:
            batch = (entry, calls)
        elif not entries.has(entry, "tool_result"):
            if batch is None:
                yield entry, calls, ()
            else:
                intervening.append(entry)
        results.extend(paired)
        if batch is not None and not pending:
            yield *batch, tuple(results)
            yield from ((node, (), ()) for node in intervening)
            batch, results, intervening = None, [], []


def check_tool_results(conversation):
    """A complete history can always be sent with native results."""
    for _ in tool_timeline(conversation):
        pass


class CutShort(Exception):
    """The reply didn't complete: the stream ended without its end, or the
    API said it failed or stopped for a reason other than the output limit.
    Retried like a dropped connection; never taken as the answer, and its
    tool calls never run."""


class InterruptedStream(CutShort):
    """The wire failed after the provider started sending visible output."""


class NoReply(Exception):
    """The model sent nothing for its timeout, by the clock, before its first
    token or between two; a retry may get a reply."""


class UnsupportedModelRequest(Exception):
    """The selected model and API cannot satisfy this request as configured."""


class ModelAuthorizationError(UnsupportedModelRequest):
    """The model request cannot proceed with the selected authorization."""


class UnsupportedExecutionCondition(UnsupportedModelRequest):
    """A model reply carried an execution condition the harness cannot enforce."""


class ModelHTTPError(Exception):
    """An HTTP error returned by a non-SDK model transport."""

    def __init__(self, status_code, *, provider_code=None, provider_message=None,
                 retry_after=None, body=None):
        self.status_code = status_code
        if (provider_code is None or provider_message is None) and body is not None:
            parsed_code, parsed_message = error_body_fields(body)
            if provider_code is None:
                provider_code = parsed_code
            if provider_message is None:
                provider_message = parsed_message
        self.provider_code = provider_code
        self.provider_message = provider_message
        self.retry_after = retry_after
        self.body = body
        parts = [f"HTTP {status_code}"]
        if provider_code:
            parts.append(str(provider_code))
        if provider_message:
            parts.append(str(provider_message))
        super().__init__(" · ".join(parts))


class ModelConnectionError(Exception):
    """A network or transport error reaching a model server."""


class ModelTimeoutError(Exception):
    """A request timeout waiting on a model server."""


class QuotaExhausted(Exception):
    """A secondary model call ended the turn. Its report is already safe."""

    def __init__(self, report):
        self.report = report
        super().__init__(failure_text(report))


class StreamFailure(CutShort):
    """A provider error event that ends the stream."""

    def __init__(self, code, message, *, body=None):
        super().__init__(f"the response failed: {message or 'no reason given'}")
        self.code = code
        self.message = message
        self.body = body


def model_errors():
    """Load the SDK exception classes on model failure, never to reopen a session."""
    from openai import APIError

    return (APIError, ModelHTTPError, ModelConnectionError, ModelTimeoutError,
            CutShort, NoReply, UnsupportedModelRequest)


def error_body(body):
    if isinstance(body, list):
        body = next((item for item in body if isinstance(item, dict)), None)
    if not isinstance(body, dict):
        body = {}
    error = body.get("error")
    return body, error if isinstance(error, dict) else body


def error_body_fields(body):
    """Extract (provider_code, provider_message) from a JSON error body."""
    body, inner = error_body(body)
    error = body.get("error")
    raw_code = inner.get("code")
    status = inner.get("status")
    alternate = (inner.get("rate_limit_reached_type"), inner.get("type"))
    if raw_code is None and (found := next(
        (value for value in alternate if isinstance(value, str) and value), None,
    )):
        code = found
    elif isinstance(status, str) and status and (
        raw_code is None or type(raw_code) is int
    ):
        code = status
    elif isinstance(raw_code, str):
        code = raw_code
    elif type(raw_code) is int:
        code = str(raw_code)
    else:
        code = None
    message = error if isinstance(error, str) else inner.get("message")
    return code, message


def quota_code(error):
    """The provider field that confirms exhausted quota, if supplied."""
    from openai import APIError

    if not isinstance(error, (APIError, ModelHTTPError, StreamFailure)):
        return None
    if isinstance(error, ModelHTTPError) and error.status_code not in (402, 403, 429):
        return None
    outer, inner = error_body(getattr(error, "body", None))
    for code in (getattr(error, "provider_code", None), getattr(error, "code", None),
                 *(row.get(field) for row in (inner, outer)
                   for field in ("code", "rate_limit_reached_type", "type", "status"))):
        if isinstance(code, str) and code in QUOTA_CODES:
            return code
    return None


def is_quota_exhausted(error):
    return quota_code(error) is not None


def _reset_timestamp(value):
    try:
        if type(value) in (int, float) or (isinstance(value, str) and value.isdecimal()):
            date = datetime.fromtimestamp(int(value), tz=timezone.utc)
        elif isinstance(value, str):
            try:
                date = datetime.fromisoformat(value)
            except ValueError:
                date = parsedate_to_datetime(value)
        else:
            return None
        if date.tzinfo is not None:
            return date.isoformat(timespec="seconds")
    except (ValueError, TypeError, OSError, OverflowError):
        pass
    return None


def _reset_seconds(value):
    if type(value) is int and value >= 0:
        return str(value)
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        return value
    return None


def quota_reset_hint(error):
    """A provider-supplied reset timestamp or delay, if present."""
    from openai import APIStatusError

    if not is_quota_exhausted(error):
        return None
    outer, inner = error_body(getattr(error, "body", None))
    for row in (inner, outer):
        for field in ("resets_at", "reset_at"):
            if timestamp := _reset_timestamp(row.get(field)):
                return f"Resets at {timestamp}"
        if (seconds := _reset_seconds(row.get("resets_in_seconds"))) is not None:
            return f"Resets in {seconds} seconds"
    after = (error.response.headers.get("Retry-After") if isinstance(error, APIStatusError)
             else getattr(error, "retry_after", None))
    if (seconds := _reset_seconds(after)) is not None:
        return f"Retry after {seconds} seconds"
    if timestamp := _reset_timestamp(after):
        return f"Retry after {timestamp}"
    return None


def clean_error_text(text):
    """Normalize control characters and whitespace and clip a diagnostic."""
    if not isinstance(text, str):
        return ""
    text = "".join(" " if unicodedata.category(char).startswith("C") else char
                   for char in text)
    text = " ".join(text.split())
    return text if len(text) <= 600 else text[:599].rstrip() + "…"


def request_failure(error, operation, server, *, title=None):
    """The facts a failed model request can tell an app, safe to write to a log."""
    return {"operation": operation, "server": server, "server_title": title or server,
            **request_error_details(error)}


def request_error_details(error):
    """The provider's reported fields and what the harness observed."""
    from openai import APIConnectionError, APIError, APIStatusError, APITimeoutError

    if isinstance(error, InterruptedStream) and isinstance(error.__cause__, model_errors()):
        return request_error_details(error.__cause__)
    report = {}
    code = message = observation = None
    if isinstance(error, (APIStatusError, ModelHTTPError)):
        report["http_status"] = error.status_code
    if isinstance(error, StreamFailure):
        code, message = error.code, error.message
    elif isinstance(error, ModelHTTPError):
        code, message = error.provider_code, error.provider_message
        if (code is None or message is None) and error.body is not None:
            parsed_code, parsed_message = error_body_fields(error.body)
            if code is None:
                code = parsed_code
            if message is None:
                message = parsed_message
    elif isinstance(error, (APITimeoutError, ModelTimeoutError)):
        observation = "ZERO reached its request timeout."
    elif isinstance(error, (APIConnectionError, ModelConnectionError)):
        observation = "Connection error."
    elif isinstance(error, (NoReply, CutShort, UnsupportedModelRequest)):
        observation = str(error)
    elif isinstance(error, APIError):
        # The SDK unwraps `error` in HTTP and stream errors. Only use named
        # fields, never the SDK's exception text or a raw HTTP response.
        body = error.body
        if isinstance(body, (dict, list)):
            code, message = error_body_fields(body)
        elif isinstance(body, str):
            if isinstance(error, APIStatusError):
                # An explicit JSON error string can be used. A raw body cannot.
                try:
                    payload = error.response.json()
                except (ValueError, RecursionError):
                    payload = None
                if isinstance(payload, dict):
                    message = payload.get("error")
            else:
                message = body
    code = quota_code(error) or code
    if type(code) is int:
        code = str(code)
    for field, text in (("provider_code", code), ("provider_message", message),
                        ("observation", observation), ("reset_hint", quota_reset_hint(error))):
        if cleaned := clean_error_text(text):
            report[field] = cleaned
    if not report:
        report["observation"] = "The model request ended with an error."
    return report


def failure_text(report, *, provider_details=True):
    """A short string for callers that read the older text fields."""
    status = report.get("http_status")
    parts = [f"HTTP {status}"] if status is not None else []
    if provider_details:
        parts.extend(report[field] for field in ("provider_code", "provider_message")
                     if field in report)
    if report.get("observation"):
        parts.append(report["observation"])
    if report.get("reset_hint"):
        parts.append(report["reset_hint"])
    return " · ".join(parts) or "The provider reported a stream error."


def request_destination(url):
    """The HTTP destination that can be shown in a generic transport error."""
    if url is None:
        return ""
    try:
        parsed = urlsplit(str(url))
        host = parsed.netloc.rsplit("@", 1)[-1]
        if parsed.scheme in ("http", "https") and parsed.hostname:
            return clean_error_text(urlunsplit((parsed.scheme, host, parsed.path, "", "")))
    except ValueError:
        pass
    return ""


def request_error_text(error, client=None, *, url=None):
    """Use structured diagnostics or the transport type and destination."""
    if isinstance(error, model_errors()):
        return f"{type(error).__name__}: {failure_text(request_error_details(error))}"
    if url is None:
        url = getattr(client, "base_url", None)
    if url is None:
        try:
            url = getattr(getattr(error, "request", None), "url", None)
        except RuntimeError:
            pass
    destination = request_destination(url)
    return f"{type(error).__name__} at {destination}" if destination else type(error).__name__


def text_since(chunks, length, offset):
    """Slice append-only text by character offset, visiting only its tail."""
    left = min(-offset, length) if offset < 0 else length - offset
    if left <= 0:
        return ""
    tail = []
    for chunk in reversed(chunks):
        if left <= len(chunk):
            tail.append(chunk[-left:])
            break
        tail.append(chunk)
        left -= len(chunk)
    return "".join(reversed(tail))


def usage_counts(prompt, cached, completion):
    """A cache hit is a subset of the prompt. Keep independent valid counts."""
    if type(prompt) is not int or not 0 <= prompt < 2**53:
        prompt = None
    if type(cached) is not int or prompt is None or not 0 <= cached <= prompt:
        cached = None
    if type(completion) is not int or not 0 <= completion < 2**53:
        completion = None
    return prompt, cached, completion


class Draft:
    """A reply as its events come in: the text, the reasoning and the tool
    calls so far, then how it ended and its tokens. An API's `fold` fills it
    (model/apis/), in ZERO's words whatever the API's own: `finish_reason`
    is "stop", "tool_calls", "length" (the output limit) or
    "content_filter"."""

    def __init__(self):
        self._content_chunks = []
        self._content_len = 0
        self._content = ""
        self._reasoning_chunks = []
        self._reasoning_len = 0
        self._reasoning = ""
        # A tool call's index → {"id", "name", "arguments"}, the arguments as
        # far as they have come
        self.calls = {}
        # Completed provider-executed hosted outputs: index -> fields dict
        self.hosted_outputs = {}
        # Provider-agnostic continuation items: {kind: {index: fields}}
        self.continuation_items = {}
        # Unrecognized output items: index -> fields dict
        self.unrecognized_outputs = {}
        # Per-call stream scratchpad, local to this draft
        self.stream_state = {}
        self.prefill_progress = False
        self.finish_reason = None
        # Prompt tokens, of those the cache's, and output tokens; None until
        # the API says
        self.tokens = None
        self.reported_cost = None
        # Optional per-modality input token breakdown reported by the provider.
        self.input_tokens_by_modality = None

    def set_usage(self, prompt, cached, completion):
        """An unreported or invalid count cannot establish a zero charge."""
        self.tokens = usage_counts(prompt, cached, completion)

    def add_content(self, text):
        if text:
            self._content_chunks.append(text)
            self._content_len += len(text)
            self._content = None

    @property
    def content_length(self):
        return self._content_len

    def content_since(self, offset):
        return text_since(self._content_chunks, self._content_len, offset)

    @property
    def content(self):
        if self._content is None and self._content_chunks:
            self._content = "".join(self._content_chunks)
        return self._content

    @content.setter
    def content(self, text):
        self._content_chunks = [text] if text else []
        self._content_len = len(text) if text else 0
        self._content = text

    def add_reasoning(self, text):
        if text:
            self._reasoning_chunks.append(text)
            self._reasoning_len += len(text)
            self._reasoning = None

    @property
    def reasoning_length(self):
        return self._reasoning_len

    def reasoning_since(self, offset):
        return text_since(self._reasoning_chunks, self._reasoning_len, offset)

    @property
    def reasoning(self):
        if self._reasoning is None and self._reasoning_chunks:
            self._reasoning = "".join(self._reasoning_chunks)
        return self._reasoning

    @reasoning.setter
    def reasoning(self, text):
        self._reasoning_chunks = [text] if text else []
        self._reasoning_len = len(text) if text else 0
        self._reasoning = text

    def call(self, index):
        """The tool call at `index`, made empty when it is new."""
        return self.calls.setdefault(
            index, {"id": None, "name": "", "arguments": ""}
        )

    def entry(self, *, route=None, keep_continuation=True):
        """The model-independent reply, with private items scoped to a route."""
        return _reply_from_stream(
            self, route=route, keep_continuation=keep_continuation,
        )


_reply_from_stream = None


def read_replies_with(builder):
    """Install the model component's converter from stream data to entries."""
    global _reply_from_stream
    _reply_from_stream = builder


class Reply:
    """A completed reply and its stream measurements."""

    def __init__(self, draft, seconds=0.0, *, route=None, keep_continuation=True):
        self.entry = draft.entry(route=route, keep_continuation=keep_continuation)
        self.content = draft.content or None
        self.reasoning = draft.reasoning or None
        self.tool_calls = tuple(entries.tool_calls(self.entry))
        self.finish_reason = draft.finish_reason
        self.prefill_progress = draft.prefill_progress
        self.seconds = seconds
        self.prompt_tokens, self.cached_tokens, self.completion_tokens = (
            draft.tokens or (None, None, None)
        )
        self.reported_cost = draft.reported_cost
        self.input_tokens_by_modality = (
            dict(draft.input_tokens_by_modality)
            if draft.input_tokens_by_modality else None
        )


def complete(api, client, model, conversation, *, silence, check=None,
             on_delta=None, route=None, keep_continuation=True,
             tool_choice=None, **request):
    """One streamed model call: its Reply.

    `api`: the API the server speaks (model/apis/), which opens the stream on
    `client` from the entries and the request's standard fields (`tools`,
    `tool_choice`, `effort`, `json_schema`, `json_mode`, `temperature`,
    `max_output_tokens`) and folds each event into the draft. `silence`:
    seconds the model may send nothing, before its first token and between
    two; past that, NoReply. The SDK's own timeout counts per read, so a
    server that sends a keep-alive now and then never trips it; this clock
    counts only events that carry something, or a server's progress through
    the prompt (the API's `alive`). `check()`: called every 0.1 s, a
    stop's way in (core/control.py); what it raises ends the call at once, the
    stream closed and anything after dropped. `on_delta(draft)`: after each
    event that carried something. Raises CutShort for a reply that didn't
    complete, and the API's errors as they come (model_errors()).
    """
    check_tool_results(conversation)
    prepared_body = request.get("prepared_body")
    prepared = prepared_body or {}
    namespace = request.get("tool_namespace")
    tools = prepared.get("tools") if prepared_body is not None else request.get("tools")
    effective_tool_choice = prepared.get("tool_choice") if prepared_body is not None else tool_choice
    events = queue.Queue(maxsize=STREAM_QUEUE_MAX)
    streams = []
    stream_lock = threading.Lock()
    closed = threading.Event()

    def put(item):
        while not closed.is_set():
            try:
                events.put(item, timeout=0.1)
            except queue.Full:
                continue
            return not closed.is_set()
        return False

    def close_stream(stream):
        try:
            stream.close()
        except Exception:
            pass

    def read():
        try:
            if route is not None:
                request["route"] = route
            if tool_choice is not None:
                request["tool_choice"] = tool_choice
            stream = api.open_stream(client, model, conversation, **request)
            # The caller closes a registered stream. A late open closes here.
            with stream_lock:
                cancelled = closed.is_set()
                if not cancelled:
                    streams.append(stream)
            if cancelled:
                close_stream(stream)
                return
            for event in stream:
                if not put(("event", event)):
                    return
            put(("end", None))
        except BaseException as error:
            put(("error", error))

    threading.Thread(target=read, daemon=True, name="model-stream").start()
    draft = Draft()
    draft.stream_state["tool_namespace"] = namespace
    draft.stream_state["keep_encrypted_reasoning"] = bool(namespace) and (
        request.get("encrypted_reasoning") or "reasoning.encrypted_content" in prepared.get("include", ())
    )
    started = heard = time.monotonic()
    try:
        while True:
            if check is not None:
                check()
            left = heard + silence - time.monotonic()
            if left <= 0:
                if heard == started:
                    raise NoReply(f"no reply from the model in {silence:g} s")
                raise NoReply(f"the model went silent for {silence:g} s")
            try:
                kind, item = events.get(timeout=min(0.1, left))
            except queue.Empty:
                continue
            if kind == "error":
                from openai import APIConnectionError
                if isinstance(item, APIConnectionError) and isinstance(
                    item.__cause__, UnsupportedModelRequest,
                ):
                    raise item.__cause__ from None
                if isinstance(item, (httpx2.TransportError, ConnectionResetError)):
                    raise ModelConnectionError("The connection closed during the request.") from item
                raise item
            if kind == "end":
                break
            if api.fold(draft, item):
                heard = time.monotonic()
                if on_delta is not None:
                    on_delta(draft)
            elif getattr(api, "alive", None) and api.alive(item):
                # The server is reading the prompt: alive, nothing to show
                draft.prefill_progress = True
                heard = time.monotonic()
        if draft.finish_reason is None:
            raise CutShort("the stream ended before the reply did")
    except model_errors() as error:
        # Once output or a provider action has arrived, replay on any
        # route could repeat work. Preserve the provider's quota disposition.
        if not is_quota_exhausted(error) and (
            draft.content_length or draft.reasoning_length or draft.calls or draft.hosted_outputs
            or draft.unrecognized_outputs or draft.continuation_items
        ):
            detail = str(error) if isinstance(error, (CutShort, NoReply)) else (
                "The reply was interrupted after output began."
            )
            raise InterruptedStream(detail) from error
        raise
    finally:
        with stream_lock:
            closed.set()
        for stream in streams:
            close_stream(stream)
    try:
        reply = Reply(draft, time.monotonic() - started, route=route,
                      keep_continuation=keep_continuation)
        entries.ensure_executable(
            reply.entry, tool_namespace=namespace,
            allow_tool_calls=namespace is None or (bool(tools) and effective_tool_choice != "none"),
        )
    except entries.UnsupportedCondition as error:
        raise UnsupportedExecutionCondition(str(error)) from error
    except entries.EntryError as error:
        raise CutShort(str(error)) from error
    return reply
