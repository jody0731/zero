"""Bounded reads over a session's cached deferred tool definitions."""

import json
import re
from dataclasses import dataclass
from re import _constants as regex_ops, _parser as regex_parser
from threading import Lock
from typing import NamedTuple


INLINE_SCHEMAS = 5
GREP_PATTERN_CHARS = 256
GREP_DESCRIPTION_CHARS = 400
GREP_DEFAULT_LIMIT = 20
GREP_MAX_LIMIT = 50
GREP_FIELD_WORK_LIMIT = 2_000_000
GREP_WORK_LIMIT = 50_000_000
GREP_MAX_FIXED_STEPS = 1024
REPEATS = {regex_ops.MAX_REPEAT, regex_ops.MIN_REPEAT, regex_ops.POSSESSIVE_REPEAT}
REGEX_ATOMS = {regex_ops.LITERAL, regex_ops.NOT_LITERAL, regex_ops.ANY, regex_ops.IN, regex_ops.CATEGORY, regex_ops.AT}


class DiscoveryError(ValueError):
    """Why a read of deferred tool definitions did not finish."""


class ToolRow(NamedTuple):
    name: str
    source: str
    name_at_source: str
    description: str
    argument_names: str
    arguments_json: str


@dataclass
class Snapshot:
    entries: tuple[tuple[str, dict], ...]
    rows: tuple[ToolRow, ...]


_snapshot_lock = Lock()
_snapshot = None


def tool_source(name, entry):
    metadata = entry["metadata"].get("found_tools") or {}
    return metadata.get("source") or "found at run time", metadata.get("name_at_source") or name


def tool_row(name, entry):
    source, name_at_source = tool_source(name, entry)
    function = entry["schema"]["function"]
    parameters = function["parameters"]
    return ToolRow(name, source, name_at_source, function["description"],
                   ", ".join(parameters.get("properties") or {}),
                   json.dumps(parameters, ensure_ascii=False))


def _snapshot_for(found):
    """Get or replace the catalog under the snapshot lock."""
    global _snapshot
    catalog = tuple(found)
    previous = _snapshot
    if previous is not None and len(previous.entries) == len(catalog) and all(
        name == old_name and entry is old_entry
        for (name, entry), (old_name, old_entry) in zip(catalog, previous.entries)
    ):
        return previous
    replacement = Snapshot(catalog, tuple(tool_row(name, entry) for name, entry in catalog))
    _snapshot = replacement
    return replacement


def snapshot_rows(found):
    with _snapshot_lock:
        return _snapshot_for(found).rows


def compact_json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def regex_work(parsed, repeated=False, has_tail=False):
    """Bound repeat choices, alternative paths and fixed work along a path."""
    variable, paths, steps = 0, 1, 1
    items = list(parsed)
    for index, (op, argument) in enumerate(items):
        tail = has_tail or index < len(items) - 1
        if op in REPEATS:
            if repeated:
                raise DiscoveryError("Regex has a nested or ambiguous repetition.")
            lower, upper, body = argument
            if lower > GREP_PATTERN_CHARS:
                raise DiscoveryError("Regex exceeded the search work limit. Use a more specific pattern.")
            _, _, body_steps = regex_work(body, repeated=True, has_tail=tail)
            # A trailing repeat with nothing after it cannot trigger quadratic backtracking.
            if tail and lower != upper:
                variable += 1
            steps += max(1, lower) * body_steps
            if steps > GREP_MAX_FIXED_STEPS:
                raise DiscoveryError("Regex exceeded the search work limit. Use a more specific pattern.")
        elif op is regex_ops.SUBPATTERN:
            child_variable, child_paths, child_steps = regex_work(argument[-1], repeated, has_tail=tail)
            variable += child_variable
            paths *= child_paths
            steps += child_steps
        elif op is regex_ops.BRANCH:
            if repeated:
                raise DiscoveryError("Regex has a nested or ambiguous repetition.")
            branches = [regex_work(branch, has_tail=tail) for branch in argument[1]]
            variable += max(count for count, _, _ in branches)
            paths *= sum(count for _, count, _ in branches)
            steps += max(count for _, _, count in branches)
        elif op not in REGEX_ATOMS:
            raise DiscoveryError("Regex uses an unsupported assertion or backreference.")
        else:
            steps += 1
    return variable, paths, steps


def literal_runs(parsed):
    """Extract the leading literal prefix and required literal substrings (len >= 2)."""
    leading, required, current = [], [], []
    at_start = True

    def flush():
        if len(current) >= 2:
            required.append("".join(current))
        current.clear()

    def walk(nodes):
        nonlocal at_start
        for op, argument in nodes:
            if op is regex_ops.LITERAL:
                char = chr(argument)
                if at_start:
                    leading.append(char)
                current.append(char)
            elif op is regex_ops.SUBPATTERN:
                walk(argument[-1])
            else:
                at_start = False
                flush()

    walk(parsed)
    flush()
    return "".join(leading), tuple(dict.fromkeys(required))


def compile_safe_regex(pattern):
    if not isinstance(pattern, str) or not pattern:
        raise DiscoveryError("pattern must be a non-empty string.")
    if len(pattern) > GREP_PATTERN_CHARS:
        raise DiscoveryError(f"Regex exceeds {GREP_PATTERN_CHARS} characters.")
    try:
        parsed = regex_parser.parse(pattern, re.IGNORECASE)
        repeats, paths, steps = regex_work(parsed)
        if repeats > 2 or paths > 16:
            raise DiscoveryError("Regex has too many variable repetitions or alternatives.")
        regex = re.compile(pattern, re.IGNORECASE)
    except (re.error, OverflowError, RecursionError) as error:
        raise DiscoveryError(f"Invalid regex: {error}") from None
    minimum_width, _ = parsed.getwidth()
    prefix, required = literal_runs(parsed)
    literals = tuple(re.compile(re.escape(run), re.IGNORECASE) for run in required)
    prefix_search = re.compile(f"(?={re.escape(prefix)})", re.IGNORECASE) if prefix else None

    def search_work(value):
        width = len(value) + 1
        if any(not literal.search(value) for literal in literals):
            return width, False
        starts = max(0, width - minimum_width)
        if prefix_search is not None and starts:
            starts = sum(1 for _ in prefix_search.finditer(value, 0, starts - 1 + len(prefix)))
        work = width * min(width, steps) + starts * paths * (width ** repeats)
        return work, True

    return regex, search_work


def search(found, pattern, limit):
    if type(limit) is not int or not 1 <= limit <= GREP_MAX_LIMIT:
        raise DiscoveryError(f"limit must be a whole number from 1 to {GREP_MAX_LIMIT}.")
    regex, search_work = compile_safe_regex(pattern)
    work_left = GREP_WORK_LIMIT
    matches = []
    for row in snapshot_rows(found):
        for value in row[:-1]:
            # Bound candidate start positions and backtracking per field and across the catalog.
            work, may_match = search_work(value)
            work_left -= work
            if work > GREP_FIELD_WORK_LIMIT or work_left < 0:
                raise DiscoveryError("Regex exceeded the search work limit. Use a more specific pattern.")
            if not may_match:
                continue
            if regex.search(value):
                matches.append(row)
                break
        if len(matches) >= max(limit, INLINE_SCHEMAS + 1):
            break
    return describe(matches[:limit], len(matches) <= INLINE_SCHEMAS)


def describe(rows, full=True):
    def item(row):
        result = dict(zip(ToolRow._fields, row[:-1]))
        if full:
            result["parameters"] = json.loads(row.arguments_json)
        elif len(row.description) > GREP_DESCRIPTION_CHARS:
            result["description"] = row.description[:GREP_DESCRIPTION_CHARS - 1] + "…"
        return result
    return [row.name for row in rows], compact_json([item(row) for row in rows])


def schema(found, name):
    if not isinstance(name, str) or not name.strip():
        raise DiscoveryError("name must be a non-empty string.")
    rows = snapshot_rows(found)
    match = next((row for row in rows if row.name == name), None)
    if match is None:
        alternatives = [row for row in rows if row.name_at_source == name]
        if len(alternatives) > 1:
            names = ", ".join(row.name for row in alternatives)
            raise DiscoveryError(f"{name!r} matches multiple deferred tools: {names}. Use a full name.")
        if not alternatives:
            raise DiscoveryError(f"No deferred tool named {name!r}. search_tools searches the "
                                 f"{len(rows)} deferred tools.")
        match = alternatives[0]
    return describe([match])
