"""Plain text from timeline log records and ask events."""

from datetime import datetime
import json

from client import session_list
from protocol import entries


def run_output(value):
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2)


def run_line(record):
    """Public receipt for a Python run in terminal history and the TUI."""
    kind = entries.entry_type(record)
    fields = entries.fields_of(record)
    if kind == "workschemes/started":
        return f"Python run · {fields['name']} · {session_list.scope_name(fields['scope'])}"
    if kind == "workschemes/step_started":
        operation = fields["kind"]
        if operation == "branch":
            return ""
        label = fields.get("label") or fields.get("child_session_id")
        return "  · " + operation.replace("_", " ") + (" · " + label if label else "")
    if kind == "workschemes/step_completed" and fields.get("error"):
        return f"  ✗ {fields['kind']} · {fields['error']}"
    if kind == "workschemes/restarted":
        return f"Restart {fields['generation']}"
    if kind == "workschemes/stopping":
        return "Stop requested"
    if kind == "workschemes/ended":
        text = f"{fields['outcome']} · {fields['elapsed_seconds']:g} s"
        if fields.get("error"):
            text += "\n" + fields["error"]
        elif fields.get("result") is not None:
            text += "\n" + run_output(fields["result"])
        return text
    return ""


def search_passages(records):
    """The visible conversation, tool activity and Python run receipts."""
    for record in records:
        if record.get("audience") == "model":
            continue
        kind = entries.entry_type(record)
        fields = entries.fields_of(record)
        if entries.is_turn_input(record) or kind == "sessions/answer":
            yield interaction_label(record), entries.message_text(record)
        elif kind == "chat/assistant_reply":
            yield "ZERO", entries.assistant_text(record)
            yield "Reasoning", entries.assistant_reasoning(record)
            for call in entries.tool_calls(record):
                yield "Tool call", call_line(call, record.get("call_summaries"))
        elif kind == "tools/result":
            yield fields.get("tool") or "Result", fields.get("result") or ""
        elif kind and kind.startswith("workschemes/"):
            yield "Python run", run_line(record)
        for line in attachment_lines(record):
            yield "Attachment", line


def duration(record, started=None, restarts=0):
    if started and restarts:
        seconds = max(0, int((
            datetime.fromisoformat(record["time"]) - datetime.fromisoformat(started)
        ).total_seconds()))
        count = "once" if restarts == 1 else f"{restarts} times"
        return f"{seconds} s in all, resumed {count}"
    fields = entries.fields_of(record) if "entry" in record else record
    return f"{fields.get('seconds', 0)} s"


def short_tokens(count):
    """A count of tokens as the meter shows it: 950, 42k, 1M, 1.5M."""
    if count < 1000:
        return str(count)
    if count < 1_000_000:
        return f"{count / 1000:.0f}k"
    return f"{count / 1_000_000:.1f}".rstrip("0").rstrip(".") + "M"


def format_bytes(count):
    """Concise human byte count: 512 B, 1.4 KB, 12 MB, 1.2 GB."""
    size = int(count or 0)
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        val = size / 1024
        return f"{val:.1f} KB" if val < 10 else f"{val:.0f} KB"
    if size < 1024 * 1024 * 1024:
        val = size / (1024 * 1024)
        return f"{val:.1f} MB" if val < 10 else f"{val:.0f} MB"
    return f"{size / (1024 * 1024 * 1024):.1f} GB"


def attachment_line(item):
    """One plain-text line summarizing an attached or delivered file."""
    name = (
        item.get("name")
        or item.get("attachment_id")
        or item.get("path")
        or "file"
    )
    media = item.get("media_type") or ""
    size = item.get("size_bytes")
    meta = [p for p in (media, format_bytes(size) if size else "") if p]
    ref = item.get("attachment_id") or item.get("path") or ""
    detail = f" ({', '.join(meta)})" if meta else ""
    suffix = f" · {ref}" if ref else ""
    return f"{name}{detail}{suffix}"


def attachment_lines(record):
    """Plain-text attachment summary lines for a wire record."""
    return [attachment_line(item) for item in entries.attachments_of(record)]


def search_suggestion_lines(record):
    """Plain-text search suggestion links or queries for a wire record."""
    found = entries.search_suggestions(record)
    if not found:
        return []
    links = found.get("links") or ()
    if links:
        parts = [f"{link['label']} ({link['url']})" for link in links]
        return ["Search suggestions: " + " · ".join(parts)]
    queries = found.get("queries") or ()
    if queries:
        return ["Search queries: " + " · ".join(queries)]
    return []


def meter_text(context):
    """The context's meter in a few words, `context 42k/1M · cache 96%`; ""
    with nothing to show."""
    if not context or not context.get("tokens"):
        return ""
    text = f"context {short_tokens(context['tokens'])}"
    if context.get("line"):
        text += f"/{short_tokens(context['line'])}"
    if context.get("cached_share") is not None:
        text += f" · cache {context['cached_share']:.0%}"
    return text


# Who or what started a compaction, as a transcript says it
COMPACTED_BY = {"line": "at its line", "zero": "asked by ZERO",
                "user": "asked by you", "refused": "after the server refused "
                "a request as too long"}


# The entry types a compaction leaves: one, a failed one, or one with nothing
# older than the newest step to hand off
COMPACTION_RECORDS = entries.COMPACTION_TYPES


def compaction_text(record):
    """A compaction's record in a line: why, and the tokens before and
    after."""
    kind = entries.entry_type(record)
    fields = entries.fields_of(record)
    why = COMPACTED_BY.get(fields.get("reason"), fields.get("reason"))
    if kind == "context/compaction_failed":
        return f"compaction {why} failed: {fields.get('error')}"
    if kind == "context/nothing_to_compact":
        return (f"compaction {why}: nothing to hand off, as the context holds "
                "only its newest step")
    before = short_tokens(fields.get("tokens_before") or 0)
    after = short_tokens(fields.get("tokens_after") or 0)
    how = "handed off" if entries.compaction_summary(record) else "old outputs cleared"
    text = f"context compacted {why}, {how}: {before} → {after} tokens"
    # What its askers said the handoff keeps, in a line
    words = " ".join(" ".join((fields.get("instructions") or {}).values()).split())
    if words:
        text += f', keeping "{clipped_line(words)}"'
    return text


def clipped_line(text, chars=80):
    """`text` cut to `chars` characters, an ellipsis where it was cut."""
    return text if len(text) <= chars else text[:chars - 1].rstrip() + "…"


def model_failure_heading(failure):
    return f"Model request failed · {failure['server_title']}"


def model_failure_details(failure):
    operation = failure["operation"]
    operations = {"generate_reply": "Generate reply", "test_model": "Test model",
                  "compact_context": "Compact context"}
    lines = [operations.get(operation, operation)]
    if failure.get("http_status") is not None:
        lines.append(f"HTTP {failure['http_status']}")
    lines.extend(failure[field]
                 for field in ("provider_code", "provider_message", "observation", "reset_hint")
                 if failure.get(field))
    return "\n".join(lines)


def rewind_text(record):
    """A rewind, in a line: the records it left behind."""
    fields = entries.fields_of(record)
    return (f"rewound here: records {fields['left_from']}–{fields['left_to']} "
            "left behind, kept in the log; files stay as they are")


# What a client says to `session/compact`'s reply
COMPACTING = {"now": "Compacting now.",
              "before_next_step": "Compacting before the turn's next step."}


def clipped(text):
    lines = text.splitlines()
    if len(lines) <= 10:
        return lines
    return lines[:5] + [f"[... {len(lines) - 10} lines cut ...]"] + lines[-5:]


def outcome_of(record):
    """A tool record's outcome as (ok, exit code or None, wall time, output
    lines), for the command blocks: from the data the record's entry carries
    beside its text (whether the call ran and failed, its tool's fields, where
    its output starts in the text), never from its words."""
    data = entries.fields_of(record)
    result = data.get("result") or ""
    fields = data.get("fields") or {}
    output_at = data.get("output_at")
    output = result[output_at:] if output_at is not None else result
    seconds = fields.get("wall_seconds")
    took = f"{seconds:.1f} s" if isinstance(seconds, (int, float)) else ""
    ok = bool(data.get("ran")) and not data.get("failed")
    return ok, fields.get("exit_code"), took, output.splitlines()


def who(source, mine=None):
    """Whose message: yours (from this terminal or another, with no mark for
    that), or a job's."""
    if source in (None, mine, "cli") or source.startswith("terminal-"):
        return "you"
    return source


def speaker_of(record):
    """Return `(kind, label)` from a record's structured `actor` field, if present."""
    fields = entries.fields_of(record) if "entry" in record else record
    actor = fields.get("actor")
    if isinstance(actor, dict) and isinstance(actor.get("kind"), str):
        kind = actor["kind"]
        label = actor.get("label") or actor.get("id") or kind
        if kind == "user":
            return ("user", "User")
        if kind == "workscheme":
            return ("workscheme", f"Orchestration: {label}")
        return (kind, str(label))
    return None


def interaction_label(record):
    """Human-readable actor/action/target label for a wire record or search hit."""
    if "entry" in record:
        event = entries.interaction(record) or {}
        source = entries.field(record, "source")
    else:
        event = record.get("interaction") or {}
        source = record.get("source")
    speaker = speaker_of(record)
    if speaker is not None:
        sender = speaker[1]
    else:
        sender = record.get("sender_name") or who(event.get("sender") or source)
    verbs = {"approve": "approved", "decline": "declined", "answer": "answered",
             "ask": "asked", "queue": "queued", "steer": "steer"}
    action = verbs.get(event.get("action"), "")
    ask = event.get("target", {}).get("ask", "")
    return " ".join(word for word in (sender, action, ask) if word)


def divider(title, workspace, width=80):
    text = f"── {title} · {workspace} "
    return text + "─" * max(3, width - len(text))


def jobs_text(jobs, sessions=False):
    """The server's job rows, each with its state in words (`state_text`)."""
    return "\n".join(
        f"  {row['id']}  {row['session'] + '  ' if sessions else ''}"
        f"{row['state_text']}  {row['command']}"
        for row in jobs
    )


def disconnect_text(revocation):
    return {
        "revoked": "Signed out. Disconnect complete.",
        "pending_remote_confirmation": "Disconnect pending remote confirmation.",
        "local_only_forced": "Cleared locally. The provider did not confirm revocation.",
    }[revocation]


def ask_line(ask):
    """Plain approval text, including the full details before the user answers."""
    data = entries.fields_of(ask) if "entry" in ask else ask
    if data.get("kind") == "secret":
        title = data.get("about") or "Private information needed"
        return title + ". Use the masked form or zero credentials answer SESSION."
    if data.get("kind") == "question":
        return f"Question: {data['command']} (waiting for an answer)"
    reason = data.get("reason") or ""
    about = data.get("about") or ""
    line = f"? {data['tool']}: {data['command']}" + (f" ({reason})" if reason else "")
    return line + "\n" + about if about and about != reason else line


def call_line(call, summaries=None):
    """A call in a line, as the transcript shows it: the server's summary,
    which names the call (`read notes.txt`, `web_fetch URL`), a command's
    after a prompt's `$`."""
    line = command_of(call, summaries)
    if entries.call_name(call) == "run_command":
        return f"$ {line}"
    return line


def command_of(call, summaries=None):
    """A call as a line, as an ask shows it: the server's summary of it (an
    assistant record's `call_summaries`, by the call's id), else its raw
    arguments."""
    found = (summaries or {}).get(entries.call_id(call))
    if found is not None:
        return found
    return entries.call_arguments(call)


def grants_text(grants):
    """/permissions' list: numbered, who granted it and for how long."""
    if not grants:
        return "Nothing runs without asking here, beyond an approved plan's calls."
    lines = []
    for n, grant in enumerate(grants, 1):
        how = "in every session" if grant["scope"] == "saved" else (
            "in this session")
        lines.append(f"{n}. {grant['description']}: allowed by you, {how}")
    lines.append("\n/permissions forget N takes one back.")
    return "\n".join(lines)


def effort_values(reply):
    capability = reply.get("thinking_effort") or {}
    toggle = ("off",) if capability.get("thinking_toggle") else ()
    return tuple(dict.fromkeys(("default", *toggle, *capability.get("values", ()))))


def effort_label(reply, value):
    if value == "default":
        return "Default"
    if value == "off" and (reply.get("thinking_effort") or {}).get("thinking_toggle"):
        return "Off"
    return value


def effort_support(reply, value):
    capability = reply.get("thinking_effort") or {}
    if value == "default":
        return capability.get("default_supported", True)
    if value in effort_values(reply):
        return True
    if capability.get("exhaustive") or capability.get("evidence", {}).get(value) is False:
        return False
    return None


def switch_text(record):
    """A switch as the transcript shows it."""
    fields = entries.fields_of(record)
    before = fields.get("from") or {}

    return " · ".join(
        f"{name}: {before.get(name, '?')} → {value}"
        for name, value in (fields.get("to") or {}).items()
    )


class Renderer:
    def __init__(self, source=None):
        self.source = source
        self.started = None
        self.restarts = 0

    def event(self, event):
        record = event.get("record") or {}
        kind = entries.entry_type(record)
        fields = entries.fields_of(record)
        if record.get("audience") == "model":
            self.restarts += fields.get("kind") == "restarted"
            return []
        if entries.is_turn_input(record):
            if not fields.get("steer"):
                self.started, self.restarts = record.get("time"), 0
            if entries.is_continue(record):
                return ["(you asked ZERO to go on)"]
            source = fields.get("source")
            # This terminal echoed its own steers and replies as they were sent
            if self.source is not None and source == self.source and fields.get(
                "steer"
            ):
                return []
            text = entries.message_text(record)
            attached = attachment_lines(record)
            mark = " (steer)" if fields.get("steer") else ""
            if entries.interaction(record):
                lines = [f"{interaction_label(record)}> {text}"] if text else []
            else:
                head = f"{who(source, self.source)}{mark}>"
                lines = [f"{head} {text}"] if text else (
                    [f"{head} [attachment]"] if attached else [f"{head} "]
                )
            lines.extend(f"  [attachment] {line}" for line in attached)
            return lines
        if kind == "chat/assistant_reply":
            content = entries.assistant_text(record)
            lines = [content] if content else []
            lines.extend(f"[attachment] {line}" for line in attachment_lines(record))
            summaries = record.get("call_summaries")
            for call in entries.tool_calls(record):
                lines.append(f"> {call_line(call, summaries)}")
            return lines
        if kind == "tools/result":
            lines = clipped(fields.get("result") or "")
            lines.extend(f"[attachment] {line}" for line in attachment_lines(record))
            lines.extend(search_suggestion_lines(record))
            return lines
        if kind == "sessions/ask":
            # The CLI's box holds the question; the transcript keeps one line
            return [ask_line(record)]
        if kind == "sessions/answer":
            if entries.interaction(record):
                return [f"({interaction_label(record)}: {fields.get('text', '')})"]
            by = who(fields.get("source"), self.source)
            if fields.get("kind") == "secret":
                return [f"({by}: {fields.get('text', '')})"]
            if fields.get("kind") == "question":
                return [f"({by} answered: {fields.get('text', '')})"]
            if fields.get("yes"):
                return [f"({by}: approved)"]
            return [f"({by} replied; not run)"]
        if kind in entries.NOTE_TYPES:
            self.restarts += fields.get("kind") == "restarted"
            return [fields.get("text", "")]
        if kind == "sessions/switch_note":
            return [f"({switch_text(record)})"]
        if kind in COMPACTION_RECORDS:
            return [f"({compaction_text(record)})"]
        if kind == "sessions/rewind_note":
            return [f"({rewind_text(record)})"]
        if kind == "sessions/turn_end":
            elapsed = duration(record, self.started, self.restarts)
            if fields.get("outcome") == "answered":
                return [f"({elapsed})"]
            why = fields.get("detail") or ""
            if fields.get("error"):
                why = fields["error"].strip().splitlines()[-1]
            detail = f": {why}" if why else ""
            return [f"({fields.get('outcome')}{detail}, {elapsed})"]
        return []
