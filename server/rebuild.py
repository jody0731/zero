"""The rows a session's log says (design rule 9: the log is the truth, and
the database beside it is rebuilt from it).

What the log holds of the kernel's rows: the session's state and its newest
turn's end, its asks, and the status of each inbox message the log names.
The inbox itself, what was sent and hasn't happened yet, and what the user
set (a title, an archive, what they have seen, a switch for the next turn)
are the database's own. Each server service declares its share
(`Service.rebuild`). A session's row keeps the newest record its rows are in
step with (`log_seq`); at start, only the sessions whose log is ahead of
that are rebuilt (server/runtime.py), each in one transaction
(Store.rebuild).
"""

import json
from dataclasses import dataclass, field
from datetime import datetime
from uuid import uuid4

import paths
import settings
from core import asking, attribution, entries, replay, replies, timeline

# A turn's outcomes that leave its session failed
FAILED = ("crashed", "cut_off", "failed", "quota_exhausted")
# What a session's row holds that its log's header carries, under "row"
# (7.5.2), so a log with no row is listed again from it; what it runs with
# (model, mode, workspace) the log already says
HEADER_ROW_FIELDS = ("title", "source", "parent", "started_by", "created_at", "confinement")
# Who a log from before 7.5.2 is listed as from, with no row in its header
# and no message of the user's (its title is then its id)
ADOPTED_SOURCE = "found"


def header_row(row):
    """What of a session's row its log's header carries."""
    fields = {name: row[name] for name in HEADER_ROW_FIELDS if row.get(name) is not None}
    for json_field in ("commissioned_by", "pins"):
        raw = row.get(json_field)
        if raw is None:
            continue
        if isinstance(raw, attribution.Actor):
            fields[json_field] = raw.to_dict()
        elif isinstance(raw, str):
            try:
                parsed = json.loads(raw)
            except ValueError:
                parsed = None
            if parsed is not None:
                fields[json_field] = parsed
        elif isinstance(raw, dict):
            fields[json_field] = entries.thaw(raw)
    if row.get("forked_from") == "{}":
        fields["forked_from"] = {}
    elif row.get("forked_from") and row.get("switch"):
        fields["switch"] = json.loads(row["switch"])
    return fields


def check_modes(records):
    """Refuse logs with retired permissions before they can supply a turn's history."""
    for record in records:
        entry = record.entry
        if entries.has(entry, "header") or timeline.is_switch(record):
            row = entry.get("row") or {}
            fields = (entry, row, row.get("switch") or {},
                      *((entry.get(key) or {}) for key in ("settings", "from", "to")))
            if any(values.get("network") not in (None, "off", "on")
                   or values.get("mode") in settings.RETIRED_MODES
                   or values.get("runs_as") in settings.RETIRED_MODES for values in fields):
                raise timeline.OldLog(timeline.LOG_FORMAT)


def merge_fork_metadata(saved, header_fork):
    """Return an enriched copy of `saved` when `header_fork` fills missing ancestry or IDs."""
    if not isinstance(saved, dict) or not isinstance(header_fork, dict):
        return None
    if saved.get("session") != header_fork.get("session"):
        return None
    saved_ids = dict(saved.get("ancestor_cutoff_ids") or {})
    saved_cutoffs = dict(saved.get("ancestor_cutoffs") or {})
    saved_ancestors = list(saved.get("ancestors") or ())
    changed = False
    header_ids = header_fork.get("ancestor_cutoff_ids")
    if isinstance(header_ids, dict):
        for ancestor, entry_id in header_ids.items():
            if entries.nonempty(entry_id) and not entries.nonempty(saved_ids.get(ancestor)):
                saved_ids[ancestor] = entry_id
                changed = True
    header_cutoffs = header_fork.get("ancestor_cutoffs")
    if isinstance(header_cutoffs, dict):
        for ancestor, seq in header_cutoffs.items():
            if ancestor not in saved_cutoffs:
                saved_cutoffs[ancestor] = seq
                changed = True
    header_ancestors = header_fork.get("ancestors")
    if isinstance(header_ancestors, (list, tuple)):
        for ancestor in header_ancestors:
            if entries.nonempty(ancestor) and ancestor not in saved_ancestors:
                saved_ancestors.append(ancestor)
                changed = True
    if not changed:
        return None
    enriched = {**saved}
    if saved_ids:
        enriched["ancestor_cutoff_ids"] = saved_ids
    if saved_cutoffs:
        enriched["ancestor_cutoffs"] = saved_cutoffs
    if saved_ancestors:
        enriched["ancestors"] = saved_ancestors
    return enriched


def adopted_row(sid, records, title):
    """The row of session `sid`, whose log has none (design rule 9), from
    its records in the current format: its header's row, else (a log from
    before 7.5.2) its first message's words and sender, `title(text)` its
    title (its id, with no message); what it runs with as the log says.
    None for a log with no header, not a session's."""
    if not records or not entries.has(records[0].entry, "header"):
        return None
    header = records[0].entry
    row = dict(header.get("row") or {})
    if "commissioned_by" in row and row["commissioned_by"] is not None:
        row["commissioned_by"] = entries.thaw(row["commissioned_by"])
    if "pins" in row and row["pins"] is not None:
        row["pins"] = entries.thaw(row["pins"])
    switch = row.pop("switch", {})
    if "title" not in row or "source" not in row:
        first = next((r.entry for r in records if attribution.is_turn_input(r.entry)
                      and not r.entry.get("steer")), None)
        text = attribution.delivered_text(first).strip() if first else ""
        if not text and first is not None:
            att = next(
                (c for c in first.entries or () if entries.has(c, "attachment")),
                None,
            )
            if att is not None:
                text = (att.get("name") or "").strip()
        source = first.get("source") if first else None
        row.setdefault("title", title(text) if text else sid)
        row.setdefault("source", source or ADOPTED_SOURCE)
    forked = header.get("forked_from") or {}
    if forked:
        row.setdefault("parent", forked.get("session"))
        row.setdefault("started_by", forked.get("started_by"))
        row["forked_from"] = entries.thaw(forked)
    settings = header.get("settings") or {}
    now = timeline.running_with(records)
    if forked and switch and not any(timeline.is_switch(record) for record in records
                                    if record.seq > attribution.copied_through(records[0])):
        now.update(switch)
        row["switch"] = json.dumps(entries.thaw(switch))
    row["model"] = now.get("model") or header.get("model")
    row["mode"] = now.get("mode") or header.get("mode") or settings.get("mode")
    row["workspace"] = (now.get("workspace") or settings.get("workspace") or paths.default_workspace())
    if confinement := now.get("confinement"):
        row["confinement"] = confinement
    row["network"] = now.get("network") or ("off" if row.get("confinement") else "on")
    row.setdefault("created_at", timestamp(records[0].time))
    row["updated_at"] = timestamp(records[-1].time)
    return row


@dataclass
class KernelRows:
    # idle, running, waiting or failed, as the log's last turn left it
    state: str = "idle"
    # The newest turn_end's seq, and the newest record's
    end_seq: int = 0
    log_seq: int = 0
    # The original message that owns the current unfinished turn.
    open_turn: timeline.LogRecord | None = None
    # Every ask the log holds, as the asks table keeps it
    asks: list = field(default_factory=list)
    # Each inbox message the log names: id → delivered or done
    inbox: dict = field(default_factory=dict)
    # Caller-scoped inbox statuses: (owner_key, id) → delivered or done
    inbox_scoped: dict = field(default_factory=dict)


def labels_of(ask):
    """An `ask` record's answers with their words, as the asks table keeps
    them (JSON)."""
    entry = ask.entry
    if entry.get("kind") not in (None, "permission"):
        return json.dumps(entries.thaw(entry.get("choice_labels")))
    notes = entry.get("notes") or {}
    labels = asking.choice_labels(entry.get("choices") or asking.PLAIN_CHOICES,
                                  notes.get("offer_text"))
    return json.dumps(labels)


def timestamp(iso):
    return datetime.fromisoformat(iso).timestamp() if iso else None


def turn_end_fields(pending, outcome, *, recorded_at=None):
    """End fields for a committed turn, reconstructed from its saved records."""
    recorded_at = recorded_at or pending[-1].time
    seconds, waited = timeline.turn_times(pending, end_at=recorded_at)
    end = {
        "inbox": pending[0].entry.get("inbox"), "outcome": outcome,
        "time": recorded_at, "seconds": round(seconds, 1),
        "agent_seconds": round(max(seconds - waited, 0.0), 1),
        "wait_seconds": round(waited, 1),
    }
    answer = timeline.final_answer(pending)
    if answer is None:
        answer = timeline.ended_fresh(pending)
    if answer is not None:
        end["answer"] = answer
        reply = next((r.entry.get("reply") for r in reversed(pending)
                      if entries.has(r.entry, "assistant_reply")), None)
        if outcome == "answered" and (schema := replies.schema_of(pending)) is not None:
            data, problem = replies.parse(answer, schema)
            if problem:
                end.pop("answer")
                end.update(outcome="failed", error="reply_invalid", detail=problem)
            else:
                end["reply"] = {"data": data}
        elif reply is not None:
            end["reply"] = reply
    if outcome == "blocked_on_approval":
        pending_ask = timeline.blocked_pending_ask(pending)
        if pending_ask is not None:
            end["pending_ask"] = pending_ask
    return end


def unfinished_call_results(pending, recorded_at):
    """Carry a terminal decision and the closed calls in the same durable record."""
    return tuple(
        entries.make(
            "tool_result", id=uuid4().hex, origin="tool", created_at=recorded_at,
            links=(entries.Link("answers", fields["call"]),), fields=fields,
        )
        for fields in timeline.closing_results(pending, replay.UNKNOWN, "unknown")
    )


def terminal_turn(records):
    """The latest turn's local settlement and the settings it used."""
    branch = timeline.branch(records)
    inherited = attribution.copied_through(branch[0] if branch else None)
    end = outcome = None
    pending = timeline.unfinished_turn([r for r in branch if r.seq > inherited])
    if not pending and (index := next(
        (index for index in range(len(branch) - 1, -1, -1)
         if branch[index].seq > inherited and entries.has(branch[index].entry, "turn_end")), None,
    )) is not None:
        end = branch[index]
        outcome = end.entry.get("outcome")
        recovered = (end.entry.get("disposition") == timeline.AUTHORIZATION_DENIED
                     or entries.linked_to(end.entry, timeline.LOG_REPAIR) is not None)
        if not recovered and outcome in (None, "answered", "waiting"):
            return None
        branch = branch[:index]
        pending = timeline.unfinished_turn([r for r in branch if r.seq > inherited])
    if end is not None and pending and end.entry.get("inbox") not in (
        None, pending[0].entry.get("inbox"),
    ):
        pending = ()
    if end is not None and recovered:
        return pending, end, outcome, timeline.settings_now(branch)
    stop = timeline.recorded_stop(pending) if outcome in (None, "failed", "quota_exhausted") else None
    if stop is None:
        if end is None:
            return None
        return pending, end, outcome, timeline.settings_now(branch)
    outcome = ("quota_exhausted" if timeline.is_consent_quota(stop.entry)
               else "blocked_on_approval" if timeline.is_blocked_approval_stop(stop.entry)
               else timeline.compaction_stop_outcome(stop.entry))
    return pending, stop, outcome, timeline.settings_now(branch)


def state_of(records):
    """What the branch's last turn left the session: waiting on an ask,
    running (cut off), failed, or idle."""
    pending = timeline.unfinished_turn(records)
    if pending:
        ask = timeline.parked_ask(pending, current_turn=True)
        return "waiting" if ask is not None else "running"
    end = next((r.entry for r in reversed(records)
                if entries.has(r.entry, "turn_end") or entries.has(r.entry, "history_end")),
               None)
    return "failed" if end and end.get("outcome") in FAILED else "idle"


def turn_openings(records):
    """Pair ends (including a second crash repair) with their own input.

    An interruption can record the stopper, even on a second repair.
    Standalone refusals and lost openings record the submitter on the end.
    """
    by_inbox = {}
    current = None
    for record in records:
        entry = record.entry
        inbox = entry.get("inbox")
        if attribution.is_turn_input(entry) and not entry.get("steer"):
            by_inbox[inbox] = current = record
        if entries.has(entry, "turn_end"):
            opening = by_inbox.get(inbox) if inbox is not None else current
            if opening is not current:
                # A refused request or a lost opening has its own submitter.
                # Repeated repairs without one still belong to the prior input.
                outcome = entry.get("outcome")
                if outcome == "failed" or (outcome == "crashed" and entry.get("actor") is not None):
                    opening = None
            yield opening
            if opening is current:
                current = None
        else:
            yield current


def kernel_rows(records):
    """The kernel's rows from a session's whole log (every branch: a turn a
    rewind left behind still happened), in the current format."""
    rows = KernelRows()
    if not records:
        return rows
    branch = timeline.branch(records)
    inherited = attribution.copied_through(records[0])
    owned = [record for record in branch if record.seq > inherited]
    rows.state = state_of(owned)
    rows.end_seq = next((r.seq for r in reversed(owned)
                         if entries.has(r.entry, "turn_end") or entries.has(r.entry, "history_end")), 0)
    rows.log_seq = records[-1].seq
    pending = timeline.unfinished_turn(owned)
    parked = timeline.parked_ask(pending, current_turn=True)
    answers, cancellations, ends, asks = {}, {}, {}, []
    begun, done = [], set()
    begun_scoped, done_scoped = [], set()
    if pending and pending[0].entry.get("inbox"):
        rows.open_turn = pending[0]
    local = [record for record in records if record.seq > inherited]
    for record, turn in zip(local, turn_openings(local)):
        entry = record.entry
        inbox = entry.get("inbox")
        if attribution.is_turn_input(entry):
            scope = attribution.entry_owner_key(entry)
            if not entry.get("steer"):
                if inbox is not None:
                    begun.append(inbox)
                    begun_scoped.append((scope, inbox))
            elif inbox is not None:
                done.add(inbox)
                done_scoped.add((scope, inbox))
        elif entries.has(entry, "turn_end"):
            turn_owner = attribution.entry_owner_key(turn.entry if turn else entry)
            if inbox is not None:
                done.add(inbox)
                done_scoped.add((turn_owner, inbox))
            if turn is not None and inbox in (None, turn.entry.get("inbox")):
                ends[turn.seq] = record
        elif entries.has(entry, "answer"):
            answers.setdefault(entries.linked_to(entry, "answers"), record)
            if inbox is not None:
                done.add(inbox)
                done_scoped.add((attribution.entry_owner_key(entry), inbox))
        elif entries.has(entry, "ask"):
            asks.append((record, turn, attribution.entry_owner_key(turn.entry) if turn else ""))
        elif cancelled := entries.linked_to(entry, timeline.CANCELS_ASK):
            cancellations[cancelled] = record
    for ask, turn, ask_turn_owner in asks:
        owner = turn.entry.get("inbox") if turn is not None else None
        end = ends.get(turn.seq) if turn is not None else None
        rows.asks.append(ask_row(
            ask, owner, answers.get(ask.entry.id), parked, cancellations.get(ask.entry.id, end),
            turn_owner=ask_turn_owner,
        ))
    rows.inbox = {id: "delivered" for id in begun}
    rows.inbox.update({id: "done" for id in done})
    rows.inbox_scoped = {key: "delivered" for key in begun_scoped}
    rows.inbox_scoped.update({key: "done" for key in done_scoped})
    return rows


def ask_row(ask, turn, answer, parked, end=None, *, turn_owner=""):
    """An `ask` record as the asks table keeps it: closed by its answer; open
    while its turn waits on it; else cancelled (its turn ended without
    one)."""
    entry = ask.entry
    answered = answer.entry if answer is not None else None
    if answered is not None and timeline.is_consent_quota(answered):
        status = "cancelled"
    elif answered is not None:
        status = ("answered" if entry.get("kind") not in (None, "permission") else
                  "approved" if answered.get("yes") else "cancelled")
    elif parked is not None and parked.entry.id == entry.id:
        status = "open"
    else:
        status = "cancelled"
    closed = answer or (end if status == "cancelled" else None)
    return {
        "id": entry.id, "call": entries.linked_to(entry, "asks_about") or "",
        "turn": turn or entry.get("turn_id") or "", "turn_owner": turn_owner or "",
        "tool": entry.get("tool") or "",
        "command": str(entry.get("command", "")), "why": entry.get("why") or "",
        "reason": entry.get("reason") or "", "about": entry.get("about"),
        "status": status, "created_at": timestamp(ask.time) or 0.0,
        "closed_at": timestamp(closed.time) if closed else None,
        "reply": answered.get("inbox") if answered else None,
        "source": answered.get("source") if answered else None,
        "choice_labels": labels_of(ask),
        "kind": entry.get("kind", "permission"),
        "storage_notice": entry.get("storage_notice"),
        "requires_user": attribution.requires_user(entry),
    }
