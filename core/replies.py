"""A per-turn JSON answer contract, including after log recovery."""

import json

from core import entries, json_schema


def validate_schema(schema):
    """Check the contract before creating an agent or starting a turn."""
    if not isinstance(schema, dict):
        raise ValueError("reply_schema must be a JSON Schema object.")
    if json_schema.schema_problem(None, schema, "reply") == json_schema.INVALID_ARGUMENT_SCHEMA:
        raise ValueError("Invalid reply_schema.")


def unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Duplicate field")
    return obj


def parse(answer, schema):
    """Return data and a diagnostic separately since null is valid JSON."""
    try:
        data = json.loads(answer, object_pairs_hook=unique_object)
        describe(data).encode()
    except (ValueError, RecursionError, TypeError):
        return None, "Expected one JSON value with unique object keys."
    problem = json_schema.schema_problem(data, schema, "reply")
    return (None, problem) if problem else (data, None)


def schema_of(pending):
    return entries.thaw(pending[0].entry.get("reply_schema")) if pending else None


def describe(schema):
    return json.dumps(schema, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
