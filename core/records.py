"""The records of a session's work: a turn, its steps, their tool calls.

The loop (core/loop.py) fills them in; hooks read them at every hook.
"""

import time
from datetime import datetime

from core import entries, prompts, replay, timeline, tools


class Turn:
    def __init__(
        self, session, question, inbox=None, source=None, number=0, control=None, *, opened_at=None,
    ):
        self.session = session
        self.prompt_documents = prompts.active_documents.get()
        self.prompt_inputs = dict(prompts.opening_inputs.get() or {})
        self.question = question
        self.inbox = inbox
        self.source = source
        self.number = number
        self.control = control
        self.opened_at = opened_at
        self.started = time.monotonic()
        # An already-complete turn stops its clock at the last saved record.
        self.recovery_at = None
        self.recovery_seconds = 0.0
        self.resume_steers = None
        self.registration_id = None
        # Time spent waiting for the user, which hooks add (Approval)
        self.waiting = 0.0
        # A parked turn coming back: its step, call, later calls and receipt
        self.unpark = None
        # A turn cut off after its end's fresh compaction: it had ended, and
        # a message that came since starts the next turn, not this one
        self.cut_past_its_end = False
        self.outcome = self.detail = self.answer = self.error = None
        self.actor = None
        self.model_failure = None
        self.disposition = None
        self.reply = None
        self.reply_schema = None
        self.weighted_tokens = 0.0
        self.usage = None
        self.pending_ask = None
        self.errors = []
        self._ending = None

    def agent_seconds(self):
        return max(self.wall_seconds() - self.waiting, 0.0)

    def wall_seconds(self):
        if self.recovery_at is not None:
            return self.recovery_seconds
        return time.monotonic() - self.started

    def record(self):
        """Keep the end's time and durations fixed once a writer needs them."""
        if self._ending is None:
            seconds = self.wall_seconds()
            self._ending = {
                "time": self.recovery_at or timeline.clock_for(datetime.now(), self.opened_at).isoformat(
                    timespec="seconds",
                ),
                "seconds": round(seconds, 1),
                "elapsed_seconds": round(seconds, 1),
                "agent_seconds": round(max(seconds - self.waiting, 0.0), 1),
                "wait_seconds": round(self.waiting, 1),
            }
        fields = {
            **self._ending,
            "outcome": self.outcome,
            "weighted_tokens": round(float(self.weighted_tokens), 4),
        }
        for name in (
            "detail", "answer", "error", "inbox", "model_failure", "disposition",
            "actor", "usage", "pending_ask",
        ):
            if getattr(self, name) is not None:
                fields[name] = getattr(self, name)
        if self.reply is not None and self.answer is not None:
            fields["reply"] = self.reply
        if self.errors:
            fields["hook_errors"] = self.errors
        return fields


class Step:
    def __init__(self, turn, number, *, author=None):
        self.turn = turn
        self.number = number
        self.author = author
        self.started = time.monotonic()
        self.reply = None
        self.max_output_tokens = None
        self.prepared_request = None
        self.native_media_count = 0
        self.native_media_tokens = 0
        self.retries = 0
        self.calls = []
        self.cut_off = self.malformed = self.empty = False
        self.legacy_reply = None
        self.content = None
        self.seconds = 0.0
        self.errors = []

    @property
    def tool_namespace(self):
        session = self.turn.session if self.turn is not None else None
        return session.tool_namespace(self.author) if session is not None else None

    def read_reply(self):
        """Read the completed reply and validate its calls before execution."""
        reply = self.reply
        entries.ensure_executable(reply.entry, tool_namespace=self.tool_namespace)
        self.cut_off = reply.finish_reason == "length"
        self.content = reply.content
        self.calls = [Call(self, entry) for entry in entries.tool_calls(reply.entry)]
        self.empty = (
            not self.calls
            and not (self.content or "").strip()
            and not replay.reply_has_output(reply.entry)
        )

    def assistant_record(self):
        reply = self.reply
        fields = {
            "step": self.number,
            "entry": reply.entry,
            "finish_reason": reply.finish_reason,
            "prompt_tokens": reply.prompt_tokens,
            "cached_tokens": reply.cached_tokens,
            "completion_tokens": reply.completion_tokens,
            "retries": self.retries,
            "model_seconds": round(reply.seconds, 1),
        }
        if reply.input_tokens_by_modality:
            fields["input_tokens_by_modality"] = reply.input_tokens_by_modality
        if self.native_media_count:
            fields["native_media_count"] = self.native_media_count
        if self.native_media_tokens:
            fields["native_media_tokens"] = self.native_media_tokens
        if self.empty:
            fields["empty"] = True
        return fields

    def record(self):
        fields = {"step": self.number, "seconds": round(self.seconds, 1)}
        if self.errors:
            fields["hook_errors"] = self.errors
        return fields


class Call:
    def __init__(self, step, raw):
        self.step = step
        self.turn = step.turn
        entries.ensure_executable(raw, origin="model", tool_namespace=step.tool_namespace)
        self.id = entries.call_id(raw)
        self.name = raw.get("name")
        self.arguments = raw.get("arguments")
        # A call to a tool that calls a found tool by its name is that
        # tool's call: every check, ask and record reads the tool that runs,
        # and `called_through` keeps the tool the model called
        self.called_through = None
        inner = tools.unwrapped(self.name, self.arguments)
        if inner is not None:
            self.called_through = self.name
            self.name, self.arguments = inner
        self.tool_entry = tools.entry_of(self.name)
        self.set_arguments(self.arguments)
        self.result = None
        self.denied = self.ran = False
        # When its tool started running (time.monotonic), once it has
        self.started_at = None
        # What its tool's answer carries beside its text (core/tools.py's
        # Result): its entries and fields, whether it failed, and where its output
        # starts in `result` while that is the tool's own text
        self.entries = ()
        self.fields = {}
        self.keep_in_context = False
        self.failed = False
        self.output_at = None
        # The file its whole result was saved in, past its share of the
        # context (context/'s tool_result pipe), for an app that links it
        self.saved_path = None
        # What hooks found out about this call (a rule hit, say); logged as is
        self.notes = {}
        # Runtime-only lookup for a repeat of a call that did not ask.
        self.resolve_grant = None
        # Hook notes for the model, added below the result of a call that ran
        self.remarks = []

    def set_arguments(self, arguments):
        """Check a new or resumed call against the same entry and session scope."""
        self.arguments = arguments
        self.key = (self.name, tools.normalise(arguments))
        self.args, self.error = tools.check_entry(
            self.name, arguments, self.tool_entry, self.turn.session.tool_context,
        )

    def record(self):
        return {
            "step": self.step.number,
            "call": self.id,
            "tool": self.name,
            "arguments": self.arguments,
            "result": self.result,
            "bad_call": bool(self.error),
            "denied": self.denied,
            "ran": self.ran,
            "notes": self.notes,
            # Only where there is something to say, as an older log's
            # records have none of them
            **({"entries": self.entries} if self.entries else {}),
            **({"keep_in_context": True} if self.keep_in_context else {}),
            **({"fields": self.fields} if self.fields else {}),
            **({"failed": True} if self.failed else {}),
            **({"output_at": self.output_at}
               if self.output_at is not None else {}),
            **({"called_through": self.called_through}
               if self.called_through is not None else {}),
            **({"saved_path": str(self.saved_path)}
               if self.saved_path is not None else {}),
        }


class ModelFailure:
    def __init__(self, step, error, attempt):
        self.step = step
        self.error = error
        self.attempt = attempt
