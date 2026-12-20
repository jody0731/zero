"""Bounded case-insensitive regular expressions for skill lookup."""

import re
from re import _constants as regex_ops, _parser as regex_parser

PATTERN_CHARS = 256
FIELD_WORK_LIMIT = 2_000_000
CATALOG_WORK_LIMIT = 50_000_000
MAX_FIXED_STEPS = 1024
REPEATS = {regex_ops.MAX_REPEAT, regex_ops.MIN_REPEAT, regex_ops.POSSESSIVE_REPEAT}
ATOMS = {regex_ops.LITERAL, regex_ops.NOT_LITERAL, regex_ops.ANY, regex_ops.IN,
         regex_ops.CATEGORY, regex_ops.AT}
WORK_LIMIT = "Regex exceeded the search work limit. Use a more specific pattern."


class SearchError(ValueError):
    """Why the requested search cannot run."""


def regex_work(parsed, repeated=False, has_tail=False):
    """Bound repeat choices, alternative paths and fixed work along a path."""
    variable, paths, steps = 0, 1, 1
    for index, (op, argument) in enumerate(parsed):
        tail = has_tail or index < len(parsed) - 1
        if op in REPEATS:
            if repeated:
                raise SearchError("Regex has a nested or ambiguous repetition.")
            lower, upper, body = argument
            if lower > PATTERN_CHARS:
                raise SearchError(WORK_LIMIT)
            _, _, body_steps = regex_work(body, repeated=True, has_tail=tail)
            if tail and lower != upper:
                variable += 1
            steps += max(1, lower) * body_steps
            if steps > MAX_FIXED_STEPS:
                raise SearchError(WORK_LIMIT)
        elif op is regex_ops.SUBPATTERN:
            child_variable, child_paths, child_steps = regex_work(argument[-1], repeated, has_tail=tail)
            variable += child_variable
            paths *= child_paths
            steps += child_steps
        elif op is regex_ops.BRANCH:
            if repeated:
                raise SearchError("Regex has a nested or ambiguous repetition.")
            branches = [regex_work(branch, has_tail=tail) for branch in argument[1]]
            variable += max(count for count, _, _ in branches)
            paths *= sum(count for _, count, _ in branches)
            steps += max(count for _, _, count in branches)
        elif op not in ATOMS:
            raise SearchError("Regex uses an unsupported assertion or backreference.")
        else:
            steps += 1
    return variable, paths, steps


def literal_runs(parsed):
    """Find the leading literal and other literals every match must contain."""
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


def compile_search(pattern):
    if not isinstance(pattern, str) or not pattern:
        raise SearchError("pattern must be a non-empty string.")
    if len(pattern) > PATTERN_CHARS:
        raise SearchError(f"Regex exceeds {PATTERN_CHARS} characters.")
    try:
        parsed = regex_parser.parse(pattern, re.IGNORECASE)
        repeats, paths, steps = regex_work(parsed)
        if repeats > 2 or paths > 16:
            raise SearchError("Regex has too many variable repetitions or alternatives.")
        regex = re.compile(pattern, re.IGNORECASE)
    except (re.error, OverflowError, RecursionError) as error:
        raise SearchError(f"Invalid regex: {error}") from None
    minimum_width, _ = parsed.getwidth()
    prefix, required = literal_runs(parsed)
    literals = tuple(re.compile(re.escape(run), re.IGNORECASE) for run in required)
    # Count overlapping starts with the same Unicode case matching as the search.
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
