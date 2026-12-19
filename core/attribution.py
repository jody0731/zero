"""The sender, action and target of a message, ask, reply or notice."""

import re
from collections.abc import Mapping
from dataclasses import dataclass, replace

from core import entries
from core.entries import Entry

# Components declare these senders at assembly time.
NOTICES = {}

ACTOR_KINDS = ("user", "caller", "workscheme")
MAX_ACTOR_LABEL_CHARS = 64
_CONTROL_OR_BRACKET = re.compile(r"[\x00-\x1f\x7f\[\]]+")


@dataclass(frozen=True, slots=True)
class Actor:
    """Server-derived identity of who sent an input or commissioned a session."""

    kind: str
    id: str
    label: str

    def to_dict(self):
        return {"kind": self.kind, "id": self.id, "label": self.label}


DEFAULT_USER_ACTOR = Actor("user", "user", "User")
UNKNOWN_CALLER_ACTOR = Actor("caller", "unknown", "Caller")


def sanitize_actor_label(label, *, kind="caller", fallback=None):
    """Normalize an actor display label and prevent non-user actors from forging [User]."""
    if fallback is None:
        fallback = {"user": "User", "workscheme": "Workscheme"}.get(kind, "Caller")
    raw = label if isinstance(label, str) else ""
    cleaned = " ".join(_CONTROL_OR_BRACKET.sub(" ", raw).split())
    if len(cleaned) > MAX_ACTOR_LABEL_CHARS:
        cleaned = cleaned[:MAX_ACTOR_LABEL_CHARS].rstrip()
    if not cleaned:
        cleaned = fallback
    if kind != "user" and cleaned.casefold() == "user":
        return "Caller (User)"
    return cleaned


def validate_actor(raw):
    """Validate and normalize an Actor instance or mapping."""
    if isinstance(raw, Actor):
        kind, actor_id, label = raw.kind, raw.id, raw.label
    elif isinstance(raw, Mapping):
        kind = raw.get("kind")
        actor_id = raw.get("id")
        label = raw.get("label")
    else:
        raise ValueError("actor must be an object with kind, id, and label")
    if not isinstance(kind, str) or kind not in ACTOR_KINDS:
        raise ValueError(f"unknown actor kind {kind!r}")
    if not isinstance(actor_id, str) or not actor_id.strip():
        raise ValueError("actor id must be a non-empty string")
    clean_id = _CONTROL_OR_BRACKET.sub("", actor_id).strip()[:128]
    if not clean_id:
        raise ValueError("actor id must be a non-empty string")
    if label is not None and not isinstance(label, str):
        raise ValueError("actor label must be a string")
    clean_label = sanitize_actor_label(label or clean_id, kind=kind)
    return Actor(kind=kind, id=clean_id, label=clean_label)


def is_user_actor(actor):
    """Fail-closed check: True only for a verified human user actor."""
    if isinstance(actor, Actor):
        return actor.kind == "user"
    if isinstance(actor, Mapping):
        return actor.get("kind") == "user"
    return False


def entry_owner_key(entry):
    """The inbox namespace of a submitting entry. All user clients share one."""
    actor = entry.get("actor")
    if not isinstance(actor, Mapping) or is_user_actor(actor):
        return ""
    return f"{actor.get('kind')}:{actor.get('id')}"


def actor_from_source(source):
    """Derive a canonical Actor from a transport source label."""
    if is_user_source(source):
        return DEFAULT_USER_ACTOR
    if source == "mcp":
        return Actor("caller", "mcp", "MCP")
    if isinstance(source, str) and source.strip():
        clean_id = _CONTROL_OR_BRACKET.sub("", source).strip()[:64] or "caller"
        return Actor("caller", clean_id, sanitize_actor_label(source, kind="caller"))
    return UNKNOWN_CALLER_ACTOR


def actor_of(entry):
    """Return the validated Actor recorded on an entry or mapping, if present."""
    raw = entry.get("actor")
    if raw is not None:
        try:
            return validate_actor(raw)
        except ValueError:
            return UNKNOWN_CALLER_ACTOR
    source = entry.get("source")
    if source is not None:
        return actor_from_source(source)
    return None


def speaker_tag(actor, *, multi_actor=False):
    """Factual speaker tag for model rendering in multi-actor timelines."""
    if actor is None:
        return None
    if actor.kind == "user":
        return "[User]" if multi_actor else None
    if actor.kind == "workscheme":
        return f"[Workscheme: {actor.label}]"
    return f"[Caller: {actor.label}]"


def add_notice_senders(senders):
    """Register what each notice's source means to the model."""
    for source, what in senders.items():
        if NOTICES.get(source, what) != what:
            raise ValueError(f"notice source {source!r} declared twice")
        NOTICES[source] = what


def is_user_source(source):
    """An unfamiliar sender has no approval authority."""
    return source in ("web", "cli", "user") or (
        isinstance(source, str) and re.fullmatch(r"terminal-[0-9]+", source) is not None
    )


def is_user_message(origin, source):
    """The words a human client sent as a user's message."""
    return origin == "user" and is_user_source(source)


def requires_user(ask):
    """Whether the saved question requires an answer from a human client."""
    notes = ask.get("notes") or {}
    rule = notes.get("rule")
    rule_requires = isinstance(rule, Mapping) and bool(rule.get("requires_user"))
    return bool(notes.get("requires_user") or rule_requires)


def is_notice(message):
    """Whether a delivered entry or an incoming message came from a notice sender."""
    return message.get("source") in NOTICES


def is_turn_input(entry):
    """The messages and notices delivered to a turn, including continuations."""
    return entries.has(entry, "user_message") or entries.has(entry, "notice")


def delivered_text(entry):
    """A delivered notice may carry the original text as quoted tool evidence."""
    if entries.has(entry, "notice"):
        evidence = next((child for child in entry.entries or ()
                         if child.origin == "tool"), None)
        if evidence is not None:
            return entries.text(evidence)
    return entries.text(entry)


def _interaction(entry, session):
    if entry.fields and "interaction" in entry.fields:
        return entry.get("interaction")
    target = {"session": session} if session else {}
    sender = entry.get("source") or "unknown"
    if is_turn_input(entry):
        if is_notice(entry):
            action = "notify"
            if reference := entry.get("reference"):
                target["reference"] = reference
        elif entry.get("continue"):
            action = "continue"
        elif entry.get("steer"):
            action = "steer"
            if turn := entry.get("turn_inbox"):
                target["turn"] = turn
        elif entry.get("queued"):
            action = "queue"
        else:
            action = "send"
    elif entries.has(entry, "answer"):
        action = "answer"
        if entry.get("decision") in ("approve", "decline"):
            action = entry.get("decision")
        elif entry.get("kind") in (None, "permission"):
            if entry.get("yes"):
                action = "approve"
            elif entry.get("choice") == "no":
                action = "decline"
        if ask := entries.linked_to(entry, "answers"):
            target["ask"] = ask
    elif entries.has(entry, "ask"):
        sender, action = "zero", "ask"
        if entry.id is not None:
            target["ask"] = entry.id
    elif entries.has(entry, "tool_result"):
        sender, action = entry.get("tool") or "unknown", "result"
        if call := entries.linked_to(entry, "answers"):
            target["call"] = call
    elif entries.has(entry, "assistant_reply"):
        sender, action = "zero", "reply"
    elif entries.has(entry, "context_boundary"):
        sender, action = "zero", "summarize"
    else:
        return None
    result = {"sender": sender, "action": action, "target": target}
    if sender_session := entry.get("sender_session"):
        result["sender_session"] = sender_session
    return result


# Each input action has one delivery trait and one kind of addressee.
INPUT_ACTIONS = {
    "send": ("input", "session"), "steer": ("input", "session"),
    "queue": ("input", "session"), "continue": ("input", "session"),
    "notify": ("input", "session"), "answer": ("answer", "ask"),
    "approve": ("answer", "ask"), "decline": ("answer", "ask"),
    "ask": ("ask", "ask"),
}


def logged_interaction(entry: Entry, session):
    """Assign input attribution at the writer, before the entry is persisted."""
    fields = entry.fields or {}
    if fields.keys() & {"interaction", "sender", "action", "target"}:
        raise ValueError("interaction is assigned by the session log")
    event = _interaction(entry, session)
    if event is None:
        if fields.keys() & {"source", "reply_to"}:
            raise ValueError(f"declare attribution for the new {entry.type} entry")
        return entry
    if action := INPUT_ACTIONS.get(event["action"]):
        trait, target = action
        matches = (
            is_turn_input(entry) if trait == "input" else entries.has(entry, trait)
        )
        if not matches or not event["target"].get(target):
            raise ValueError(
                f"{event['action']} requires a {trait} addressing {target}"
            )
    return replace(entry, fields={**fields, "interaction": event})


def interaction(record, session=None):
    """Resolve the sender, action and target from the record's saved facts."""
    return _interaction(record.entry, session)


def sender_name(sender, sender_session=None):
    if sender_session:
        return f"{sender} {sender_session}"
    if is_user_source(sender):
        return "You"
    return {"mcp": "Agent", "zero": "ZERO", "unknown": "Unknown sender"}.get(
        sender, sender,
    )


def attributed(record, session=None):
    entry = record.entry
    if entry.fields and "interaction" in entry.fields:
        return record
    event = _interaction(entry, session)
    if event is None:
        return record
    fields = {**(entry.fields or {}), "interaction": event}
    return replace(record, entry=replace(entry, fields=fields))


def _inherited(row, original):
    if original is None or row.parent != original.parent or row.time != original.time:
        return False
    copied, before = row.entry, original.entry
    if (copied.type, copied.entries, copied.links) != (
        before.type, before.entries, before.links
    ):
        return False
    # An older source may have gained attribution when the fork copied it.
    return {k: v for k, v in (copied.fields or {}).items() if k != "interaction"} == {
        k: v for k, v in (before.fields or {}).items() if k != "interaction"
    }


def copied_through(header):
    """Last copied seq in this log. An ancestor's cutoff can outlive that copy."""
    fork = (header.entry.get("forked_from")
            if header is not None and entries.has(header.entry, "header") else None)
    seq = fork.get("seq") if isinstance(fork, Mapping) else None
    return max(0, seq) if type(seq) is int else 0


def ancestor_cutoffs(session, header, read_header, read_records, *, forked_from=None):
    """Each ancestor's last inherited seq, even after intermediate forks are gone."""
    limits = {}
    fallback = set()
    ceiling = None
    inherited = copied_through(header)
    fork = forked_from if forked_from is not None else (header.entry.get("forked_from") if header else None)
    while fork:
        if not isinstance(fork, Mapping):
            break
        parent, seq = fork.get("session"), fork.get("seq")
        if (not isinstance(parent, str) or "/" in parent or parent in limits
                or type(seq) is not int or seq < 0):
            break
        saved = fork.get("ancestor_cutoffs")
        direct = saved.get(parent) if isinstance(saved, Mapping) else None
        # Complete cutoffs are in each ancestor's log, including after a local header loss.
        exact = type(direct) is int and direct >= 0 and (ceiling is None or ceiling >= seq)
        ceiling = seq if ceiling is None else min(ceiling, seq)
        limits[parent] = direct if exact else ceiling
        fallback.update(sid for sid in fork.get("ancestors") or ()
                        if isinstance(sid, str) and "/" not in sid)
        if isinstance(saved, Mapping):
            for sid, end in saved.items():
                if type(end) is int and end >= 0 and isinstance(sid, str) and "/" not in sid:
                    limits.setdefault(sid, end if exact else min(end, ceiling))
            break
        header = read_header(parent)
        fork = header.entry.get("forked_from") if header is not None else None
    # An older header kept only the direct parent's cutoff.
    missing = fallback - limits.keys()
    if missing:
        copied = [row for row in read_records(session) if 1 < row.seq <= min(ceiling, inherited)]
        for sid in missing:
            original = {row.seq: row for row in read_records(sid)}
            limits[sid] = 0
            for row in copied:
                if not _inherited(row, original.get(row.seq)):
                    break
                limits[sid] = row.seq
    return limits


def record_sessions(records, sid, read_header, *, header=None, all_records=False):
    """Infer original sessions from fork headers, even for attributed logs if requested."""
    origins = []
    if header is None and records:
        header = records[0]
    fork = (header.entry.get("forked_from") or {}) if header is not None else {}
    traits = ("ask", "answer", "tool_result", "assistant_reply", "context_boundary")
    if fork and (all_records or any(
        "interaction" not in (row.entry.fields or {})
        and (is_turn_input(row.entry)
             or any(entries.has(row.entry, trait) for trait in traits))
        for row in records
    )):
        visited = {sid}
        while isinstance(fork, Mapping) and fork:
            parent, cutoff = fork.get("session"), copied_through(header)
            if not (isinstance(parent, str) and "/" not in parent
                    and parent not in visited and cutoff > 0):
                break
            visited.add(parent)
            origins.append((cutoff, parent))
            if len(fork.get("ancestors", [parent])) <= 1:
                break
            header = read_header(parent)
            if header is None:
                # A deleted ancestor leaves several possible original sessions.
                origins[-1] = (cutoff, None)
                break
            fork = header.entry.get("forked_from")
    for record in records:
        origin = sid
        for cutoff, parent in origins:
            if record.seq > cutoff:
                break
            origin = parent
        yield record, origin


def attributed_records(records, sid, read_header):
    """Resolve a legacy record's target through any headers it was copied from."""
    for record, origin in record_sessions(records, sid, read_header):
        yield attributed(record, origin)


# Fields an incoming message may carry in addition to its text.
MESSAGE_FIELDS = ("started_from_seq", "summary", "reference", "sender_session", "actor", "reply_schema")


def steer_fields(steer):
    """The record fields for a message delivered while a turn is running."""
    fields = {"text": steer["text"], "steer": True}
    for name in ("inbox", "source", *MESSAGE_FIELDS):
        if steer.get(name) is not None:
            fields[name] = steer[name]
    if raw_entries := steer.get("entries"):
        fields["entries"] = tuple(
            item if isinstance(item, Entry) else Entry.from_dict(item, root=False)
            for item in raw_entries
        )
    if not is_notice(steer):
        fields["mid_turn"] = True
    return fields


def question_result(answer: Entry, text):
    actor = actor_of(answer)
    if actor is not None:
        if is_user_actor(actor):
            return text
        return f"[Answer from {actor.label}]\n{text}"
    event = _interaction(answer, None)
    sender = event["sender"]
    if is_user_source(sender):
        return text
    return f"[Answer from {event.get('sender_session') or sender}]\n{text}"
