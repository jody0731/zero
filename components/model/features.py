"""Resolve the selected route's effort and optional request features.

User declarations and exact model-directory metadata are passive. An
explicit `model features` command can measure a route with bounded calls.
Measurements belong to the route and record each literal tested, with
and without tools recorded separately.
"""

import json
import re
import time
from collections import Counter
from pathlib import Path
from threading import RLock

import paths
from core import entries
from components.model import MODALITIES
from components.model.directory import SUBSCRIPTION_EFFORT_ALIASES
from components.model.limits import token_count
from components.model.prompts import PROMPTS
from core.llm import (
    UnsupportedExecutionCondition, UnsupportedModelRequest, complete, request_error_text,
)
from settings import is_effort, stamp

# Each feature: what it is, in words, as the screens say it
FEATURES = {
    "strict_json": "strict JSON",
    "json_mode": "JSON mode",
    "prefill_progress": "prompt progress",
}
# Output tokens a test may take: enough for a thinking model's short thought
OUTPUT_TOKENS = 1024
# A sum a model thinks about when it thinks at all
SUM = PROMPTS.text("arithmetic")
# A greeting the schema below never fits unless the server holds the reply
# to it
GREETING = PROMPTS.text("greeting")
COLOURS = ("red", "green", "blue")
SCHEMA = {
    "name": "colour",
    "schema": {
        "type": "object",
        "properties": {"colour": {"type": "string", "enum": list(COLOURS)}},
        "required": ["colour"],
        "additionalProperties": False,
    },
}
# JSON mode's request names JSON, as some servers require
JSON_PROMPT = PROMPTS.text("json_mode")


class FeatureError(Exception):
    """The probe did not produce usable evidence."""


def is_selection(value):
    return is_effort(value) and value != "model_default"


def effort_choices(server, connection):
    # A model-specific override is more precise than a generic server default.
    if not server.has_effort_override and (levels := server.reported_efforts(connection)) is not None:
        return levels, "server"
    levels = server.reasoning_efforts
    return levels, "catalog" if levels is not None else "unknown"


def effort_capability(model, server, *, tools=False, connection=...):
    """Ordered route choices and evidence for the requested tool context."""
    if connection is ...:
        connection = server.connection_key()
    levels, source = effort_choices(server, connection)
    exhaustive = levels is not None
    route = server.feature_route(connection)
    measured = record(model, server.api, route=route) if route is not None else None
    measured = measured or {}
    evidence = measured.get("tool_efforts" if tools else "efforts", {})
    values = [value for value in levels or () if evidence.get(value) is not False]
    if not exhaustive:
        values.extend(value for value, accepted in evidence.items()
                      if accepted is True and not (value == "off" and server.thinking_toggle))
        if evidence:
            source = "probe"
    if server.uses_oauth:
        values = [value for value in values if value not in SUBSCRIPTION_EFFORT_ALIASES]
    toggle = server.thinking_toggle and evidence.get("off") is not False
    allowed = server.tool_efforts if tools else None
    if allowed is not None:
        values = [value for value in values if value in allowed]
        toggle = toggle and "off" in allowed
        if not exhaustive:
            exhaustive = all(
                value in values or evidence.get(value) is False
                or value == "default" or (value == "off" and server.thinking_toggle)
                for value in allowed
            )
            if exhaustive and source == "unknown":
                source = "catalog"
    status = "verified_values" if values else "verified_none" if exhaustive else "unknown"
    return {
        "status": status, "values": values, "thinking_toggle": toggle,
        "tools": tools, "source": source, "exhaustive": exhaustive,
        "evidence": evidence, "default_supported": allowed is None or "default" in allowed,
    }


def effort_support(model, server, effort, *, tools=False, connection=...):
    """True, False, or unknown for one literal (including the off switch)."""
    effort = effort or "default"
    if tools and server.tool_efforts is not None and effort not in server.tool_efforts:
        return False
    if effort == "default":
        return True
    if server.uses_oauth and effort in SUBSCRIPTION_EFFORT_ALIASES:
        return False
    capability = effort_capability(model, server, tools=tools, connection=connection)
    if effort in capability["values"] or (effort == "off" and capability["thinking_toggle"]):
        return True
    if capability["exhaustive"] or capability["evidence"].get(effort) is False:
        return False
    return None


def request_effort(model, server, effort, *, tools=False, connection=...):
    """Return the selected native literal or omitted effort."""
    choice = effort or "default"
    if effort_support(model, server, choice, tools=tools, connection=connection) is False:
        if tools and (problem := tool_error(model, server)):
            raise UnsupportedModelRequest(problem)
        capability = effort_capability(model, server, tools=tools, connection=connection)
        choices = ["Default"] if capability["default_supported"] else []
        if capability["thinking_toggle"]:
            choices.append("off")
        choices.extend(value for value in capability["values"] if value not in choices)
        raise UnsupportedModelRequest(
            f"{model} cannot use thinking effort {choice} with {server.api.TITLE}"
            f"{' and ZERO’s tools' if tools else ''}. Choose {', '.join(choices)}."
        )
    if choice != "default":
        return choice
    if server.ungoverned_effort and effort_support(
        model, server, server.ungoverned_effort, tools=tools, connection=connection,
    ) is True:
        return server.ungoverned_effort
    return None


def quiet_effort(model, server, *, connection=...):
    """Lowest declared or measured effort for a short tool-free call."""
    capability = effort_capability(model, server, connection=connection)
    if capability["thinking_toggle"]:
        return "off"
    return next((value for value in ("none", "minimal", "low")
                 if value in capability["values"]), None)


def tool_error(model, server):
    """Why a normal turn cannot use this route, even with model-default effort."""
    if server.tool_efforts == []:
        return (f"{model} cannot use ZERO’s tools with {server.api.TITLE}. "
                "Choose a different model or API.")
    return None


def prefill_progress_sent(model, api, *, route=None):
    """Whether to ask for prompt progress: only of a model measured to
    honour it."""
    return honoured(model, api, "prefill_progress",
                    route=route) is True


def json_request(model, api, schema, *, unmeasured=True, route=None):
    """How to ask the model for JSON fitting `schema` ({"name", "schema"}):
    strict JSON unless measured not honoured, else JSON mode unless that
    isn't either, else nothing (the prompt asks for JSON itself).
    With unmeasured=False only measured support enables a native format."""
    strict = honoured(model, api, "strict_json", route=route)
    if strict is True or (strict is None and unmeasured):
        return {"json_schema": schema}
    mode = honoured(model, api, "json_mode", route=route)
    if mode is True or (mode is None and unmeasured):
        return {"json_mode": True}
    return {}


# The file, read again whenever it changes
CACHE = {}
_records_lock = RLock()
_measuring = Counter()
RECENT_ROUTES = 8
# This derived cache is disposable. An observation belongs to one revision
# of a credentialled route and expires independently of unrelated successes.
FILE_FORMAT = 5
EVIDENCE_SECONDS = 24 * 60 * 60
EFFORT_FIELDS = ("efforts", "tool_efforts")


def features_file():
    """What each model was measured to honour of its API's features: ZERO's
    own record, not the user's to edit. Named from the home alone: finding
    the socket's folder can fail, and has nothing to do with it."""
    return paths.home() / "state" / "model_features.json"


def invalidate_cache():
    with _records_lock:
        CACHE.pop(Path(features_file()), None)


def records():
    """Feature records by model, with one row per API and route."""
    path = Path(features_file())
    with _records_lock:
        revision = stamp(path)
        if revision is None:
            return {}
        cached = CACHE.get(path)
        if cached is not None and cached[0] == revision:
            return cached[1]
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        models = {}
        if data.get(paths.FILE_FORMAT_KEY) == FILE_FORMAT and isinstance(data.get("models"), dict):
            for model, rows in data["models"].items():
                if isinstance(rows, list):
                    models[model] = [row for row in rows if readable(row)]
        if stamp(path) == revision:
            CACHE[path] = (revision, models)
        return models


def readable(row):
    """Retain only the current schema. An unreadable record triggers fresh discovery."""
    if (not isinstance(row, dict) or not isinstance(row.get("api"), str)
            or not isinstance(row.get("features"), dict)
            or (row.get("route") is not None and not isinstance(row["route"], str))
            or not isinstance(row.get("expires", {}), dict)):
        return False
    for field in ("features", "input", *EFFORT_FIELDS):
        values = row.get(field, {})
        if not isinstance(values, dict) or not all(isinstance(v, bool) for v in values.values()):
            return False
    limits = row.get("limits", {})
    if not isinstance(limits, dict) or not all(token_count(v) for v in limits.values()):
        return False
    generations = row.get("effort_revocations", {})
    return isinstance(generations, dict) and all(
        isinstance(values, dict) and all(type(n) is int and n > 0 for n in values.values())
        for values in generations.values()
    )


def is_named_effort(effort):
    return is_effort(effort) and effort not in ("default", "model_default")


def record(model, api, *, route=None):
    """Return unexpired observations, keeping the counters fencing concurrent probes."""
    for row in records().get(model, ()):
        if row["api"] != api.NAME or row.get("route") != route:
            continue
        current = dict(row)
        now = time.time()
        expires = current.pop("expires", {})
        for field in ("features", "limits", "input", *EFFORT_FIELDS):
            if field in current:
                current[field] = {
                    key: value for key, value in current[field].items()
                    if type(end := expires.get(field + ":" + key)) in (float, int)
                    and now < end <= now + EVIDENCE_SECONDS
                }
        return current


def honoured(model, api, feature, *, route=None):
    """True or False as measured; None for a model never measured on its
    API, or no feature. A feature the API doesn't have is never honoured."""
    if feature is None:
        return None
    if feature not in api.FEATURES:
        return False
    found = record(model, api, route=route)
    if found is None:
        return None
    return found["features"].get(feature)


def json_object(text):
    try:
        data = json.loads(text or "")
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


PROBE_TOOL = {
    "type": "function",
    "function": {
        "name": "read_probe",
        "description": PROMPTS.text("probe_tool"),
        "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
    },
}


def _rejected_effort(error):
    """Only a rejection that identifies the effort field counts as evidence."""
    if getattr(error, "status_code", None) not in (400, 422):
        return False
    body = getattr(error, "body", None)
    if isinstance(body, list):
        body = next((item for item in body if isinstance(item, dict)), {})
    body = body if isinstance(body, dict) else {}
    fields = body.get("error")
    fields = fields if isinstance(fields, dict) else body
    code = str(fields.get("code") or getattr(error, "provider_code", "")).lower()
    if any(word in code for word in ("auth", "quota", "billing", "rate_limit")):
        return False
    param = str(fields.get("param") or getattr(error, "param", "")).lower()
    message = str(fields.get("message") or getattr(error, "provider_message", None)
                  or error).lower()
    names = ("reasoning_effort", "reasoning.effort", "thinking_level", "thinking level",
             "reasoning effort", "enable_thinking", "thinking.type")
    return any(name in param or name in message for name in names) and any(
        word in message for word in (
            "unsupported", "not supported", "does not support", "not allowed",
            "invalid", "must be", "allowed values", "supported values",
        )
    )


def rejection(error, effort, field, modalities):
    """A definite, request-specific limit or unsupported feature, without saving error prose."""
    if getattr(error, "status_code", None) not in (400, 413, 422):
        return {}
    body = getattr(error, "body", None)
    if isinstance(body, list):
        body = next((item for item in body if isinstance(item, dict)), None)
    if not isinstance(body, dict):
        body = {}
    data = body["error"] if isinstance(body.get("error"), dict) else body
    code = str(data.get("code") or getattr(error, "provider_code", "")).lower()
    message = str(data.get("message") or getattr(error, "provider_message", "")).lower()
    if any(word in code for word in ("auth", "quota", "billing", "rate_limit")):
        return {}
    if code in ("context_length_exceeded", "context_window_exceeded", "input_too_long") or (
        "maximum context length" in message or "input token limit" in message
    ):
        limits = {}
        for key in ("max_input_tokens", "context_window", "max_context_window", "max_context_length"):
            if value := token_count(data.get(key)):
                limits["max_input_tokens" if key == "max_input_tokens" else "context_window"] = value
        for key, pattern in (
            ("context_window", r"(?:maximum context length|context window(?: size)?)"),
            ("max_input_tokens", r"(?:input token limit|(?:maximum|max) input tokens?)"),
        ):
            match = re.search(pattern + r"(?: is| of|:| =)?\s+([0-9][0-9,]{0,20})\b", message)
            if match and (value := token_count(int(match[1].replace(",", "")))):
                limits.setdefault(key, value)
        return {"limits": limits} if limits else {}
    if is_named_effort(effort) and _rejected_effort(error):
        return {field: {effort: False}}
    if modalities and any(term in message for term in (
        "unsupported", "not supported", "does not support", "not accept", "text only",
    )):
        refused = {}
        for kind in modalities:
            if re.search(r"\b" + kind + r"(?:s| input| data)?\b", message.replace("_", " ")) and (
                "model" in message or "modality" in message or "input" in message
            ) and not any(word in message for word in ("format", "size", "resolution", "codec", "mime")):
                refused[kind] = False
        if refused:
            return {"input": refused}
    return {}


def observe(model, api, route, effort, tools, prepared, error=None):
    """Only learn facts exercised by the actual request. A dropped wire proves nothing."""
    if not route:
        return
    field = "tool_efforts" if tools else "efforts"
    modalities = {decision.modality for decision in prepared.plan.decisions.values()
                  if decision.outcome == "native" and decision.modality in MODALITIES} if prepared else set()
    if error is not None:
        facts = rejection(error, effort, field, modalities)
    else:
        facts = {}
        if is_named_effort(effort):
            facts[field] = {effort: True}
        if modalities:
            facts["input"] = {kind: True for kind in modalities}
    if not facts:
        return
    current = record(model, api, route=route) or {}
    if all(current.get(group, {}).get(key) == value for group, changes in facts.items()
           for key, value in changes.items()):
        return
    try:
        save_record(model, {"api": api.NAME, "route": route, **facts})
    except OSError:
        # A read-only cache cannot invalidate a provider reply.
        pass


def measure(model, api, client, server_model, timeout, *, server=None,
            tools=False, effort=None, connection=...):
    """Measure one requested or declared literal and tool-free request features."""
    if server is not None:
        if connection is ...:
            connection = server.connection_key(client)
        route = server.feature_route(connection)
        if route is None:
            raise FeatureError(f"Couldn't identify the connection for {model}.")

    else:
        route = None
    identity = (features_file(), model, api.NAME, route)
    with _records_lock:
        _measuring[identity] += 1
    try:
        return _measure(model, api, client, server_model, timeout, server, tools, effort, connection, route)
    finally:
        with _records_lock:
            _measuring[identity] -= 1
            if not _measuring[identity]:
                del _measuring[identity]


def _measure(model, api, client, server_model, timeout, server, tools, effort, connection, route):
    def ask(text, *, system=None, **standard):
        conversation = (entries.root("text", "user", text=text),)
        if system:
            conversation = (entries.root("system_prompt", "system", text=system),
                            *conversation)
        try:
            return complete(api, client, server_model, conversation, silence=timeout,
                            max_output_tokens=OUTPUT_TOKENS, **standard)
        except UnsupportedExecutionCondition:
            sub_effort = standard.get("effort")
            if server is not None and is_named_effort(sub_effort):
                invalidate_effort(model, api, route, sub_effort, tools=bool(standard.get("tools")))
            raise

    found = {}
    efforts = {}
    effort_probe = None

    def probe_failure(error):
        return FeatureError(f"couldn't measure {model}: {request_error_text(error, client)}")

    def record_effort_rejection(value, *, with_tools):
        field = "tool_efforts" if with_tools else "efforts"
        # Save the rejection while it is current, even if a later probe fails.
        save_record(model, {"api": api.NAME, "route": route, field: {value: False}})

    def test(feature, run):
        if feature not in api.FEATURES:
            found[feature] = False
            return
        try:
            found[feature] = run()
        except Exception as error:
            if _rejected_effort(error) or getattr(error, "status_code", None) not in (400, 422):
                raise probe_failure(error) from None
            found[feature] = False

    if server is not None:
        capability = effort_capability(model, server, tools=tools, connection=connection)
        if effort is None:
            effort = next(iter(capability["values"]), None)
            if effort is None and capability["thinking_toggle"]:
                effort = "off"
        if server.uses_oauth and effort in SUBSCRIPTION_EFFORT_ALIASES:
            raise FeatureError(f"{effort} is a Codex setting. Choose a native Responses effort.")
        explicit = is_named_effort(effort)
        if explicit or tools:
            levels, _ = effort_choices(server, connection)
            if explicit and server.thinking_toggle and levels == [] and effort != "off":
                raise FeatureError(f"{model} only exposes a thinking switch on this API.")
            options = api.request_options(server)
            if tools:
                options["tools"] = [PROBE_TOOL]
                options["tool_choice"] = "none"
            if explicit:
                field = "tool_efforts" if tools else "efforts"
                path = Path(features_file())
                with paths.changing(path):
                    current = record(model, api, route=route) or {}
                    effort_probe = (field, effort, effort_generation(current, field, effort))
            try:
                ask(SUM, effort=effort, **options)
            except Exception as error:
                if not explicit or not _rejected_effort(error):
                    raise probe_failure(error) from None
                record_effort_rejection(effort, with_tools=tools)
            else:
                if explicit:
                    efforts[effort] = True
    quiet = api.request_options(server, zero_temperature=True)
    if server is not None:
        smallest = quiet_effort(model, server, connection=connection)
        if smallest is not None:
            quiet["effort"] = smallest

    def ask_json(text, **fields):
        try:
            return ask(text, **fields, **quiet)
        except Exception as error:
            if not is_named_effort(quiet.get("effort")) or not _rejected_effort(error):
                raise
            record_effort_rejection(quiet.pop("effort"), with_tools=False)
        return ask(text, **fields, **quiet)

    def fits():
        data = json_object(ask_json(GREETING, json_schema=SCHEMA).content)
        return data is not None and set(data) == {"colour"} and data["colour"] in COLOURS

    test("strict_json", fits)
    test("json_mode", lambda: json_object(
        ask_json(f"{GREETING} {JSON_PROMPT}", system=JSON_PROMPT, json_mode=True).content
    ) is not None)
    test("prefill_progress", lambda: ask(GREETING, prefill_progress=True).prefill_progress)
    row = {
        "api": api.NAME,
        "measured_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "features": found,
    }
    if server is not None:
        row["route"] = route
        row["tool_efforts" if tools else "efforts"] = efforts
    return save_record(model, row, effort_probe=effort_probe)


def write_records(path, models):
    data = {paths.FILE_FORMAT_KEY: FILE_FORMAT, "models": models}
    paths.write_whole(path, json.dumps(data, indent=1, sort_keys=True) + "\n")


def invalidate_effort(model, api, route, effort, *, tools):
    """Forget a certification contradicted by a reply we could not accept."""
    field = "tool_efforts" if tools else "efforts"

    def invalidate(previous):
        evidence = previous.get(field, {})
        row = {
            **previous,
            field: {choice: accepted for choice, accepted in evidence.items()
                    if choice != effort or accepted is False},
        }
        advance_effort_revocation(row, field, effort)
        return row

    change_record(model, api.NAME, route, invalidate)


def effort_generation(row, field, effort):
    return row.get("effort_revocations", {}).get(field, {}).get(effort, 0)


def advance_effort_revocation(row, field, effort):
    revocations = row.get("effort_revocations", {})
    row["effort_revocations"] = {
        **revocations,
        field: {**revocations.get(field, {}), effort: effort_generation(row, field, effort) + 1},
    }


def save_record(model, row, *, effort_probe=None):
    """Merge certifications for this route and write the file whole."""

    def merge(previous):
        merged = {**previous, **row}
        expires = dict(previous.get("expires", {}))
        merged["expires"] = expires
        end = time.time() + EVIDENCE_SECONDS
        for field in ("input", "limits", "features"):
            if field not in row:
                continue
            merged[field] = {**previous.get(field, {}), **row[field]}
            for key in row[field]:
                expires[field + ":" + key] = end
        for field in EFFORT_FIELDS:
            if field not in row:
                continue
            evidence = previous.get(field, {}).copy()
            for effort, accepted in row[field].items():
                generation = effort_generation(previous, field, effort)
                if (effort_probe is not None and effort_probe[:2] == (field, effort)
                        and effort_probe[2] != generation):
                    continue
                evidence[effort] = accepted
                expires[field + ":" + effort] = end
                if accepted is False:
                    advance_effort_revocation(merged, field, effort)
            merged[field] = evidence
        return merged

    return change_record(model, row["api"], row.get("route"), merge)


def change_record(model, api, route, change):
    """Apply a record change to the latest file, under the same write lock."""
    path = Path(features_file())
    with paths.changing(path), _records_lock:
        CACHE.pop(path, None)
        kept = records()
        rows = list(kept.get(model, ()))
        for index, previous in enumerate(rows):
            if (previous["api"], previous.get("route")) == (api, route):
                row = change(previous)
                rows.pop(index)
                break
        else:
            row = change({"api": api, "route": route, "features": {}})
        rows.append(row)
        now = time.time()
        current = {}
        for name, history in {**kept, model: rows}.items():
            # A delayed effort success must still see any intervening revocation.
            live = [
                item for index, item in enumerate(history)
                if item is row or (path, name, item["api"], item.get("route")) in _measuring
                or (index >= len(history) - RECENT_ROUTES
                    and any(type(end) in (int, float) and now < end <= now + EVIDENCE_SECONDS
                            for end in item.get("expires", {}).values()))
            ]
            if live:
                current[name] = live
        write_records(path, current)
        CACHE.pop(path, None)
    return row
