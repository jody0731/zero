"""Typed log records, branches and the state each branch leaves behind."""

import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256

from core import attribution, entries, prompts, tools
from core.attribution import is_turn_input
from core.entries import Entry
from core.llm import QUOTA_CODES, usage_counts

LOG_FORMAT = 13
# A flat session header is evidence of an old log only before entries became mandatory.
FIRST_ENTRY_FORMAT = 8
CORE_SWITCHABLE = ("mode", "network", "model", "workspace")
MODEL_VISIBLE = list(CORE_SWITCHABLE)
SWITCHABLE = list(CORE_SWITCHABLE)
OLD_NAMES = {}
NONE_DEFAULTS = {}
EFFORT_SETTINGS = ("thinking_effort",)
AUTHORIZATION_DENIED = "model_authorization_denied"
LOG_REPAIR = "repairs_log"
CANCELS_ASK = "cancels_ask"
REPAIR_BOUNDARY = "log_repaired"


def add_switchable(name, aliases=(), *, model_visible=False, none_default=None):
    """Register a component-owned switchable session setting."""
    if name not in SWITCHABLE:
        SWITCHABLE.append(name)
    if model_visible and name not in MODEL_VISIBLE:
        MODEL_VISIBLE.append(name)
    for alias in aliases:
        OLD_NAMES[alias] = name
    if none_default is not None:
        NONE_DEFAULTS[name] = none_default


@dataclass(frozen=True, slots=True)
class LogRecord:
    seq: int
    entry: Entry
    parent: int | None = None
    log_format: int | None = None

    @property
    def time(self) -> str | None:
        return self.entry.created_at


class OldLog(ValueError):
    """This session's log belongs to an earlier format."""

    def __init__(self, found):
        self.found = found
        super().__init__("This session's log uses an older format. Run zero update --home on a supported home.")


class NewerLog(ValueError):
    """This ZERO cannot open a log written in a newer format."""

    def __init__(self, found):
        self.found = found
        super().__init__(
            f"this session's log was written by a newer ZERO (its format "
            f"{found}; this one reads {LOG_FORMAT}): update ZERO to open it"
        )


class DuplicateTerminalId(ValueError):
    """A session log has two turn_end records sharing the same entry id."""


UNOPENABLE_LOG_ERRORS = (OldLog, NewerLog, DuplicateTerminalId)


def check_terminal_ids(records, *, after_seq=0):
    """Reject duplicate turn_end entry ids after the inherited boundary."""
    seen = set()
    for record in records:
        terminal_id = check_terminal_id(record, seen, after_seq=after_seq)
        if terminal_id is not None:
            seen.add(terminal_id)


def check_terminal_id(record, seen, *, after_seq):
    """Return a local terminal ID after checking it against the preceding records."""
    if record.seq > after_seq and entries.has(record.entry, "turn_end"):
        terminal_id = record.entry.id
        if terminal_id in seen:
            raise DuplicateTerminalId(f"duplicate terminal record id {terminal_id!r}")
        return terminal_id
    return None


def _decode_native(line, *, first=False) -> LogRecord:
    if not isinstance(line, dict):
        raise ValueError("a log line needs a record object")
    found = line.get("format") if first else None
    if found is not None and type(found) is not int:
        raise ValueError("a log format must be an integer")
    if "entry" not in line:
        if first and line.get("type") == "session":
            if found is None or found < FIRST_ENTRY_FORMAT:
                raise OldLog(found)
            if found > LOG_FORMAT:
                raise NewerLog(found)
        if found is not None:
            raise ValueError(f"a format {found} log line needs an entry")
        raise ValueError("a log line needs an entry")
    seq = line.get("seq")
    parent = line.get("parent")
    if type(seq) is not int or seq < 1:
        raise ValueError("a log record needs a positive sequence number")
    if parent is not None and (type(parent) is not int or not 0 <= parent < seq):
        raise ValueError("a log record's parent must precede it")
    raw = line["entry"]
    if not isinstance(raw, dict) or not all(entries.nonempty(raw.get(name)) for name in ("type", "id")):
        raise ValueError("invalid entry envelope")
    # Only a valid envelope identifies a log version. An invalid opening
    # may precede a durable replacement header for this particular session.
    if found is not None and found > LOG_FORMAT:
        raise NewerLog(found)
    entry = Entry.from_dict(raw)
    if first and (found is None or found < LOG_FORMAT):
        raise OldLog(found)
    return validate_record(LogRecord(seq, entry, parent, found))


def read_record(line, *, first=None) -> LogRecord:
    """Decode one current record."""
    if first is None:
        first = isinstance(line, dict) and line.get("seq") == 1
    return _decode_native(line, first=first)


def _nonnegative_number(value):
    try:
        return type(value) in (int, float) and value >= 0 and math.isfinite(value)
    except OverflowError:
        return False


def validate_terminal_notice(value):
    """Validate a persisted subagent terminal-notice snapshot."""
    if not isinstance(value, Mapping):
        raise ValueError("malformed terminal_notice snapshot")
    action = value.get("action")
    if action == "suppress":
        if set(value) != {"action"}:
            raise ValueError("malformed terminal_notice snapshot")
        return value
    if action != "send" or set(value) != {"action", "title", "use", "incomplete"}:
        raise ValueError("malformed terminal_notice snapshot")
    if not isinstance(value["title"], str):
        raise ValueError("malformed terminal_notice snapshot")
    if not isinstance(value["incomplete"], bool):
        raise ValueError("malformed terminal_notice snapshot")
    use = value["use"]
    if not isinstance(use, Mapping) or set(use) != {
        "seconds", "weighted_tokens", "prompt_tokens",
        "cached_tokens", "completion_tokens", "dollars",
    }:
        raise ValueError("malformed terminal_notice snapshot")
    for name in ("seconds", "weighted_tokens", "dollars"):
        if name == "dollars" and use[name] is None:
            continue
        if not _nonnegative_number(use[name]):
            raise ValueError("malformed terminal_notice snapshot")
    for name in ("prompt_tokens", "cached_tokens", "completion_tokens"):
        count = use[name]
        if type(count) is not int or count < 0:
            raise ValueError("malformed terminal_notice snapshot")
    return value


def validate_record(record: LogRecord) -> LogRecord:
    """Validate stored usage and settings. Omitted fields and null mean unreported.

    An empty price tuple also means unpriced. A quoted price has three rates.
    """
    entry = record.entry.require_root()
    if entries.has(entry, "header"):
        fork = entry.get("forked_from")
        if isinstance(fork, Mapping) and "copied_through" in fork:
            raise OldLog(record.log_format)
    if entries.has(entry, "turn_end"):
        fields = entry.fields or {}
        if not entries.nonempty(fields.get("outcome")):
            raise ValueError("turn_end outcome must be a nonempty string")
        if "answer" in fields and not isinstance(fields["answer"], str):
            raise ValueError("turn_end answer must be a string")
        if "terminal_notice" in fields:
            validate_terminal_notice(entry.get("terminal_notice"))
        if "unresolved_calls" in fields:
            validate_unresolved_calls(entry)
    settings = entry.get("settings")
    if settings is not None and not isinstance(settings, Mapping):
        raise ValueError("log settings must be an object")
    settings = settings or {}
    counts = {
        name: entry.get(name) for name in (
            "prompt_tokens", "cached_tokens", "completion_tokens", "tokens_after",
            "native_media_count", "native_media_tokens",
        )
    }
    counts["context_limit"] = settings.get("context_limit")
    for name, value in counts.items():
        if value is not None and (type(value) is not int or value < 0):
            raise ValueError(f"{name} must be a nonnegative integer")
    actor = entry.get("actor")
    if actor is not None:
        if not isinstance(actor, Mapping):
            raise ValueError("actor must be an object")
        attribution.validate_actor(actor)
    for name in (
        "seconds", "agent_seconds", "wait_seconds", "waited", "model_seconds",
        "elapsed_seconds", "weighted_tokens", "billed_dollars",
    ):
        value = entry.get(name)
        if value is not None and not _nonnegative_number(value):
            raise ValueError(f"{name} must be a finite nonnegative number")
    for fields in (entry.fields or {}, settings):
        for name in ("price", "reference_price", "fallback_price"):
            value = fields.get(name)
            if value is not None and (
                not isinstance(value, tuple) or len(value) not in (0, 3)
                or not all(_nonnegative_number(rate) for rate in value)
            ):
                raise ValueError(f"{name} must contain three finite nonnegative rates")
    return record


def validate_unresolved_calls(entry):
    """Validate the closure metadata without accepting saved tool output."""
    calls = entry.get("unresolved_calls")
    if (entry.origin != "system" or not isinstance(calls, tuple) or not calls
            or entry.get("outcome") not in (
                "crashed", "interrupted", "quota_exhausted", "timed_out",
                "budget_exceeded",
            )):
        raise ValueError("malformed turn_end unresolved calls")
    seen = set()
    for call in calls:
        if not isinstance(call, Mapping):
            raise ValueError("malformed turn_end unresolved calls")
        target, closed = call.get("call"), call.get("closed")
        keys = {"call", "closed"}
        if closed == "not_started":
            keys.add("result")
            if not entries.nonempty(call.get("result")):
                raise ValueError("malformed turn_end unresolved calls")
        if (set(call) != keys or not entries.nonempty(target)
                or closed not in ("not_started", "unknown", None) or target in seen):
            raise ValueError("malformed turn_end unresolved calls")
        seen.add(target)


def validate_transition(previous, record):
    if previous is not None:
        if record.seq <= previous.seq:
            raise ValueError("log sequence numbers must increase")
        previous_offset = datetime.fromisoformat(previous.time).utcoffset()
        offset = datetime.fromisoformat(record.time).utcoffset()
        if (offset is None) != (previous_offset is None):
            raise ValueError("log timestamps must consistently include or omit an offset")
    return record


def read_line(line, previous, *, decode=None):
    decode = read_record if decode is None else decode
    return validate_transition(previous, decode(json.loads(line.decode("utf-8")), first=previous is None))


def clock_for(instant, recorded_at):
    """Use a log's timestamp convention for a live clock reading."""
    if recorded_at is not None and datetime.fromisoformat(recorded_at).utcoffset() is None:
        return instant.astimezone().replace(tzinfo=None)
    return instant.astimezone() if instant.utcoffset() is None else instant


def repair_receipt_id(session, inbox, *, cutoff=()):
    return sha256(json.dumps([LOG_REPAIR, session, inbox, *cutoff]).encode()).hexdigest()


def is_terminal_receipt(record, session):
    entry = record.entry
    if not entries.has(entry, "turn_end"):
        return False
    inbox = entry.get("inbox")
    if entry.get("disposition") == AUTHORIZATION_DENIED:
        return True
    if not entries.nonempty(inbox):
        return False
    return matches_receipt_id(record, session, inbox)


def matches_receipt_id(record, session, inbox):
    entry = record.entry
    cutoff = entries.linked_to(entry, LOG_REPAIR)
    if entry.id == repair_receipt_id(session, inbox):
        return True
    if cutoff is None:
        return False
    return entry.id == cutoff_receipt_id(session, inbox, record.parent, cutoff, entry)


def cutoff_receipt_id(session, inbox, seq, entry_id, ending):
    # Replacement headers deliberately reuse their ID even after total log
    # loss. In that case the terminal carries the missing input's submitter.
    cutoff = (seq, entry_id)
    if seq == 1 and entry_id == repair_header_id(session):
        cutoff += (attribution.entry_owner_key(ending),)
    return repair_receipt_id(session, inbox, cutoff=cutoff)


@dataclass(frozen=True, slots=True)
class RepairSpan:
    damage_offset: int
    receipt_offset: int
    receipt: LogRecord


@dataclass(frozen=True, slots=True)
class LogPrefix:
    records: tuple[LogRecord, ...]
    invalid_offset: int | None
    spans: tuple[RepairSpan, ...] = ()
    is_torn_tail: bool = False

    @property
    def last(self):
        return self.records[-1] if self.records else None

    @property
    def cutoff_at(self):
        return self.last.time if self.last is not None else None

    @property
    def repairs(self):
        return tuple(span.receipt for span in self.spans)

    def receipt_id_for(self, session, inbox, ending, *, reserved=False):
        """A receipt can outlive its log in SQLite."""
        first = repair_receipt_id(session, inbox)
        if self.last and (reserved or any(record.entry.id == first for record in self.records)):
            return cutoff_receipt_id(session, inbox, self.last.seq, self.last.entry.id, ending)
        return first

    @property
    def terminal(self):
        records = branch(self.records)
        if not unfinished_turn(records):
            return next((record for record in reversed(records)
                         if entries.has(record.entry, "turn_end")), None)
        return None


def read_prefix(data, session, *, decode=None, recover_spans=True, matches_boundary=None):
    """Keep reading after each verified repair. Report any damage still open."""
    decode = read_record if decode is None else decode
    records, spans = [], []
    offset = 0
    while offset < len(data):
        end = data.find(b"\n", offset)
        if end < 0:
            return LogPrefix(tuple(records), offset, tuple(spans), is_torn_tail=True)
        line = data[offset:end]
        if line.strip():
            try:
                record = read_line(line, records[-1] if records else None, decode=decode)
            except (OldLog, NewerLog):
                raise
            except (ValueError, TypeError, KeyError, RecursionError):
                prefix = LogPrefix(tuple(records), offset, tuple(spans))
                if not recover_spans:
                    return prefix
                found = find_repair(
                    data, end + 1, session, prefix,
                    decode=decode, matches_boundary=matches_boundary,
                )
                if found is None:
                    return prefix
                record, receipt_offset, end = found
                spans.append(RepairSpan(offset, receipt_offset, record))
            records.append(record)
        offset = end + 1
    return LogPrefix(tuple(records), None, tuple(spans))


def find_repair(data, offset, session, prefix, *, decode=None, matches_boundary=None):
    matches_boundary = matches_repair_boundary if matches_boundary is None else matches_boundary
    pending = unfinished_turn(branch(prefix.records))
    owner = pending[0].entry.get("inbox") if pending else None
    terminal = prefix.terminal if not pending and log_format(prefix.records) == LOG_FORMAT else None
    while (end := data.find(b"\n", offset)) >= 0:
        receipt_offset = offset
        line = data[offset:end]
        offset = end + 1
        try:
            record = read_line(line, prefix.last, decode=decode)
        except (OldLog, NewerLog):
            if not prefix.records:
                raw = json.loads(line.decode("utf-8"))
                entry = raw.get("entry") if isinstance(raw, dict) else None
                if isinstance(entry, dict) and entry.get("id") == repair_header_id(session):
                    kind = entry.get("type")
                    spec = entries.SPECS.get(kind) if isinstance(kind, str) else None
                    if spec is not None and spec.role == "header":
                        raise
            continue
        except (ValueError, TypeError, KeyError, RecursionError):
            continue
        inbox = record.entry.get("inbox")
        if not prefix.records:
            if matches_repair_header(record, session):
                return record, receipt_offset, end
        elif terminal is not None:
            if matches_boundary(record, session, terminal, prefix):
                return record, receipt_offset, end
        elif (entries.nonempty(inbox) and (not pending or inbox == owner)
              and matches_repair_receipt(record, session, inbox, prefix)):
            return record, receipt_offset, end
    return None


def matches_repair_receipt(record, session, inbox, prefix):
    """Bind a repair to the owning inbox and the exact trusted cutoff."""
    entry = record.entry
    if prefix.last and matches_repair_header(prefix.last, session):
        header = prefix.last.entry
        if header.get("repair_inbox") == inbox:
            ending = header.get("repair_turn_end")
            if isinstance(ending, Mapping) and attribution.entry_owner_key(ending) != attribution.entry_owner_key(entry):
                return False
    return (
        entries.has(entry, "turn_end") and entry.get("inbox") == inbox
        and entries.nonempty(entry.get("outcome"))
        and matches_receipt_id(record, session, inbox)
        and all(previous.entry.id != entry.id for previous in prefix.records)
        and matches_repair_link(record, prefix)
    )


def matches_repair_boundary(record, session, terminal, prefix):
    """Seal damage after a terminal decision already present in the prefix."""
    entry = record.entry
    return (entries.has(entry, "note") and entry.get("kind") == REPAIR_BOUNDARY
            and entry.get("terminal") == terminal.entry.id
            and entry.id == repair_boundary_id(session, prefix)
            and matches_repair_link(record, prefix))


def repair_header_id(session):
    return repair_receipt_id(session, ["header"])


def matches_repair_header(record, session):
    entry = record.entry
    return (record.seq == 1 and record.parent == 0 and record.log_format == LOG_FORMAT
            and entries.has(entry, "header") and entry.origin == "system"
            and entry.id == repair_header_id(session))


def pending_header_repair(records, session):
    """The inbox still owed a receipt after the replacement header reached disk."""
    if (records and entries.nonempty(inbox := records[0].entry.get("repair_inbox"))
            and matches_repair_header(records[0], session)):
        prefix = LogPrefix((records[0],), None)
        if len(records) < 2 or not matches_repair_receipt(records[1], session, inbox, prefix):
            return inbox
    return None


def repair_boundary_id(session, prefix):
    return repair_receipt_id(session, [REPAIR_BOUNDARY, prefix.last.entry.id])


def matches_repair_link(record, prefix):
    last = prefix.last
    parent = last.seq if last is not None else 0
    entry = record.entry
    return (
        entry.origin == "system"
        and entries.linked_to(entry, LOG_REPAIR) == (last.entry.id if last else None)
        and record.parent == parent and record.seq == parent + 1
        and (last is None or entry.get("repair_cutoff_at", record.time) == prefix.cutoff_at)
    )


def log_format(records: Sequence[LogRecord]):
    """The session header's format. A log with no header needs format 1 recovery."""
    if records and entries.has(records[0].entry, "header"):
        return records[0].log_format or LOG_FORMAT
    return 1


def renamed(values):
    """A log's settings or switch under today's names."""
    result = {}
    for name, value in values.items():
        canonical = OLD_NAMES.get(name, name)
        if canonical in EFFORT_SETTINGS and value == "model_default":
            value = "default"
        if value is None and canonical in NONE_DEFAULTS:
            value = NONE_DEFAULTS[canonical]
        result[canonical] = value
    return result


def is_switch(record: LogRecord):
    entry = record.entry
    return entries.has(entry, "switch") or (
        entries.has(entry, "note") and entry.get("kind") == "switch"
    )


def recorded_settings(record, field="settings"):
    """The active settings recorded at a header or switch."""
    return renamed(record.entry.get(field) or {})


def starting_settings(header: LogRecord):
    """The switchable settings recorded on the first header."""
    entry = header.entry
    settings = recorded_settings(header)
    now = {
        "mode": entry.get("mode"),
        "model": entry.get("model"),
        "workspace": settings.get("workspace"),
    }
    for name in SWITCHABLE:
        if name not in now and name in settings:
            now[name] = settings[name]
    return now


def running_with(records: Sequence[LogRecord]):
    """The active switchable settings after the branch's switches."""
    if not records or not entries.has(records[0].entry, "header"):
        return {}
    now = starting_settings(records[0])
    for record in records:
        if is_switch(record):
            switched = recorded_settings(record)
            for name in SWITCHABLE:
                if name in switched and name not in CORE_SWITCHABLE:
                    now[name] = switched[name]
            now.update(recorded_settings(record, "to"))
    return now


def settings_now(records: Sequence[LogRecord]):
    """The settings on the last switch or the first header."""
    for record in reversed(records):
        if is_switch(record):
            return recorded_settings(record)
    if records and entries.has(records[0].entry, "header"):
        return recorded_settings(records[0])
    return {}


def compact_line(window, compact_at):
    chosen = compact_at or window
    return min(chosen, window) if chosen and window else chosen


def recorded_usage(entry):
    """Logs may already contain inconsistent cache counts from a provider."""
    return usage_counts(entry.get("prompt_tokens"), entry.get("cached_tokens"),
                        entry.get("completion_tokens"))


def metered(meter, record: LogRecord, compact_at=None):
    """Fold a record's window, model usage, or compacted size into the meter."""
    meter = dict(meter or {"tokens": None, "line": None, "cached_share": None})
    entry = record.entry
    if entries.has(entry, "header") or is_switch(record):
        window = (entry.get("settings") or {}).get("context_limit")
        meter["line"] = compact_line(window, compact_at)
    elif entries.has(entry, "assistant_reply") and (
        entry.get("prompt_tokens") is not None or entry.get("completion_tokens") is not None
    ):
        prompt, cached, completion = recorded_usage(entry)
        meter["tokens"] = (prompt or 0) + (completion or 0)
        meter["cached_share"] = None if cached is None or not prompt else cached / prompt
    elif entries.has(entry, "context_boundary") and entry.get("tokens_after"):
        meter["tokens"] = entry.get("tokens_after")
        meter["cached_share"] = None
    return meter


def context_meter(records: Sequence[LogRecord], compact_at=None):
    """The branch's context size and cache share after the first model call."""
    meter = None
    for record in records:
        meter = metered(meter, record, compact_at)
    return meter if meter and meter["tokens"] else None


def parent_of(record: LogRecord):
    """The explicit parent at a rewind, or the previous sequence number."""
    return record.seq - 1 if record.parent is None else record.parent


def branch_from(record, by_seq):
    """Follow the parent chain from a record and return it in timeline order."""
    path = []
    while record is not None:
        path.append(record)
        parent = parent_of(record)
        if parent >= record.seq:
            raise ValueError("a log record's parent must precede it")
        record = by_seq.get(parent)
    path.reverse()
    return path


def branch(records: Sequence[LogRecord]):
    """The current branch from the root to the last record."""
    if not any(record.parent is not None for record in records):
        return records
    return branch_from(records[-1], {record.seq: record for record in records})


def is_rewind_point(record: LogRecord):
    """Whether this user message began a turn that can be rewound."""
    entry = record.entry
    return (entries.has(entry, "user_message") and not entry.get("steer")
            and not entry.get("continue") and not attribution.is_notice(entry))


def rewind_points(records: Sequence[LogRecord]):
    """The user's turn-opening messages on the current branch, oldest first."""
    return [record for record in branch(records) if is_rewind_point(record)]


def left_behind_by(records: Sequence[LogRecord], seq):
    """The record before a rewind point and the branch that the rewind drops."""
    path = branch(records)
    for index, record in enumerate(path):
        if record.seq == seq:
            if not is_rewind_point(record):
                raise ValueError(f"record {seq} isn't one of the user's messages "
                                 "that starts a turn")
            return path[index - 1], path[index:]
    raise ValueError(f"record {seq} isn't on the conversation's current branch")


def result_entries(entry):
    """Tool results, including closures saved with a local terminal decision."""
    if entries.has(entry, "tool_result"):
        return (entry,)
    if entries.has(entry, "turn_end"):
        return tuple(child for child in entry.entries or ()
                     if child.origin == "tool" and entries.has(child, "tool_result"))
    return ()


def turns(records: Sequence[LogRecord]):
    """Turns in the trajectory's shape, with a restarted turn kept together."""
    result = []
    steps = {}
    for record in records:
        entry = record.entry
        number = entry.get("step")
        if is_turn_input(entry):
            text = attribution.delivered_text(entry)
            if entry.get("steer") and result:
                result[-1].setdefault("steers", []).append(text)
                continue
            result.append({"question": text, "steps": []})
            steps = {}
        elif not result:
            continue
        elif entries.has(entry, "assistant_reply"):
            step = {
                "step": number, "content": entries.project(entry) or None,
                "tool_calls": [],
                **{name: entry.get(name) for name in (
                    "finish_reason", "prompt_tokens", "cached_tokens",
                    "completion_tokens", "retries", "model_seconds",
                )},
                "seconds": 0.0,
            }
            if entry.get("empty"):
                step["empty"] = True
            if "reply" in (entry.fields or {}):
                step["reply"] = entries.thaw(entry.get("reply"))
            steps[number] = step
            result[-1]["steps"].append(step)
        elif entries.has(entry, "step") and number in steps:
            step = steps[number]
            step["seconds"] = entry.get("seconds")
            errors = entry.get("hook_errors")
            if errors:
                step["hook_errors"] = entries.thaw(errors)
        elif entries.has(entry, "turn_end"):
            result[-1].update({
                name: entries.thaw(entry.get(name))
                for name in (
                    "outcome", "seconds", "agent_seconds", "wait_seconds",
                    "detail", "answer", "reply", "error", "hook_errors",
                )
                if name in (entry.fields or {})
            })
        for tool_result in result_entries(entry):
            if (tool_result.get("closed") == "not_started"
                    or (step := steps.get(tool_result.get("step"))) is None):
                continue
            call = {name: tool_result.get(name) for name in (
                "tool", "arguments", "result", "bad_call", "denied",
            )}
            if "closed" in (tool_result.fields or {}):
                call["closed"] = tool_result.get("closed")
            step["tool_calls"].append({**call, **entries.thaw(tool_result.get("notes") or {})})
    return result


def open_turn_start(start, index, record: LogRecord):
    """Update the start of the unfinished turn when a record starts or closes it."""
    if is_turn_input(record.entry) and not record.entry.get("steer"):
        return index
    if entries.has(record.entry, "turn_end"):
        return None
    return start


def unfinished_turn(records: Sequence[LogRecord]):
    """The unfinished turn's records, or an empty slice."""
    start = None
    for index, record in enumerate(records):
        start = open_turn_start(start, index, record)
    return records[start:] if start is not None else records[:0]


def turn_model(records, primary_name):
    """The route recorded for a turn, including a fallback selected before a cut."""
    return next(
        (name for record in reversed(records)
         if (name := record.entry.get("fallback")
             or (record.entry.get("model_failure") or {}).get("fallback"))),
        primary_name,
    )


def turn_times(records: Sequence[LogRecord], *, end_at=None):
    """Elapsed and waiting seconds, omitting gaps marked by a restart."""
    if not records:
        return 0.0, 0.0
    ended = clock_for(datetime.fromisoformat(end_at), records[0].time) if end_at is not None else (
        datetime.fromisoformat(records[-1].time)
    )
    seconds = (ended - datetime.fromisoformat(records[0].time)).total_seconds()
    waited = 0.0
    previous = records[0]
    for record in records:
        entry = record.entry
        if entries.has(entry, "answer"):
            waited += entry.get("waited") or 0
        elif entries.has(entry, "note") and entry.get("kind") == "restarted":
            restarted = min(datetime.fromisoformat(record.time), ended)
            gap = (restarted - datetime.fromisoformat(previous.time)).total_seconds()
            seconds -= max(gap, 0.0)
        previous = record
    return max(seconds, 0.0), waited


def parked_ask(records: Sequence[LogRecord], *, current_turn=False):
    """The ask still waiting for a reply in the unfinished turn."""
    ask = None
    for record in records if current_turn else unfinished_turn(records):
        entry = record.entry
        if entries.has(entry, "ask"):
            ask = record
        elif ask is not None and entries.linked_to(entry, CANCELS_ASK) == ask.entry.id:
            ask = None
        elif entries.has(entry, "answer") and ask is not None:
            if entries.linked_to(entry, "answers") == ask.entry.id:
                ask = None
    return ask


def is_consent_quota(entry):
    return entries.has(entry, "answer") and entry.get("outcome") == "quota_exhausted"


def consent_quota(pending: Sequence[LogRecord]):
    """The receipt that ended consent before the parked call could run."""
    return next((record for record in reversed(pending) if is_consent_quota(record.entry)), None)


def compaction_stop_outcome(entry):
    """The terminal outcome of a failed compaction, including older quota reports."""
    if not entries.has(entry, "compaction_failed"):
        return None
    outcome = entry.get("stop_outcome")
    if outcome == "quota_exhausted":
        return outcome
    # Older handoff failures identify the round without a fresh field.
    if outcome == "failed" and (entry.get("fresh") or entry.get("reason") == "round"):
        return outcome
    report = entry.get("model_failure")
    code = report.get("provider_code") if isinstance(report, Mapping) else None
    if isinstance(code, str) and code in QUOTA_CODES:
        return "quota_exhausted"
    return None


def stopped_compaction(records: Sequence[LogRecord]):
    """A durable compaction failure that the unfinished turn never went past."""
    for record in reversed(records):
        entry = record.entry
        if compaction_stop_outcome(entry) is not None:
            return record
        if any(entries.has(entry, trait) for trait in (
            "assistant_reply", "ask", "answer", "context_boundary", "retry", "step",
        )):
            break
        if is_turn_input(entry) and entry.get("steer"):
            break
        if entries.has(entry, "note") and entry.get("kind") == "fallback":
            break
        # Recovery can close dangling calls after the stop was recorded.
        if entries.has(entry, "tool_result") and entry.get("closed") is None:
            break
    return None


def is_blocked_approval_stop(entry):
    """True when `entry` durably records an `ask_policy='return_to_caller'` stop."""
    if entries.has(entry, "tool_result") and entry.get("blocked_on_approval") is True:
        return True
    return entries.has(entry, "note") and entry.get("kind") == "blocked_on_approval"


def blocked_approval_stop(records: Sequence[LogRecord]):
    """A durable `blocked_on_approval` decision that the unfinished turn never went past."""
    for record in reversed(records):
        entry = record.entry
        if is_blocked_approval_stop(entry):
            return record
        if any(entries.has(entry, trait) for trait in (
            "assistant_reply", "ask", "answer", "context_boundary", "retry", "step",
        )):
            break
        if is_turn_input(entry) and entry.get("steer"):
            break
        if entries.has(entry, "tool_result") and entry.get("closed") is None:
            break
    return None


def blocked_pending_ask(records: Sequence[LogRecord]):
    """Recover the structured `pending_ask` dict from a durable blocked-approval stop."""
    found = blocked_approval_stop(records)
    if found is None:
        return None
    raw = found.entry.get("pending_ask")
    return entries.thaw(raw) if isinstance(raw, Mapping) else None


def recorded_stop(records: Sequence[LogRecord]):
    """A durable stop already decided before the turn could close."""
    return (
        consent_quota(records)
        or blocked_approval_stop(records)
        or stopped_compaction(records)
    )


def lost_reply(records: Sequence[LogRecord], *, current_turn=False):
    """The legacy reply a restart must still write into the conversation."""
    answer = None
    for record in records if current_turn else unfinished_turn(records):
        entry = record.entry
        if entries.has(entry, "answer"):
            cancelled = (not is_consent_quota(entry)
                         and not entry.get("yes") and entry.get("kind") not in ("question", "observation")
                         and "interaction" not in (entry.fields or {})
                         and entry.get("choice") != "no")
            answer = record if cancelled else None
        elif answer is not None and is_turn_input(entry):
            if entry.get("inbox") == answer.entry.get("inbox"):
                answer = None
    return answer


def dangling_calls(records: Sequence[LogRecord]):
    """Calls without a result, paired with the assistant reply's step."""
    pending = {}
    for record in records:
        entry = record.entry
        if entries.has(entry, "assistant_reply"):
            for call in entries.tool_calls(entry):
                pending[call.id or entries.call_id(call)] = (entry.get("step"), call)
        for result in result_entries(entry):
            target = entries.linked_to(result, "answers")
            if pending.pop(target, None) is None:
                for key, (_, call) in tuple(pending.items()):
                    if entries.call_id(call) == target:
                        del pending[key]
    return list(pending.values())


def closing_results(records: Sequence[LogRecord], result, closed):
    """Result fields for unresolved calls, including saved question replies."""
    asks = {
        entry.id: (entry.get("step"), entries.linked_to(entry, "asks_about"))
        for record in records
        if entries.has(entry := record.entry, "ask") and entry.get("kind") in ("question", "observation")
    }
    answers = {
        asks[target]: (
            entry.get("text") if entry.get("kind") == "observation"
            else attribution.question_result(entry, entry.get("text"))
        )
        for record in records if entries.has(entry := record.entry, "answer")
        and entry.get("kind") in ("question", "observation")
        and (target := entries.linked_to(entry, "answers")) in asks
    }
    for step, raw in dangling_calls(records):
        name = raw.get("name")
        arguments = raw.get("arguments")
        call_id = entries.call_id(raw)
        through = {}
        if inner := tools.unwrapped(name, arguments):
            through = {"called_through": name}
            name, arguments = inner
        _, error = tools.check(name, arguments)
        fields = {
            "step": step, "call": call_id, "tool": name, "arguments": arguments,
            "result": result, "bad_call": bool(error), "denied": False, "ran": False,
            "notes": {}, "closed": closed, **through,
        }
        if (step, call_id) in answers:
            fields.update(result=answers[step, call_id], ran=True)
            del fields["closed"]
        yield fields


def restart_note(records: Sequence[LogRecord], now=None, extra=""):
    """Describe the gap and any observed side effects before repair writes a record."""
    last = datetime.fromisoformat(records[-1].time)
    now = clock_for(now or datetime.now(), records[-1].time)
    seconds = max(0, int((now - last).total_seconds()))
    return prompts.PROMPTS.notice("restarted", ago=span(seconds), extra=extra)


def span(seconds):
    """Format a gap for the model in seconds, minutes, hours or days."""
    for size, unit, below in (
        (1, "second", 60), (60, "minute", 120 * 60), (3600, "hour", 48 * 3600),
    ):
        if seconds < below:
            count = seconds // size
            return f"{count} {unit}{'' if count == 1 else 's'}"
    count = seconds // 86400
    return f"{count} day{'' if count == 1 else 's'}"


def ended_fresh(records: Sequence[LogRecord]):
    """The answer when a fresh compaction ended a turn before it could close."""
    for at in range(len(records) - 1, -1, -1):
        entry = records[at].entry
        if entries.has(entry, "context_boundary") and entry.get("fresh"):
            last = next((row.entry for row in reversed(records[:at])
                         if entries.has(row.entry, "assistant_reply")), None)
            return (entries.project(last) or "").strip() if last is not None else ""
        if is_turn_input(entry) or any(entries.has(entry, trait) for trait in (
            "assistant_reply", "tool_result",
        )):
            return None
    return None


def final_answer(records: Sequence[LogRecord]):
    """The latest nonempty reply without further tool calls in this turn."""
    for record in reversed(records):
        entry = record.entry
        if is_turn_input(entry) or (entries.has(entry, "note") and entry.get("kind") == "reply_repair"):
            return None
        if entries.has(entry, "assistant_reply"):
            if not entry.get("empty") and entry.get("finish_reason") != "length":
                text = entries.project(entry)
                if not any(entries.tool_calls(entry)) and text.strip():
                    return text
            return None
    return None


def terminal_answer(records: Sequence[LogRecord], end: LogRecord):
    """The answer on a terminal record or saved on the turn it closes."""
    if "answer" in (end.entry.fields or {}):
        return end.entry.get("answer")
    if end.entry.get("outcome") != "answered":
        return None
    before = next((index + 1 for index in range(len(records) - 1, -1, -1)
                   if records[index].seq < end.seq), 0)
    turn = unfinished_turn(branch((*records[:before], end))[:-1])
    answer = final_answer(turn)
    return answer if answer is not None else ended_fresh(turn)
