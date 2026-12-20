"""Validate a complete JSON document. This module is also used by standalone stdio clients."""

from functools import lru_cache
import json
import math
import re


def kind_of(schema):
    """An argument's JSON type as the expected call names it: "any" for a
    schema that names none (a found tool's union, say)."""
    kind = schema.get("type") if isinstance(schema, dict) else None
    if isinstance(kind, list):
        return " or ".join(str(k) for k in kind)
    return kind or "any"


@lru_cache(maxsize=128)
def _validator(encoded, builtin):
    """Compile the complete root schema. References resolve only within it."""
    from jsonschema import Draft202012Validator, validators
    from referencing import Registry

    schema = json.loads(encoded)
    validator = Draft202012Validator
    validator.check_schema(schema)
    if builtin:
        # Python tools receive integers as ints, including when a float
        # would denote a mathematically integral JSON number.
        types = validator.TYPE_CHECKER.redefine("integer", lambda _, v: type(v) is int)
        validator = validators.extend(validator, type_checker=types)
    return validator(schema, registry=Registry())


def _finite(value):
    if isinstance(value, dict):
        return all(map(_finite, value.values()))
    if isinstance(value, list):
        return all(map(_finite, value))
    return not isinstance(value, float) or math.isfinite(value)


INVALID_ARGUMENT_SCHEMA = "invalid argument schema"


def schema_problem(value, schema, path, *, builtin=False):
    """Validate a complete JSON value with the same rules before and after discovery."""
    from jsonschema.exceptions import SchemaError
    from referencing.exceptions import Unresolvable

    try:
        if not _finite(value):
            return f"{path} must be finite"
        validator = _validator(json.dumps(schema, allow_nan=False), builtin)
        error = next(validator.iter_errors(value), None)
    except (SchemaError, Unresolvable, RecursionError, ValueError, TypeError, re.error):
        return INVALID_ARGUMENT_SCHEMA
    if error is None:
        return None
    for part in error.absolute_path:
        path += f"[{part}]" if isinstance(part, int) else f".{part}"
    if error.validator == "type":
        return f"{path} must be {kind_of(error.schema)}"
    if error.validator == "enum":
        return f"{path} must be one of {', '.join(map(str, error.validator_value))}"
    if error.validator in ("anyOf", "oneOf"):
        return f"{path} does not match the declared alternatives"
    return f"{path}: {error.message}"


def arguments_problem(name, args, params, extra, *, builtin=False):
    """Check the root object, including constraints on unlisted properties."""
    if not isinstance(args, dict):
        return f"bad call to {name}: the arguments must be a JSON object"
    if not extra and "additionalProperties" not in params:
        params = {**params, "additionalProperties": False}
    issue = schema_problem(args, params, "arguments", builtin=builtin)
    if issue is None:
        return None
    if issue == INVALID_ARGUMENT_SCHEMA:
        return f"bad call to {name}: {issue}"
    properties = params.get("properties") or {}
    required = params.get("required") or ()
    missing = [key for key in required if key not in args]
    unknown = [] if extra or params.get("patternProperties") else [
        key for key in args if key not in properties]
    if not missing and not unknown:
        return f"bad call to {name}: {issue}."
    expected = json.dumps({
        p: (f"<{kind_of(s)}>" if p in required
            else f"<{kind_of(s)}, optional>")
        for p, s in properties.items()
    })
    return (f"bad call to {name}: missing arguments {missing}, "
            f"unknown arguments {unknown}. Expected: {expected}")
