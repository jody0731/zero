"""Model context and transcript projections of a native conversation timeline."""

import json
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import datetime
from hashlib import sha256

from core import attribution, entries, timeline, prompts
from core.entries import Entry
from core.timeline import LogRecord
from core.timeline import result_entries as result_entries

SYSTEM_RECORDS = ("header", "system_prompt", "context_boundary")
UNKNOWN = (
    "Tool call interrupted before a result was recorded; its outcome is unknown."
)
RECONCILES = "reconciles"
MID_TURN = "[The user wrote this while you were working.]"
SENT = "[Sent {when}]"
LEFT_BEHIND = (
    "[This started from record {seq} of this session's log, on a part of the "
    "conversation a rewind left behind.]"
)


def when(iso):
    """Format the local time a message was sent for the model."""
    moment = datetime.fromisoformat(iso).astimezone()
    return f"{moment:%a} {moment.day} {moment:%b %Y, %H:%M %Z}"


def sent(entry: Entry, *, text=None):
    """A message's text and timestamp, with attribution around a notice or speaker."""
    text = entries.text(entry) if text is None else text
    source = entry.get("source")
    if attribution.is_notice(entry):
        if entry.get("left_behind"):
            note = LEFT_BEHIND.format(seq=entry.get("started_from_seq"))
            text = f"{note}\n{text}"
        block = "agent_event" if source == "session" else f"{source}_event"
        text = prompts.PROMPTS.notice(block, text=text)
    else:
        actor = attribution.actor_of(entry)
        multi = bool(entry.get("_multi_actor"))
        if actor is not None:
            tag = entry.get("recorded_speaker") or attribution.speaker_tag(actor, multi_actor=multi)
            if tag:
                text = f"{tag}\n{text}"
        elif source == "mcp":
            text = f"[Caller: MCP]\n{text}"
    stamp = entry.created_at
    return f"{text}\n\n{SENT.format(when=when(stamp))}" if stamp else text


def is_multi_actor_records(records: Sequence[LogRecord]) -> bool:
    """Whether this timeline involves any non-user actor (commissioned or input)."""
    if not records:
        return False
    first = records[0].entry
    if entries.has(first, "header"):
        row = first.get("row")
        if isinstance(row, Mapping):
            commissioned_by = row.get("commissioned_by")
            if commissioned_by is not None and not attribution.is_user_actor(commissioned_by):
                return True
    for record in records:
        entry = record.entry
        if attribution.is_notice(entry):
            continue
        if attribution.is_turn_input(entry) or entries.has(entry, "answer"):
            actor = attribution.actor_of(entry)
            if actor is not None and not attribution.is_user_actor(actor):
                return True
    return False


def tag_multi_actor(entry: Entry) -> Entry:
    """Mark a projected input entry in memory so `sent()` includes `[User]` tags."""
    if attribution.is_notice(entry):
        return entry
    if attribution.is_turn_input(entry) or entries.has(entry, "answer"):
        return replace(entry, fields={**(entry.fields or {}), "_multi_actor": True})
    return entry


def quoted(text):
    """Mark each line of text as a quotation."""
    return "\n".join(f"> {line}" for line in text.strip().splitlines())


def starts_context(entry: Entry):
    """Whether a record can carry the system prompt that starts model context."""
    return any(entries.has(entry, trait) for trait in SYSTEM_RECORDS)


def system_entry(record: LogRecord):
    """The system prompt, promoted to its own root when nested."""
    root = record.entry
    for node, origin, stamp, _ in entries.walk(root, include_private=False):
        if origin == "system" and entries.has(node, "system_prompt"):
            if node is root:
                return node
            return replace(node, id=node.id or root.id, origin=origin, created_at=stamp)
    return None


def reply_has_output(entry: Entry):
    """Whether an assistant reply carries text, calls, hosted output, or media."""
    for node, origin, _, depth in entries.walk(entry, include_private=False):
        if depth == 0:
            continue
        if origin == "model" and entries.has(node, "tool_call"):
            return True
        if entries.has(node, "text") and (entries.text(node) or "").strip():
            return True
        if entries.has(node, "hosted_output"):
            return True
        if entries.has(node, "attachment") or entries.has(node, "media"):
            return True
    return False


def model_entry(record: LogRecord):
    """The entry the model reads as part of the timeline."""
    entry = record.entry
    if entries.has(entry, "system_prompt") or entries.has(entry, "header"):
        return None
    if (notice := entries.replay_notice(entry)) is not None:
        return notice
    if entries.has(entry, "answer") and not entry.get("as_message"):
        return None
    if (entries.has(entry, "assistant_reply") and entry.get("empty")
            and not reply_has_output(entry)):
        return None
    if (entries.has(entry, "note") or entries.has(entry, "switch")) and (
        not entry.get("text")
    ):
        return None
    return entry if entries.has(entry, "model_visible") else None


def model_entries(record: LogRecord) -> tuple[Entry, ...]:
    """The timeline record's contribution to model history, in order."""
    if entries.has(record.entry, "turn_end"):
        return result_entries(record.entry)
    found = model_entry(record)
    return (found,) if found is not None else ()


def context_entries(record: LogRecord, reconciled=None) -> tuple[tuple[Entry, int | None], ...]:
    """The model entries owned by this record, with their saved sequence numbers."""
    projected = tuple((entry, record.seq) for entry in model_entries(record))
    return projected + reconciled.get(record.seq, ()) if reconciled else projected


def calls(record: LogRecord):
    return entries.tool_calls(record.entry)


def result_target(record: LogRecord):
    return entries.linked_to(record.entry, "answers")


def _downgrade_attachment(node: Entry):
    """Downgrade inline attachment children to reference delivery when cleared."""
    if entries.has(node, "attachment") and node.get("delivery") != "reference":
        return replace(node, fields={**(node.fields or {}), "delivery": "reference"})
    if node.entries:
        updated = tuple(_downgrade_attachment(child) for child in node.entries)
        if any(a is not b for a, b in zip(updated, node.entries)):
            return replace(node, entries=updated)
    return node


def with_result(entry: Entry, text, *, clear_media=True):
    """Keep a result's envelope and children when its text moves to a file.

    When `clear_media` is True, inline attachment children are downgraded to
    `delivery="reference"` so stale tool media is not re-sent natively.
    """
    fields = {**(entry.fields or {}), "result": text} if text is not None else (
        entry.fields
    )
    children = entry.entries
    if clear_media and children:
        updated = tuple(_downgrade_attachment(child) for child in children)
        if any(a is not b for a, b in zip(updated, children)):
            children = updated
    return replace(entry, fields=fields, entries=children)


def boundary_summary(entry: Entry):
    """The model-written summary carried by a context boundary entry."""
    return entry.get("summary") or entries.combined_text(entry, origin="model")


def latest_context_boundary(records: Sequence[LogRecord]):
    """The latest context boundary that sets the cutoff of the context."""
    for record in reversed(records):
        entry = record.entry
        if entries.has(entry, "context_boundary") and "kept_from" in (
            entry.fields or {}
        ):
            return record
    return None


def system_now(records: Sequence[LogRecord]):
    """The latest record that carries a system message."""
    for record in reversed(records):
        if starts_context(record.entry) and system_entry(record) is not None:
            return record
    return None


def in_context(records: Sequence[LogRecord], *, reconciled=None):
    """The saved records the context keeps after its system prompt and boundary."""
    if reconciled is None:
        reconciled = reconciled_results(records)
    moved = {seq for results in reconciled.values() for _, seq in results if seq is not None}
    boundary = latest_context_boundary(records)
    kept = (boundary.entry.get("kept_from") or 0) if boundary else 0
    if boundary and kept:
        # An older compactor could cut at a notice inside a tool batch.
        pending = {}
        for record in records:
            if record.seq >= kept:
                break
            if record.seq in moved:
                continue
            entry = record.entry
            if entries.has(entry, "assistant_reply"):
                for call in calls(record):
                    pair = (record.seq, call.id, entries.call_id(call))
                    pending.update((target, pair) for target in pair[1:] if target)
            else:
                closed = tuple(result for result, _ in reconciled.get(record.seq, ()))
                for result in (*result_entries(entry), *closed):
                    if pair := pending.get(entries.linked_to(result, "answers")):
                        for alias in pair[1:]:
                            pending.pop(alias, None)
        if pending:
            kept = min(pair[0] for pair in pending.values())
    return [
        record for record in records
        if record.seq >= kept and record.seq not in moved and not (
            entries.has(record.entry, "header")
            or entries.has(record.entry, "system_prompt")
        )
    ]


def handoff(boundary: LogRecord):
    """The saved context boundary if it carries a summary or visible children."""
    entry = boundary.entry
    if boundary_summary(entry) or any(
        depth and entries.has(node, "model_visible")
        for node, _, _, depth in model_nodes(entry)
    ):
        return entry
    return None


def model_nodes(entry: Entry, *, stop_at=None):
    """Project a boundary once, with the system prompt replayed on its own."""
    nodes = entries.walk(entry, include_private=False, stop_at=stop_at)
    if not entries.has(entry, "context_boundary"):
        return nodes
    return (
        item for item in nodes
        if not (entries.has(item[0], "system_prompt")
                or (item[1] == "model" and entries.has(item[0], "text")))
    )


def _tool_text(entry: Entry):
    output = entries.project(entry)
    if output is None or isinstance(output, str):
        return output
    return json.dumps(entries.thaw(output), ensure_ascii=False)


def tool_output(entry: Entry, *, include_attachments=True):
    """A tool's native output and the visible text supplied in its children."""
    output = _tool_text(entry)
    if not entry.entries:
        return output
    evidence = tuple(
        text
        for node, origin, _, depth in model_nodes(entry)
        if depth and origin == "tool" and entries.has(node, "model_visible")
        and not entries.has(node, "tool_call")
        and (include_attachments or not entries.has(node, "attachment"))
        and (text := _tool_text(node))
    )
    return "\n\n".join(filter(None, (output, *evidence))) if evidence else output


def transcript(records: Sequence[LogRecord]):
    """Old reply echoes can follow tool results, even across a page boundary."""
    answers = set()
    for record in records:
        entry = record.entry
        inbox = entry.get("inbox")
        if entries.has(entry, "answer") and inbox:
            answers.add((attribution.entry_owner_key(entry), inbox))
        if (attribution.is_turn_input(entry) and entry.get("steer")
                and (attribution.entry_owner_key(entry), inbox) in answers):
            continue
        yield record


def reconciled_results(records: Sequence[LogRecord], *, logged_records=None):
    """Pair closed calls with their logged or projected results at the turn end."""
    endings = []
    start = None
    for index, record in enumerate(records):
        entry = record.entry
        if start is not None and entry.get("unresolved_calls") and entries.has(entry, "turn_end"):
            endings.append((start, index))
        start = timeline.open_turn_start(start, index, record)
    if not endings:
        return {}

    saved = {}
    for record in records if logged_records is None else logged_records:
        if (entries.has(record.entry, "tool_result")
                and (end := entries.linked_to(record.entry, RECONCILES))):
            saved.setdefault((end, result_target(record)), record)
    reconciled = {}
    for start, index in endings:
        end = records[index]
        pending = {call["call"]: call for call in end.entry.get("unresolved_calls")}
        results = []
        for fields in timeline.closing_results(records[start:index], None, "not_started"):
            call = fields["call"]
            if (closure := pending.get(call)) is None:
                continue
            result_id = sha256(json.dumps([RECONCILES, end.entry.id, call]).encode()).hexdigest()
            logged = saved.get((end.entry.id, call))
            saved_seq = (logged.seq if logged is not None and logged.seq > end.seq
                         and logged.entry.id == result_id else None)
            if saved_seq is not None:
                results.append((logged.entry, saved_seq))
                continue
            closed = closure["closed"]
            if closed is not None:
                result = UNKNOWN if closed == "unknown" else closure["result"]
                fields.update(result=result, closed=closed, ran=False)
            elif "closed" in fields:
                # A saved question answer must still be present to replay it.
                continue
            entry = entries.make(
                "tool_result", id=result_id, origin="tool", created_at=end.time, fields=fields,
                links=(entries.Link("answers", call), entries.Link(RECONCILES, end.entry.id)),
            )
            results.append((entry, saved_seq))
        if results:
            reconciled[end.seq] = tuple(results)
    return reconciled


def conversation(records: Sequence[LogRecord], *, current_branch=False):
    """Return model context and the projected results it still owes the log."""
    if not records:
        return (), ()
    logged_records = records
    if not current_branch:
        records = timeline.branch(records)
    system = system_now(records)
    prompt = system_entry(system) if system is not None else None
    context = [prompt] if prompt is not None else []
    boundary = latest_context_boundary(records)
    cleared = {}
    if boundary is not None:
        cleared = boundary.entry.get("cleared") or {}
        if start := handoff(boundary):
            context.append(start)
    multi_actor = is_multi_actor_records(records)
    reconciled = reconciled_results(records, logged_records=logged_records)
    unwritten = []
    for record in in_context(records, reconciled=reconciled):
        for entry, saved_seq in context_entries(record, reconciled):
            if saved_seq is None:
                unwritten.append(entry)
            elif (str(saved_seq) in cleared
                  and (saved_seq != record.seq or entries.has(record.entry, "tool_result"))):
                entry = with_result(entry, cleared[str(saved_seq)])
            if multi_actor:
                entry = tag_multi_actor(entry)
            context.append(entry)
    return tuple(context), tuple(unwritten)


def replay(records: Sequence[LogRecord], *, current_branch=False):
    """The active model context after its system prompt and context boundary."""
    return conversation(records, current_branch=current_branch)[0]
