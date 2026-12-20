"""Making room in a session's context: old outputs cleared first, with no
model call, then a handoff for the older steps when that isn't enough.

The log keeps everything; a compaction is one record appended to it, and
the context becomes a view from there (core/replay.py): a system
message written again as things stand, the handoff, the steps kept as they
are, and what comes after. At the line the newest steps stay whole (a share
of the line, never fewer than the newest step); a compaction the user or
ZERO asks for keeps the newest step alone (a user's is often meant to drop a
wrong turn). A tool call never loses its result.

Clearing: each older output is saved whole in the session's results folder
and left in the context as a line naming the file. At the line, if that
leaves room for the next few steps at the session's own pace, it is the
compaction: clearing can be undone and a handoff can't. Otherwise, and
always when the user or ZERO asks (best effort) or a server refused the
request (its count was higher than the estimate), the steps before the kept
ones get a handoff, written by the model from the conversation as it
stands: the call is a prefix of the last request with the instructions
after it, so the server's cache serves it (DSH's way), and its older
outputs are saved first so the handoff can name their files. The user's or
ZERO's words on what it keeps follow the fixed form, marked with whose they
are, and never take its place.
"""

import re
import time
from collections.abc import Mapping
from uuid import uuid4

from components.context import results, room
from components.context.entries import ASKERS
from core import attribution, entries, replay, timeline

from components.context.prompts import PROMPTS

OCCASIONS = ("line", "refused", "user", "zero")
CLEARED = "[Output cleared from view: {tokens:,} tokens, saved whole in {path}.]"
CLEARED_MEDIA = (
    "[Tool output media cleared from inline view; attachment reference kept.]"
)
_ATTACHMENTS_SECTION_RE = re.compile(
    r"(?ims)^## (?:Attachments|Saved outputs)[ \t]*(?:\n.*?)?(?=^## |\Z)",
)
_CARRY_SECTION_RE = re.compile(
    r"(?ims)^## Active skills to keep[ \t]*(?:\r?\n(?P<lines>.*?))?(?=^## |\Z)",
)
# The newest steps kept as they are at the line: this share of it
TAIL_SHARE = 0.2
# An older output this many tokens or fewer stays as it is
CLEAR_FROM_TOKENS = 100
# At the line, clearing alone is the compaction when it leaves room for this
# many steps at the session's own pace (room.tokens_a_step), in its own
# counted tokens: clearing can be undone and a handoff can't (the line is
# the budget, where it sits the place for a model's cost and speed).
# Measured at 7.3.1 (evals/compaction_replay.py: 83 real sessions at lines
# of 32k to 262k): three steps hand off 30% to 56% less than 7.3's half the
# line, for 11% to 32% more read anew; two hand off little less again, for
# more compactions
CLEARED_ENOUGH_STEPS = 3


def answer_kept():
    return " " + PROMPTS.text("answer_kept")


def handoff_instructions(reason, asked="", keeps_answer=False, carry=""):
    return PROMPTS.notice(
        "handoff", occasion=PROMPTS.text("occasion_" + reason),
        replaced=PROMPTS.text("latest_step" if reason in ASKERS else "latest_steps"),
        answered=answer_kept() if keeps_answer else "", carry=carry, asked=asked,
    )


def instruction_tokens():
    return max(room.tokens(handoff_instructions(reason, keeps_answer=True))
               for reason in OCCASIONS)


def carry_instructions(candidates):
    if not candidates:
        return ""
    lines = "\n".join(
        f"- {item.name}: {item.description}" if item.description else f"- {item.name}"
        for item in candidates
    )
    return "\n" + PROMPTS.text("candidates", lines=lines)


def extract_selected_carry(summary, candidate_names):
    """Remove the selection section and return exact names in candidate order."""
    candidates = dict.fromkeys(candidate_names)
    selected = set()
    for section in _CARRY_SECTION_RE.finditer(summary):
        for line in (section["lines"] or "").splitlines():
            line = re.sub(r"^\s*(?:[-*+]\s+|\d+[.)]\s+)?", "", line).strip()
            name = line.strip("`").strip()
            if name not in candidates:
                name = re.split(r":| [-–—] ", line, maxsplit=1)[0].strip().strip("`").strip()
            if name in candidates and name.casefold() not in ("none", "(none)"):
                selected.add(name)
    cleaned = _CARRY_SECTION_RE.sub("", summary).strip()
    return cleaned, tuple(name for name in candidates if name in selected)


def _iter_visible_attachment_nodes(entry):
    """Yield descendant `attachments/file` nodes reachable only via visible parents."""
    for child in entry.entries or ():
        if entries.has(child, "private_continuation"):
            continue
        if not entries.has(child, "model_visible"):
            continue
        if entries.has(child, "attachment"):
            yield child
        yield from _iter_visible_attachment_nodes(child)


def collect_active_attachments(previous, records, *, reconciled=None):
    """Collect unique active attachment summaries in chronological order."""
    ordered = {}
    if previous is not None:
        for item in previous.get("attachments") or ():
            if not isinstance(item, Mapping):
                continue
            aid = item.get("attachment_id")
            if isinstance(aid, str) and aid:
                row = {
                    "attachment_id": aid,
                    "name": item.get("name") or aid,
                    "media_type": item.get("media_type") or "application/octet-stream",
                }
                if item.get("path"):
                    row["path"] = str(item["path"])
                ordered[aid] = row
    projected_entries = (
        entry for record in records for entry, _ in replay.context_entries(record, reconciled)
    )
    for projected in projected_entries:
        for node in _iter_visible_attachment_nodes(projected):
            aid = node.get("attachment_id")
            if not isinstance(aid, str) or not aid:
                continue
            row = {
                "attachment_id": aid,
                "name": node.get("name") or aid,
                "media_type": node.get("media_type") or "application/octet-stream",
            }
            if node.get("path"):
                row["path"] = str(node.get("path"))
            ordered[aid] = row
    return list(ordered.values())


def format_attachment_lines(attachments):
    """Format active attachment summaries as compact bullet lines."""
    lines = []
    for item in attachments:
        aid = item["attachment_id"]
        name = item.get("name") or aid
        media = item.get("media_type") or "application/octet-stream"
        path = item.get("path")
        if path:
            lines.append(f"- {aid}: {name} ({media}) at {path}")
        else:
            lines.append(f"- {aid}: {name} ({media})")
    return "\n".join(lines)


def saved_outputs(previous, lines, body, reconciled):
    """Keep one reference per original, including previews in the retained tail."""
    earlier = previous.get("saved") or () if previous else ()
    saved = {path_in(line): line for line in earlier}
    for line in lines.values():
        if has_saved_file(line):
            saved[path_in(line)] = line
    for record in body:
        for entry, _ in replay.context_entries(record, reconciled):
            if entries.has(entry, "tool_result") and (path := entry.get("saved_path")):
                saved.setdefault(path, f"[Output saved whole in {path}.]")
    return sorted(saved.values())


def with_references(summary, attachments, saved=()):
    """Replace generated inventories with the authoritative files, once each."""
    sections = [_ATTACHMENTS_SECTION_RE.sub("", summary or "").strip()]
    if attachments:
        sections.append("## Attachments\n" + format_attachment_lines(attachments))
    if saved:
        paths = sorted(set(map(path_in, saved)))
        sections.append("## Saved outputs\n" + "\n".join(f"- {path}" for path in paths))
    return "\n\n".join(filter(None, sections))


def is_answer(record):
    """Whether `record` is a reply with no calls: an answer."""
    return entries.has(record.entry, "assistant_reply") and not any(
        replay.calls(record))


def asked(instructions):
    """The askers' words for the handoff's instructions, each marked with
    whose they are (`instructions`: {"user" or "zero": their words}); "" for
    none. They take room the headroom keeps for a reply (room.py), which
    the handoff call doesn't write: its own reply is the handoff."""
    return "".join(
        f"\n{ASKERS[whose]} requested this focus:\n{replay.quoted(words)}"
        for whose, words in (instructions or {}).items() if (words or "").strip()
    )


class CompactionFailed(Exception):
    """No handoff came back; the context is left as it was."""


class NothingToCompact(CompactionFailed):
    """Nothing older than the newest step: a compaction can't make room."""


def leaves_room_for_steps(records, at, after, limits, **model_limits):
    """Whether a context of `after` tokens leaves room below the line `at`,
    past the headroom, for CLEARED_ENOUGH_STEPS steps at the pace `records`
    show (room.tokens_a_step); with no pace counted yet, any room."""
    left = room.input_room(at, instruction_tokens(), limits, **model_limits) - after
    return left >= CLEARED_ENOUGH_STEPS * (room.tokens_a_step(records) or 0)


def _close_call(pending, target):
    if pending.pop(target, None) is None:
        for entry_id, call_id in tuple(pending.items()):
            if call_id == target:
                del pending[entry_id]


def cut_points(body):
    """Where the kept steps may start: at a user message, or at a reply;
    never between a call and its result, nor between a message and the
    answer that ends its turn (the handoff would take the message for one
    still open)."""
    points = []
    before_input = False
    pending = {}
    for i, record in enumerate(body):
        entry = record.entry
        is_note = (entries.has(entry, "note") and not entry.get("record_type")
                   or entries.has(entry, "switch") and entry.get("kind") == "switch")
        if is_note and room.changes_model(entry):
            # Routing notes belong to the step the incoming model will finish.
            continue
        # A deferred result belongs to an earlier turn and leaves the current input intact.
        moved = entries.has(entry, "tool_result") and entries.linked_to(entry, replay.RECONCILES)
        visible = not moved and bool(replay.model_entries(record))
        is_input = visible and (timeline.is_turn_input(entry) or is_note)
        if not pending and is_input:
            points.append(i)
        elif entries.has(entry, "assistant_reply"):
            calls = tuple(replay.calls(record))
            if not pending and (calls or not before_input):
                points.append(i)
            for call in calls:
                call_id = entries.call_id(call)
                pending[call.id or call_id] = call_id
        for result in timeline.result_entries(entry):
            _close_call(pending, entries.linked_to(result, "answers"))
        if entries.has(entry, "turn_end"):
            for call in entry.get("unresolved_calls") or ():
                _close_call(pending, call["call"])
        if visible:
            before_input = is_input
    return points


def kept_from(body, budget, tokens=room.tokens, *, by_id=None, reconciled=None):
    """The index in `body` where the kept steps start: as far back as fits in
    `budget` tokens (`tokens`: text's tokens), but never before the second
    cut point (something must be left to hand off) nor after the newest
    one."""
    points = cut_points(body)
    if len(points) < 2:
        return None
    available = by_id or {}
    sizes = [
        sum(room.entry_tokens(available.get(entry.id, entry), tokens)
            for entry, _ in replay.context_entries(record, reconciled))
        for record in body
    ]
    chosen = points[-1]
    for point in reversed(points[1:]):
        if sum(sizes[point:]) > budget:
            break
        chosen = point
    return chosen


def tool_name(entry):
    return entry.get("tool") or "tool"


def save_outputs(body, upto, folder, cleared, tokens=room.tokens, *, reconciled=None):
    """The outputs already cleared, and each one before `upto` in `body` big
    enough to clear (`tokens`: text's tokens) or carrying stale inline media,
    saved whole: {seq: line}. An output its tool never clears (a skill's
    instructions) stays."""
    lines = dict(cleared)
    for record in body[:upto]:
        for entry, saved_seq in replay.context_entries(record, reconciled):
            if saved_seq is None or not entries.has(entry, "tool_result"):
                continue
            # Results embedded in a turn end share that record's sequence number.
            if saved_seq == record.seq and not entries.has(record.entry, "tool_result"):
                continue
            seq = str(saved_seq)
            tool = tool_name(entry)
            if seq in lines or entry.get("keep_in_context"):
                continue
            result = entry.get("result") or ""
            cost = tokens(result)
            if cost > CLEAR_FROM_TOKENS:
                path = entry.get("saved_path") or results.save(folder, f"{seq}-{tool}.txt", result)
                lines[seq] = CLEARED.format(tokens=cost, path=path)
            elif room.entry_has_inline_media(entry):
                lines[seq] = f"{result}\n{CLEARED_MEDIA}" if result else CLEARED_MEDIA
    return lines


def has_saved_file(line):
    """Whether a cleared line names a saved output file on disk."""
    return (line.startswith("[Output cleared from view: ") and line.endswith(".]")
            and " saved whole in " in line)


def path_in(line):
    """The file a cleared output's line names (CLEARED: its path, then ".]",
    cut once, so a path ending in a dot or a bracket keeps it)."""
    return line.split(" saved whole in ", 1)[-1].removesuffix(".]")


def has_conversation(records):
    """Whether a branch has at least one turn input to compact."""
    return any(attribution.is_turn_input(r.entry) for r in records)


def write_compaction(session, *, reason, summary, kept_from, tokens_before=None,
                     line=None, cleared=None, tokens_after=None, handoff_at=None,
                     handoff_call=None, saved=None, cleared_only=False,
                     fresh=False, occasion=None, instructions=None,
                     attachments=None, carried=(), system_text=None):
    """Append a native compaction handoff entry and refresh the session view."""
    if system_text is None:
        system_text = session.system_text()
    fields = {
        "reason": reason, "tokens_before": tokens_before, "line": line,
        "kept_from": kept_from, "cleared": cleared,
        "tokens_after": tokens_after, "handoff_at": handoff_at,
        "handoff_call": handoff_call, "saved": saved,
        "cleared_only": cleared_only or None, "fresh": fresh or None,
        "occasion": occasion, "instructions": instructions or None,
        "attachments": attachments or None,
        **session.marked(),
    }
    fields = {k: v for k, v in fields.items() if v is not None}
    children = [entries.make("system_prompt", fields={"text": system_text})]
    if summary:
        children.append(entries.make("text", origin="model", fields={"text": summary}))
    else:
        fields["summary"] = None
    children.extend(carried)
    entry = entries.make(
        "compaction_handoff", id=uuid4().hex, origin="system",
        fields=fields, entries=tuple(children),
    )
    entry = attribution.logged_interaction(entry, session.log.path.stem)
    record = session.write(entry)
    session.restore_entries(session.log.branch())
    return record


def fit_carried(session, carried, base_tokens, tail, tokens):
    """Reserve room for mandatory declarative carry first; abort if mandatory cannot fit."""
    if not carried or not room.has_input_bound(session.model):
        return carried
    mandatory = tuple(entry for entry in carried if entry.get("declarative") is True)
    optional = tuple(entry for entry in carried if entry.get("declarative") is not True)
    # The request can send lightweight references for inline media.
    tail_tokens = sum(room.entry_tokens(entry, tokens, include_media=False) for entry in tail)
    if mandatory:
        mandatory_tokens = sum(
            room.entry_tokens(entry, tokens, include_media=False) for entry in mandatory
        )
        try:
            room.bound_output(
                session.model,
                base_tokens + tail_tokens + mandatory_tokens,
                operation="The compacted context",
            )
        except room.ModelLimitExceeded as error:
            raise CompactionFailed(
                f"Pinned declarative skills do not fit in the compacted context: {error}"
            ) from None
    if optional:
        all_tokens = sum(
            room.entry_tokens(entry, tokens, include_media=False)
            for entry in (*mandatory, *optional)
        )
        try:
            room.bound_output(
                session.model,
                base_tokens + tail_tokens + all_tokens,
                operation="The compacted context",
            )
        except room.ModelLimitExceeded:
            return mandatory
    return carried


def branch_reconciled_results(session, records):
    """Find deferred results, including ones saved on a branch left behind."""
    logged = session.log.records() if records and records[-1].seq > len(records) else None
    return replay.reconciled_results(records, logged_records=logged)


def compact(session, reason, at, folder, check=None, tokens=room.tokens, *,
            limits, instructions=None, clear_outputs=False):
    """Make room in `session`'s context under the line `at`; the compaction
    record. `reason`: "line", "zero", "user" or "refused"; `tokens`: text's
    tokens (the server's count where there is one); `limits`: the session's,
    for the handoff's room; `instructions`: the askers' words on what the
    handoff keeps ({"user" or "zero": their words}). One the user or ZERO
    asks for keeps the newest step and hands off unless only clearing outputs. Raises
    CompactionFailed when no handoff comes back, NothingToCompact when there
    is nothing to hand off."""
    records = session.log.branch()
    conversation = session.entries
    model_caps = getattr(session.model, "capabilities", None)
    before = room.measure(
        records, conversation, session.tool_schemas(), tokens,
        capabilities=model_caps,
    )
    reconciled = branch_reconciled_results(session, records)
    body = replay.in_context(records, reconciled=reconciled)
    previous_record = replay.latest_context_boundary(records)
    previous = previous_record.entry if previous_record is not None else None
    cleared = dict(previous.get("cleared") or {}) if previous else {}
    summary = (replay.boundary_summary(previous) or None) if previous else None
    active_attachments = collect_active_attachments(previous, body, reconciled=reconciled)
    asked_for = reason in ASKERS
    by_id = {entry.id: entry for entry in conversation}
    start = kept_from(body, 0 if asked_for else int(at * TAIL_SHARE), tokens,
                      by_id=by_id, reconciled=reconciled)
    if start is None:
        raise NothingToCompact("nothing older than the newest step to hand off")
    view = [
        (record, entry_seq, by_id[entry.id])
        for record in body for entry, entry_seq in replay.context_entries(record, reconciled)
    ]
    schemas = session.tool_schemas()
    if room.has_input_bound(session.model):
        newest_from = body[cut_points(body)[-1]].seq
        newest_entries = (conversation[0], *(
            entry for record, _, entry in view if record.seq >= newest_from
        ))
        # Inline media is withholdable on the next request; only irreducible
        # text and compact references exceeding the bound should fail.
        size = room.measure(
            (), newest_entries, schemas, tokens, include_media=False,
        )
        room.bound_output(session.model, size.tokens, operation="The newest step")
    caps = room.model_limits(session.model)
    instructions = {whose: words.strip() for whose, words in
                    (instructions or {}).items() if (words or "").strip()}
    fields = {"reason": reason, "tokens_before": before.tokens, "line": at}
    if instructions:
        fields["instructions"] = instructions
    # Clearing first: the older outputs saved whole, lines in their place
    lines = save_outputs(body, start, folder, cleared, tokens, reconciled=reconciled)
    kept = previous.get("kept_from") if previous else body[0].seq
    # At the line, enough when it cleared something and leaves room for the
    # next steps; a clearing of nothing that looks enough means the estimate
    # is off from the server's count, which the handoff trusts
    saved_files = saved_outputs(previous, lines, body, reconciled)
    schema_size = room.schema_tokens(schemas, tokens)
    cleared_some = len(lines) > len(cleared)
    if clear_outputs and not cleared_some:
        raise NothingToCompact("older outputs already fit or were saved")
    if clear_outputs or (reason == "line" and cleared_some):
        system_text = session.system_text()
        after = tokens(system_text) + schema_size
        if summary:
            summary = with_references(summary, active_attachments, saved_files)
            after += tokens(summary)
        for _, entry_seq, entry in view:
            if str(entry_seq) in lines:
                entry = replay.with_result(entry, lines[str(entry_seq)])
            after += room.entry_tokens(entry, tokens, capabilities=model_caps)
        carried = session.hooks.collect_entries(
            "compaction_carry", session, previous, (), body, lines, None,
        )
        after += sum(room.entry_tokens(child, tokens, capabilities=model_caps) for child in carried)
        if clear_outputs or leaves_room_for_steps(records, at, after, limits, **caps):
            if summary:
                fields["handoff_at"] = previous.get("handoff_at") or previous.created_at
            return write_compaction(
                session, **fields, summary=summary, kept_from=kept, cleared=lines,
                tokens_after=after, saved=saved_files, cleared_only=True, carried=carried, system_text=system_text,
                attachments=active_attachments or None,
            )
    # Then a handoff: the conversation before the kept steps, as last sent
    offset = len(conversation) - len(view)
    first = body[start].seq
    replaced_records, kept_records = body[:start], body[start:]
    # The kept steps' outputs cleared before stay cleared.
    still, tail = {}, []
    for record, entry_seq, entry in view:
        if record.seq < first:
            continue
        if str(entry_seq) in lines:
            line = still[str(entry_seq)] = lines[str(entry_seq)]
            entry = replay.with_result(entry, line)
        tail.append(entry)
    candidates = session.hooks.collect_items(
        "compaction_carry_candidates", session, previous, replaced_records, kept_records, still,
    )
    earlier = [(entry_seq, entry) for record, entry_seq, entry in view if record.seq < first]
    ask = handoff_instructions(
        reason, carry=carry_instructions(candidates),
        asked=asked(instructions), keeps_answer=is_answer(body[start]))
    request = handoff_request(session, ask)
    prefix = conversation[:offset]
    handoff_entries = prefix + tuple(entry for _, entry in earlier) + (request,)
    cap = room.handoff_room(at, limits, caps["output_limit"])
    h_schemas = session.tool_schemas()
    prepared = _prepare_handoff(session, handoff_entries, h_schemas, tokens, cap)
    try:
        cap = handoff_output(
            session, handoff_entries, h_schemas, tokens, cap, prepared=prepared,
        )
    except room.ModelLimitExceeded:
        if not any(str(entry_seq) in lines for entry_seq, _ in earlier):
            raise
        # The original tool results remain in the log and the saved files.
        reduced = tuple(replay.with_result(entry, lines[str(entry_seq)])
                        if str(entry_seq) in lines else entry
                        for entry_seq, entry in earlier)
        handoff_entries = (*prefix, *reduced, request)
        prepared = _prepare_handoff(
            session, handoff_entries, h_schemas, tokens, cap,
        )
        cap = handoff_output(
            session, handoff_entries, h_schemas, tokens, cap, prepared=prepared,
        )
    t0 = time.monotonic()
    reply = handoff_call(session, handoff_entries, cap, check, prepared=prepared)
    summary = (reply.content or "").strip()
    if not summary:
        raise CompactionFailed("the handoff call came back empty")
    if candidates:
        summary, selected = extract_selected_carry(summary, (item.name for item in candidates))
    else:
        selected = ()
    summary = with_references(summary, active_attachments, saved_files)
    fields["handoff_call"] = {
        "prompt_tokens": reply.prompt_tokens, "cached_tokens": reply.cached_tokens,
        "completion_tokens": reply.completion_tokens,
        "seconds": round(time.monotonic() - t0, 1),
    }
    carried = session.hooks.collect_entries(
        "compaction_carry", session, previous, replaced_records, kept_records, still, selected,
    )
    system_text = session.system_text()
    after = tokens(system_text) + tokens(summary) + schema_size
    carried = fit_carried(session, carried, after, tail, tokens)
    after += sum(room.entry_tokens(entry, tokens, capabilities=model_caps)
                 for entry in (*tail, *carried))
    return write_compaction(
        session, **fields, summary=summary, kept_from=first, cleared=still,
        saved=saved_files, tokens_after=after, carried=carried, system_text=system_text,
        attachments=active_attachments or None,
    )


def fresh_instructions(carry=""):
    return PROMPTS.notice(
        "handoff", occasion=PROMPTS.text("occasion_fresh"),
        replaced=PROMPTS.text("fresh_context"),
        answered="", carry=carry, asked="",
    )


def fresh(session, handoff, at, tokens=room.tokens, check=None, *, limits,
          reason, occasion=None, selected_carry=None):
    """A compaction that keeps nothing but the system message and `handoff`
    from the caller. With none, the model
    writes one from the whole conversation, as a compaction's, within the
    handoff's room (`limits`, the session's). `reason`: who asked;
    `occasion`: what happened, in the asker's words. The log keeps
    everything. Raises CompactionFailed when no handoff comes back."""
    records = session.log.branch()
    conversation = session.entries
    reconciled = branch_reconciled_results(session, records)
    body = replay.in_context(records, reconciled=reconciled)
    previous_record = replay.latest_context_boundary(records)
    previous = previous_record.entry if previous_record is not None else None
    active_attachments = collect_active_attachments(previous, body, reconciled=reconciled)
    model_caps = getattr(session.model, "capabilities", None)
    before = room.measure(
        records, conversation, session.tool_schemas(), tokens,
        capabilities=model_caps,
    )
    fields = {"reason": reason, "tokens_before": before.tokens, "line": at,
              "fresh": True, "occasion": occasion}
    selected = tuple(selected_carry or ())
    if not (handoff or "").strip():
        candidates = session.hooks.collect_items(
            "compaction_carry_candidates", session, previous, body, (), {},
        )
        request = fresh_instructions(carry=carry_instructions(candidates))
        handoff_entries = (*conversation, handoff_request(session, request))
        caps = room.model_limits(session.model)
        cap = room.handoff_room(at, limits, caps["output_limit"])
        h_schemas = session.tool_schemas()
        prepared = _prepare_handoff(
            session, handoff_entries, h_schemas, tokens, cap,
        )
        cap = handoff_output(
            session, handoff_entries, h_schemas, tokens, cap, prepared=prepared,
        )
        t0 = time.monotonic()
        reply = handoff_call(
            session, handoff_entries, cap, check, prepared=prepared,
        )
        handoff = (reply.content or "").strip()
        if not handoff:
            raise CompactionFailed("the handoff call came back empty")
        if candidates:
            handoff, selected = extract_selected_carry(handoff, (item.name for item in candidates))
        else:
            selected = ()
        fields["handoff_call"] = {
            "prompt_tokens": reply.prompt_tokens,
            "cached_tokens": reply.cached_tokens,
            "completion_tokens": reply.completion_tokens,
            "seconds": round(time.monotonic() - t0, 1),
        }
    cleared = previous.get("cleared") or {} if previous else {}
    saved = saved_outputs(previous, cleared, body, reconciled)
    handoff = with_references(handoff.strip(), active_attachments, saved)
    carried = session.hooks.collect_entries(
        "compaction_carry", session, previous, body, (), {}, selected,
    )
    system_text = session.system_text()
    after = tokens(system_text) + tokens(handoff)
    after += room.schema_tokens(session.tool_schemas, tokens)
    carried = fit_carried(session, carried, after, (), tokens)
    after += sum(room.entry_tokens(child, tokens, capabilities=model_caps) for child in carried)
    # Nothing before the compaction stays: the context starts at its own
    # record, the next one appended
    return write_compaction(
        session, **fields, summary=handoff, kept_from=records[-1].seq + 1,
        cleared={}, saved=saved, tokens_after=after, carried=carried, system_text=system_text,
        attachments=active_attachments or None,
    )


def handoff_request(session, text):
    return entries.root("note", "system", text=text)


def _prepare_handoff(session, messages, schemas, tokens, cap):
    """Bound inline media inside a compaction handoff call to its input room."""
    prepare = getattr(session.model, "prepare_request", None)
    if prepare is None or not room.has_attachments(messages):
        return None
    server = getattr(session.model, "server", None)
    window = (
        getattr(server, "request_context_window", None)
        or getattr(server, "context_window", None)
    )
    max_in = getattr(server, "max_input_tokens", None)
    budgets = []
    if window is not None:
        budgets.append(max(window - (cap or 0), 0))
    if max_in is not None:
        budgets.append(max_in)
    total_budget = min(budgets) if budgets else None
    text_size = room.measure((), messages, schemas, tokens, include_media=False)
    media_budget = (
        max(total_budget - text_size.tokens, 0)
        if total_budget is not None else None
    )
    return prepare(
        messages, schemas, max_output_tokens=cap, tool_choice="none",
        media_budget=media_budget, total_budget=total_budget,
    )


def handoff_output(session, messages, schemas, tokens, cap, *, prepared=None):
    """The cap on the handoff's reply after checking its complete input."""
    if not room.has_input_bound(session.model):
        return cap
    size = room.measure((), messages, schemas, tokens, prepared=prepared)
    return room.bound_output(session.model, size.tokens, cap,
                             operation="The compaction handoff")


def handoff_call(session, messages, cap, check=None, *, prepared=None):
    """The handoff from the session's own model, with a cap where supported.
    The tool schemas stay attached with `tool_choice="none"` so the prompt
    prefix remains cached; any tool calls returned anyway are rejected without
    executing or retrying without tools."""
    schemas = session.tool_schemas()
    extra = {"prepared": prepared} if prepared is not None else {}
    reply = session.model.call(
        messages, schemas, check=check, max_output_tokens=cap,
        tool_choice="none", **extra,
    )
    if reply.tool_calls:
        raise CompactionFailed(
            "the handoff call returned tool calls despite tool_choice='none'"
        )
    return reply
