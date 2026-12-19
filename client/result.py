"""What a session's work came to, as one object: `zero session send --json`'s
and CLI watch follow receipts.

A Result follows one submitted message to the end of the turn that took it.
Without a message id it follows the whole session until it settles. It reports
the outcome, answer, open question, token use, duration and background work
reported by the watch.
"""

from protocol import entries


class Result:
    def __init__(self, session, message_id=None):
        self.session = session
        self.message_id = message_id
        self.delivered = message_id is None
        self.last = None
        self.ask = None
        self.settled = False
        # What the services leave running once it settles, by kind: the
        # jobs' ids, the subagents' ids at work
        self.still_running = {}
        self.tokens = {"prompt": 0, "cached": 0, "completion": 0}
        self.seconds = 0.0
        # Deliverables and produced attachments from tools/assistant replies.
        self.attachments = []
        self._seen_attachments = set()
        # Provider search suggestion queries/links from web_search tool results.
        self.search_suggestions = []
        # Wire records observed for this turn and latest observed seq.
        self.events = []
        self.seq = 0

    def _collect_attachments(self, record):
        for item in entries.attachments_of(record):
            key = (item.get("attachment_id"), item.get("path"))
            if key in self._seen_attachments:
                continue
            self._seen_attachments.add(key)
            self.attachments.append(item)

    def add(self, event):
        """Take one event; True once the session has settled."""
        record = event.get("record") or {}
        kind = entries.entry_type(record)
        fields = entries.fields_of(record)
        if self.message_id:
            if any(row["id"] == self.message_id for row in event.get("withdrawn", ())):
                self.last = {"outcome": "withdrawn"}
                self.settled = True
                return True
            if record and self.last:
                # A new turn can start before the session as a whole settles.
                self.settled = entries.is_turn_start(record)
                return self.settled
            if fields.get("inbox") == self.message_id:
                self.delivered = True
            if record and not self.delivered:
                return False
        if (
            self.message_id is None
            and self.last is not None
            and entries.is_turn_start(record)
        ):
            self.attachments.clear()
            self._seen_attachments.clear()
            self.search_suggestions.clear()
            self.events.clear()
        if record:
            self.events.append(record)
            seq_val = record.get("seq")
            if isinstance(seq_val, int) and seq_val > self.seq:
                self.seq = seq_val
        if kind == "chat/assistant_reply":
            for name in self.tokens:
                self.tokens[name] += fields.get(f"{name}_tokens") or 0
            self._collect_attachments(record)
        elif kind == "tools/result":
            self._collect_attachments(record)
            if suggestion := entries.search_suggestions(record):
                self.search_suggestions.append(suggestion)
        elif kind == "sessions/turn_end":
            self.last = record
            self.seconds += fields.get("seconds") or 0
        settled = event.get("settled")
        if settled is not None:
            self.ask = None if self.message_id and self.last else settled.get("ask")
            self.still_running = {
                kind: left for kind, left in settled.items()
                if kind != "ask" and left
            }
            self.settled = True
        return self.settled

    def _last_fields(self):
        if self.last is None:
            return {}
        return entries.fields_of(self.last) if "entry" in self.last else self.last

    def outcome(self):
        """The last turn's outcome; "waiting" while a question waits,
        "running" before it settles, None when nothing ran."""
        if not self.settled:
            return "running"
        if self.ask is not None:
            return "waiting"
        return None if self.last is None else self._last_fields()["outcome"]

    def exit_code(self):
        """The exit status: 0 answered, 1 not, 2 a question waits."""
        outcome = self.outcome()
        return 0 if outcome == "answered" else 2 if outcome == "waiting" else 1

    def as_json(self, *, extra=None):
        answer = None
        outcome = self.outcome()
        last = self._last_fields()
        if outcome not in ("waiting", "running") and last:
            answer = last.get("answer")
        extra = extra if isinstance(extra, dict) else {}
        git_state = last.get("git_state")
        if git_state is None and last.get("git_state_error") is None:
            git_state = extra.get("git_state")
        usage = last.get("usage")
        if usage is None:
            usage = extra.get("usage")
        if outcome == "waiting":
            status = "waiting_for_approval"
        elif outcome == "crashed":
            status = "failed"
        elif outcome in ("interrupted", "cancelled"):
            status = "stopped"
        elif outcome is None:
            status = "idle"
        else:
            status = outcome
        pending_ask = (
            self.ask
            if self.ask is not None
            else (
                last.get("pending_ask")
                if outcome == "blocked_on_approval"
                else extra.get("pending_ask")
            )
        )
        reply_obj = None
        if answer is not None:
            if isinstance(last.get("reply"), dict):
                reply_obj = last["reply"]
            else:
                reply_obj = {"answer": answer, "why": "", "next": ""}
        return {
            "ok": True,
            "session": self.session,
            "session_id": self.session,
            "project_id": extra.get("project_id"),
            "outcome": outcome,
            "status": status,
            "answer": answer,
            "ask": self.ask,
            "pending_ask": pending_ask,
            "seq": self.seq,
            "effective_pins": extra.get("effective_pins"),
            "git_state": git_state,
            "usage": usage,
            "events": list(self.events),
            **({"reply": reply_obj} if reply_obj is not None else {}),
            **({"attachments": list(self.attachments)} if self.attachments else {}),
            **{field: last[field] for field in ("detail", "model_failure") if last.get(field)},
            "still_running": dict(self.still_running),
            "tokens": dict(self.tokens),
            "seconds": round(self.seconds, 1),
        }


def still_running_line(still_running):
    """What still runs, as a line under the answer; '' for nothing."""
    parts = []
    jobs = still_running.get("jobs") or []
    if jobs:
        parts.append(f"{len(jobs)} job{'s' if len(jobs) > 1 else ''} "
                     f"({', '.join(jobs)})")
    subagents = still_running.get("subagents") or []
    if subagents:
        parts.append(f"{len(subagents)} subagent"
                     f"{'s' if len(subagents) > 1 else ''} "
                     f"({', '.join(subagents)})")
    return f"Still running: {'; '.join(parts)}" if parts else ""


def latest_turn(records):
    """The seq to watch from so a Result covers the session's latest turn:
    just before its latest message that wasn't a steer; 0 for none."""
    for record in reversed(records):
        if entries.is_turn_start(record):
            return record["seq"] - 1
    return 0
