"""Session, turn, step: the loop, with the log as its message history.

Every record is written before the model sees it. Every tool call gets a
result; Ctrl+C closes calls that never started and tells the model; a cut-off
reply gets a note; an empty reply is never taken as the answer; a malformed
call gets its error back. Hooks supply limits and decisions.
"""

import secrets
import time
import traceback
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from contextvars import copy_context
from dataclasses import replace
from datetime import datetime

from core import attribution, entries, prompts, replay, replies, timeline, tools
from core.asking import (
    APPROVED, APPROVED_LATE, CANCELLED, DECLINED_STOP, NO, NOT_ASKED, choices,
)
from core.control import Stopped
from core.hooks import Deny, HookRunner, ModelAsk, Park, Question, Stop
from core.llm import (
    InterruptedStream, InvalidHistory, model_errors, ModelAuthorizationError, QuotaExhausted, failure_text,
    is_quota_exhausted, request_failure,
)
from core.records import Call, ModelFailure, Step, Turn
from core.timeline import LOG_FORMAT, NewerLog, OldLog

NOT_STARTED = "Not run: the user interrupted the turn before this call started."
# A crash isn't the user's doing
CRASHED_FIRST = (
    "Not run: the turn stopped on an error in the harness before this call "
    "started."
)
# Calls in flight at once among those running side by side; the rest wait
# for a place (a step's calls are the queue, so it is capped by the reply)
SIDE_BY_SIDE_MOST = 8

class Parked(Exception):
    """A call waits for the user's reply: the turn stops here, its `ask` record
    written, with no step record and no turn_end yet."""

    def __init__(self, record):
        super().__init__(record.entry.id)
        self.record = record


class BlockedOnApproval(Exception):
    """Under `ask_policy='return_to_caller'`, an approval-needed call ends the turn
    cleanly without parking in `waiting` or inserting an open ask."""

    def __init__(self, pending_ask):
        super().__init__(pending_ask.get("id") or "blocked_on_approval")
        self.pending_ask = pending_ask


class Session:
    """One conversation: the message history, shared by all its turns.

    Its system message is written once and kept, until the cache is lost
    anyway: a compaction, a model switch, or new code that changes what the
    model reads (`prefix_mark`). Then it is written again as things stand
    (`rebuild`, the system prompt's start read again: the user's files)."""

    def __init__(self, model, hooks, system_prompt, log, settings, tool_context=None,
                 rebuild=None, prefix_mark=None, fallback=None, tool_namespace_for=None,
                 primary_name=None, write_turn_end=None):
        self.model = model
        # The session's own model, and how to find the one a turn goes on
        # with when it fails past its retries: `fallback()`, asked at the
        # failure, gives it or None (None: never one)
        self.primary_name = primary_name if primary_name is not None else getattr(model, "name", None)
        self.main_model = model if getattr(model, "name", None) == self.primary_name else None
        self.fallback = fallback
        self.tool_namespace_for = tool_namespace_for
        self.write_turn_end = write_turn_end
        self.hooks = HookRunner(hooks)
        self.log = log
        self.settings = settings
        # As built, before a rebuild takes the logged ones: what a switch logs
        self.fresh_settings = settings
        # What this session's tools get besides the model's arguments (its sandbox)
        self.tool_context = tool_context or {}
        # The system prompt's start: as built, and how to read it again
        self.system_start = system_prompt
        self.rebuild = rebuild
        # What the model reads of the code (its tools, the system message's
        # parts), as a short hash; None: never checked
        self.prefix_mark = prefix_mark
        self.prompt_generation = {}
        self.system_blocks = []
        self.opening_text = system_prompt
        self.prefix_tools = None
        self.active_step = None
        self.unwritten_results = ()
        self.multi_actor = False
        records = log.branch()
        self.prompt_tokens = 0
        # What its maker adds to its log's first record, its header (a
        # server's: the session's row, so a log with no row is listed again
        # from it)
        self.header_fields = {}
        if records:
            self.restore(log)
        else:
            self.entries = (entries.root("system_prompt", "system",
                                         text=self.system_text()),)

    @prompts.for_session
    def system_text(self):
        """The system message as it would be written now."""
        self.system_blocks = []
        token = prompts.active_system.set(self.system_blocks)
        try:
            start = self.rebuild() if self.rebuild is not None else self.system_start
            self.opening_text = start + self.hooks.collect("system_prompt", self)
            return self.opening_text
        finally:
            prompts.active_system.reset(token)

    def tool_namespace(self, author=None):
        """The namespace declared for a live or saved assistant reply."""
        model = self.main_model if author == self.primary_name else self.model
        if author is not None and author != getattr(model, "name", None):
            if self.tool_namespace_for is None:
                raise entries.UnsupportedCondition(
                    "The saved tool call cannot be verified for the model that made it."
                )
            return self.tool_namespace_for(author)
        return getattr(getattr(model, "server", None), "tool_namespace", None)

    @prompts.for_session
    def marked(self):
        """Keep the inputs needed to check the prefix without refreshing the environment."""
        if not self.prefix_mark:
            return {}
        self.pin_discovery()
        self.prefix_tools = tools.prefix_inputs(self.tool_context)
        self.prefix_tools["deferred_sources"] = self.tool_context["deferred_sources"]
        return {"prefix_mark": self.prefix_mark(), "system_blocks": self.system_blocks,
                "prefix_tools": self.prefix_tools,
                "environment": self.tool_context.get("environment")}

    def rebuild_system(self, why, *, recorded_at=None):
        """Write the system message as things stand now and take it from here
        on: `why` is "model" (a switch) or "code" (new code)."""
        extra = {"time": recorded_at} if recorded_at is not None else {}
        self.write("system", system_prompt=self.system_text(), why=why,
                   **self.marked(), **extra)
        self.restore_entries(self.log.branch())

    def compact(self, reason, handoff=None, fresh=False, occasion=None,
                instructions=None, *, failure_at=None, restore_model=True,
                selected_carry=None):
        """A compaction now, between turns: what the hooks' crashes say when
        it failed, else []. A turn's own come before its next model call.
        `reason`: who or what asks, as its record keeps it. `fresh`: the
        context keeps nothing but `handoff`, or one the model writes when
        there is none; `occasion`: what happened, in
        the asker's words, which the model reads where the compaction
        happened; `instructions`: the asker's words on what
        the handoff keeps, or None. `failure_at` dates a recovered handoff failure.
        `selected_carry` names the items chosen for a direct handoff."""
        if (restore_model and fresh and not (handoff or "").strip()
                and (pending := self.log.unfinished_turn())):
            self.restore_turn_model(pending)
        self.reconcile_results()
        errors = self.hooks.take_errors()
        try:
            self.hooks.notify("compaction_asked", self, reason, handoff, fresh,
                              occasion, instructions, failure_at, selected_carry)
        finally:
            found = self.hooks.take_errors()
            # Keep prior hook errors with the turn that raised them.
            self.hooks.errors = errors
        return found

    def rewind(self, seq):
        """Branch before the user's message, retaining concrete side effects."""
        parent, left = timeline.left_behind_by(self.log.branch(), seq)
        effects = self.hooks.collect("rewound", self, left)
        record = self.write(
            "rewind", parent=parent.seq, left_from=left[0].seq,
            parent_entry_id=parent.entry.id,
            left_to=left[-1].seq, text=prompts.PROMPTS.notice("rewound", effects=effects),
        )
        self.restore_entries(self.log.branch())
        return record, left

    def pin_discovery(self):
        """Keep sources awaiting first use in discovery until the next opening."""
        self.tool_context["deferred_sources"] = self.hooks.collect_items("deferred_sources", self)

    @prompts.for_session
    def tool_schemas(self):
        """The tools as this session presents them with its current limits."""
        if "deferred_sources" not in self.tool_context:
            self.pin_discovery()
        return tools.schemas(self.tool_context.get("limits"), self.tool_context)

    def restore(self, log):
        """Restore the logged prompt and messages without rebuilding hooks."""
        records = log.branch()
        found = timeline.log_format(records)
        if found > LOG_FORMAT:
            raise NewerLog(found)
        if found != LOG_FORMAT:
            raise OldLog(found)
        self.log = log
        self.settings = entries.thaw(log.settings_now())
        self.restore_entries(records)
        # Prompt size of the last model call, also after a rebuild
        self.prompt_tokens = next(
            (r.entry.get("prompt_tokens") or 0 for r in reversed(records)
             if entries.has(r.entry, "assistant_reply")),
            0,
        )

    def session_record(self):
        return {
            "format": LOG_FORMAT,
            "model": self.model.name,
            "mode": self.settings["mode"],
            "settings": self.settings,
            "hooks": [repr(p) for p in self.hooks.hooks],
            "system_prompt": entries.project(self.entries[0]),
            **self.marked(),
            **self.header_fields,
        }

    def restore_entries(self, records):
        self.prompt_generation = next(
            (saved for record in reversed(records)
             if (saved := record.entry.get("prompt_generation")) is not None), {}
        )
        if (system := replay.system_now(records)) is not None:
            self.system_blocks = system.entry.get("system_blocks") or []
            self.prefix_tools = system.entry.get("prefix_tools")
            self.tool_context["deferred_sources"] = (self.prefix_tools or {}).get("deferred_sources", ())
            self.opening_text = entries.project(replay.system_entry(system))
        self.multi_actor = replay.is_multi_actor_records(records)
        self.entries, self.unwritten_results = replay.conversation(records, current_branch=True)
        if self.unwritten_results and records[-1].seq > len(records):
            # A rewind can leave a saved result on the branch it dropped.
            self.entries, self.unwritten_results = replay.conversation(self.log.records())

    def reconcile_results(self):
        """Persist missing results from closed turns before another model request."""
        if not self.unwritten_results:
            return
        self.restore_entries(self.log.branch())
        try:
            for result in self.unwritten_results:
                self.write("tool", entry=replace(result, created_at=None))
        finally:
            self.restore_entries(self.log.branch())

    def write(self, type, **fields):
        """Append an entry and retain the same immutable model data, as the
        log saved it."""
        self.log.path.parent.mkdir(parents=True, exist_ok=True)
        record = self.log.append(type, **fields)
        if entries.has(record.entry, "header"):
            row = record.entry.get("row")
            commissioned = row.get("commissioned_by") if isinstance(row, Mapping) else None
            self.multi_actor = (
                commissioned is not None and not attribution.is_user_actor(commissioned)
            )
            self.entries = (replay.system_entry(record),)
        else:
            entry = record.entry
            if (
                not attribution.is_notice(entry)
                and (attribution.is_turn_input(entry) or entries.has(entry, "answer"))
            ):
                actor = attribution.actor_of(entry)
                if actor is not None and not attribution.is_user_actor(actor) and not self.multi_actor:
                    self.multi_actor = True
                    self.restore_entries(self.log.branch())
                    return record
            added = replay.model_entries(record)
            if self.multi_actor:
                added = tuple(replay.tag_multi_actor(item) for item in added)
            self.entries += added
        return record

    def write_header(self):
        """Write the first record with the session's current settings and tools."""
        self.entries = (entries.root("system_prompt", "system",
                                     text=self.system_text()),)
        fields = self.session_record()
        self.entries = ()
        self.write("session", **fields)

    def needs_opening(self, records):
        """Preview and the next turn reuse the same recorded prefix while its inputs agree."""
        if not records:
            return True
        if self.prefix_mark is None:
            return False
        system = replay.system_now(records)
        return system is None or system.entry.get("prefix_mark") != self.prefix_mark()

    @prompts.at_boundary
    def open_turn(self, text, inbox=None, source=None, control=None,
                  continued=False, carried=None, queued=False):
        """`continued`: the turn is a server's `continue`, its text a
        harness note the user asked for, not words they typed. `carried`:
        what the message carries beside its text, kept on its record
        (attribution.MESSAGE_FIELDS and fields declared by services)."""
        records = self.log.branch()
        if not records:
            self.write_header()
        elif self.needs_opening(records):
            self.rebuild_system("code")
        fields = {"text": text}
        if inbox is not None:
            fields["inbox"] = inbox
        if source is not None:
            fields["source"] = source
        if queued:
            fields["queued"] = True
        if continued:
            fields["continue"] = True
        fields.update(carried or {})
        fields = self.with_turn_input_entries(fields)
        # A turn can change its handoff or other later prompts without changing
        # the opening. Record each generation once on the branch, including resets.
        generation = prompts.turn_generation()
        if generation != self.prompt_generation:
            fields["prompt_generation"] = generation
        opening = self.write("user", **self.fitted(fields))
        self.prompt_generation = opening.entry.get("prompt_generation", self.prompt_generation)
        self.back_to_main(records)
        turn = Turn(self, text, inbox, source, control=control, opened_at=opening.time)
        turn.reply_schema = fields.get("reply_schema")
        return turn

    def back_to_main(self, records):
        """A new turn runs on the session's own model; one the last turn left
        on the fallback says so, so the note before isn't read as standing."""
        self.model = self.main_model
        last = next((r.entry.get("kind") for r in reversed(records)
                     if entries.has(r.entry, "note")
                     and r.entry.get("kind") in ("fallback", "main_again")), None)
        if last == "fallback":
            self.write("note", kind="main_again",
                       text=prompts.PROMPTS.notice("main_again", main=self.primary_name))

    def spare_model(self):
        """The fallback model a failing call may go on with now: None while
        the turn already runs on one, or where there is none."""
        if self.fallback is None or self.model is not self.main_model:
            return None
        spare = self.fallback()
        if (getattr(self.model, "billing", "api") == "subscription"
                and getattr(spare, "billing", "api") == "api"):
            return None
        return spare

    def quota_stop(self, turn, report):
        turn.outcome = "quota_exhausted"
        turn.detail = f"Model quota exhausted. {failure_text(report)}"
        turn.model_failure = {**report, "next_action": "stop"}
        self.close_dangling_for_end(turn, "Not run: this turn reached its model quota.",
                                    recorded_at=turn.recovery_at)
        return Stop(turn.outcome, turn.detail)

    def compaction_stop(self, turn, failure):
        if timeline.compaction_stop_outcome(failure) == "quota_exhausted":
            return self.quota_stop(turn, failure.get("model_failure") or {})
        detail = failure.get("detail")
        return Stop("failed", f"The handoff stopped. {detail}")

    def model_request_failure(self, error, operation):
        """Describe this model's failed request before reporting it anywhere."""
        server = getattr(self.model, "server", None)
        return request_failure(
            error, operation, getattr(server, "name", self.model.name),
            title=getattr(server, "title", None),
        )

    def use_fallback(self, error, spare, report):
        """The rest of this turn on the fallback model `spare`, said in a
        note."""
        self.model = spare
        observed = failure_text(report, provider_details=False)
        self.write(
            "note", kind="fallback",
            text=prompts.PROMPTS.notice("fallback", main=self.primary_name, fallback=spare.name,
                                 error=f"{type(error).__name__}: {observed}"),
            model_failure={**report, "next_action": "fallback", "fallback": spare.name},
        )

    def restore_turn_model(self, records, *, registration_id=None):
        """Admit resumed execution on the exact route the turn last used."""
        if records and "require_registration_id" in (records[0].entry.fields or {}):
            recorded_id = records[0].entry.get("require_registration_id")
            if (not entries.nonempty(recorded_id)
                    or registration_id not in (None, recorded_id)):
                raise ModelAuthorizationError("The ChatGPT account for this turn could not be verified.")
            registration_id = recorded_id
        name = timeline.turn_model(records, self.primary_name)
        if name == getattr(self.model, "name", None):
            model = self.model
        elif name == self.primary_name:
            model = self.main_model
        else:
            model = self.fallback(name) if self.fallback is not None else None
        if model is None or model.name != name:
            raise entries.UnsupportedCondition(f"This turn cannot resume with {name}.")
        admit = getattr(model, "admit_resume", None)
        if admit is not None:
            registration_id = admit(registration_id)
        self.model = model
        return registration_id

    def run_turn(self, question):
        return self.run(self.open_turn(question))

    @prompts.continuing
    def resume(self, inbox=None, control=None, *, steers=None, registration_id=None):
        """Repair an unfinished turn, returning it ready for run()."""
        records = self.log.unfinished_turn()
        if not records:
            raise ValueError("no open turn to resume")
        user = records[0].entry
        if inbox is not None and user.get("inbox") != inbox:
            raise ValueError("the queued message is not the log's open turn")
        cut_at = records[-1].time
        recorded_stop = timeline.recorded_stop(records)
        fresh_end = timeline.ended_fresh(records)
        answer = timeline.final_answer(records)
        if answer is None:
            answer = fresh_end
        if answer is not None and fresh_end is None and recorded_stop is None:
            if steers is None and control is not None:
                steers = tuple(control.steers())
        continues = answer is None or bool(steers)
        if continues and fresh_end is None and recorded_stop is None:
            registration_id = self.restore_turn_model(records, registration_id=registration_id)
        if answer is None and recorded_stop is None:
            # What the hooks add, before repair writes anything: the files
            # this turn touched that changed while it was cut off, say
            extra = self.hooks.collect("resumed", self, records)
            text = timeline.restart_note(records, extra=extra)
            self.close_dangling_calls(replay.UNKNOWN, "unknown", recorded_at=cut_at)
            lost = timeline.lost_reply(self.log.unfinished_turn(), current_turn=True)
            if lost is not None:
                self.write_reply(lost.entry, recorded_at=cut_at)
            self.write("note", kind="restarted", text=text)
        elif continues and fresh_end is None and recorded_stop is None:
            self.write("note", kind="restarted", text=timeline.restart_note(records))
        number = max((r.entry.get("step", 0) for r in records), default=0)
        turn = Turn(
            self, attribution.delivered_text(user), user.get("inbox"),
            user.get("source"), number,
            control=control, opened_at=user.created_at,
        )
        before, waited = timeline.turn_times(records)
        turn.started -= before
        turn.waiting = waited
        turn.answer = answer
        turn.reply_schema = replies.schema_of(records)
        turn.cut_past_its_end = fresh_end is not None
        turn.resume_steers = steers if answer is not None else None
        turn.registration_id = registration_id
        if answer is not None or recorded_stop is not None:
            turn.recovery_at = cut_at
            turn.recovery_seconds = before
        if recorded_stop is not None:
            failure = recorded_stop.entry
            if timeline.is_consent_quota(failure):
                stop = self.quota_stop(turn, failure.get("model_failure") or {})
                turn.outcome, turn.detail = stop.outcome, stop.detail
            elif timeline.is_blocked_approval_stop(failure):
                pending_ask = timeline.blocked_pending_ask(records)
                turn.outcome = "blocked_on_approval"
                turn.pending_ask = pending_ask
                turn.detail = (
                    pending_ask.get("why")
                    if isinstance(pending_ask, dict) else None
                )
            else:
                stop = self.compaction_stop(turn, failure)
                turn.outcome, turn.detail = stop.outcome, stop.detail
        if answer is not None:
            turn.reply = next((r.entry.get("reply") for r in reversed(records)
                               if entries.has(r.entry, "assistant_reply")), None)
        return turn

    def run(self, turn):
        with prompts.using(turn.prompt_documents, inputs=turn.prompt_inputs):
            return self._run(turn)

    def _run(self, turn):
        """Step until answered, stopped or parked. Record crashes, then re-raise
        them. A parked turn returns "waiting" with no turn_end."""
        if turn.outcome is not None:
            self.record_turn_end(turn)
            return turn.outcome
        try:
            self.hooks.notify("turn_start", turn)
            if turn.control is not None:
                turn.control.check()
            self.reconcile_results()
            stop = None
            if turn.unpark is not None:
                stop = self.finish_parked(turn)
            elif turn.answer is not None:
                if turn.cut_past_its_end or not turn.resume_steers:
                    stop = self.finish_answer(turn)
                else:
                    turn.recovery_at = None
            while stop is None:
                turn.number += 1
                stop = self.run_step(Step(turn, turn.number))
            turn.outcome, turn.detail = stop.outcome, stop.detail
        except Parked:
            turn.outcome = "waiting"
            self.hooks.notify("turn_parked", turn)
        except BlockedOnApproval as blocked:
            turn.outcome = "blocked_on_approval"
            turn.detail = blocked.pending_ask.get("why")
            turn.pending_ask = blocked.pending_ask
            closed_count = self.close_dangling_for_end(
                turn,
                "Not run: blocked on approval (returned to caller).",
                extra_fields={
                    "blocked_on_approval": True,
                    "pending_ask": blocked.pending_ask,
                },
            )
            if not closed_count:
                self.write(
                    "note",
                    kind="blocked_on_approval",
                    text=prompts.PROMPTS.notice("blocked"),
                    pending_ask=blocked.pending_ask,
                )
        except QuotaExhausted as error:
            self.quota_stop(turn, error.report)
        except KeyboardInterrupt as error:
            outcome, detail = "interrupted", "Ctrl+C"
            if isinstance(error, Stopped):
                outcome = error.outcome
                if outcome is None and turn.control is not None:
                    outcome = turn.control.stop_outcome
                outcome = outcome or "interrupted"
                detail = error.detail
                if detail is None and turn.control is not None:
                    detail = turn.control.stop_detail
            elif turn.control is not None and turn.control.stop.is_set():
                outcome = turn.control.stop_outcome or "interrupted"
                detail = turn.control.stop_detail
            turn.outcome, turn.detail = outcome, detail
            if turn.control is not None and turn.control.stop_actor is not None:
                turn.actor = turn.control.stop_actor
            self.close_dangling_for_end(turn)
            # Otherwise the model thinks the unfinished task went fine
            extra = self.hooks.collect("interrupted", self)
            note = prompts.PROMPTS.notice("timed_out" if outcome == "timed_out" else "interrupted")
            self.write("note", kind="interrupted", text=note + extra)
            self.take_steers(turn)
        except BaseException:
            turn.outcome, turn.detail, turn.error = "crashed", None, traceback.format_exc()
            self.close_dangling_for_end(turn, CRASHED_FIRST)
            raise
        finally:
            self.active_step = None
            if turn.outcome != "waiting":
                self.record_turn_end(turn)
        return turn.outcome

    def record_turn_end(self, turn):
        turn.errors = self.hooks.take_errors()
        self.hooks.notify("turn_end", turn)
        turn.errors += self.hooks.take_errors()
        fields = turn.record()
        unresolved = getattr(turn, "unresolved_calls", ())
        if unresolved:
            fields["unresolved_calls"] = unresolved
        if self.write_turn_end is not None:
            self.write_turn_end(self, fields)
        else:
            self.write("turn_end", **fields)
        if unresolved:
            self.restore_entries(self.log.branch())

    def describe_answer(self, turn):
        if turn.reply_schema is None:
            return
        for record in reversed(self.log.unfinished_turn()):
            if entries.has(record.entry, "context_boundary"):
                break
            if entries.has(record.entry, "note") and record.entry.get("kind") in ("reply_schema", "reply_repair"):
                return
        self.write("note", kind="reply_schema", text=prompts.PROMPTS.notice(
            "reply_schema", schema=replies.describe(turn.reply_schema),
        ))

    def finish_answer(self, turn):
        if turn.reply_schema is None:
            return Stop("answered", None)
        data, problem = replies.parse(turn.answer, turn.reply_schema)
        if problem is None:
            turn.reply = {"data": data}
            return Stop("answered", None)
        turn.answer = turn.reply = turn.recovery_at = None
        if any(entries.has(r.entry, "note") and r.entry.get("kind") == "reply_repair"
               for r in self.log.unfinished_turn()):
            turn.error = "reply_invalid"
            return Stop("failed", problem)
        self.write("note", kind="reply_repair", text=prompts.PROMPTS.notice(
            "reply_repair", problem=problem, schema=replies.describe(turn.reply_schema),
        ))
        return None

    def run_step(self, step):
        """One model call plus its tool calls. Returns a Stop, or None."""
        stop = self.call_with_retries(step)
        if stop is not None:
            return stop
        reply = step.reply
        if reply.entry is not None and reply.entry.entries:
            updated = self.hooks.pipe("assistant_entry", reply.entry, self)
            if updated is not None and updated is not reply.entry:
                entries.ensure_executable(updated, tool_namespace=step.tool_namespace)
                reply.entry = updated
        step.read_reply()
        fields = step.assistant_record()
        if getattr(reply, "billed_dollars", None) is not None:
            fields["billed_dollars"] = reply.billed_dollars
        # A later directory refresh must not reprice an earlier turn.
        if hasattr(reply, "price"):
            fields["price"] = reply.price
        if self.model is not self.main_model:
            # Each fallback call keeps the rates of the route that made it.
            fields["fallback"] = self.model.name
            price = getattr(reply, "price", getattr(self.model, "price", None))
            fields["billing"] = getattr(self.model, "billing", "api")
            fields["price"] = price
            fields["reference_price"] = getattr(self.model, "reference_price", price)
        self.write("assistant", **fields)
        bad_calls = bool(step.calls) and all(c.error for c in step.calls)
        step.malformed = step.cut_off or bad_calls or step.empty
        stop = self.run_calls(
            step, step.calls, lambda: self.hooks.notify("after_model", step)
        )
        if step.turn.reply_schema is not None and not step.calls and (step.cut_off or step.empty):
            step.turn.answer = None
            return self.finish_answer(step.turn)
        if step.cut_off:
            self.write("note", kind="cut_off", text=prompts.PROMPTS.notice("cut_off"))
        elif step.empty:
            self.write("note", kind="empty", text=prompts.PROMPTS.notice("empty"))
        elif not step.calls:
            # No tool call means the model is answering
            step.turn.answer = reply.content
            step.turn.reply = None
            if step.turn.control is not None:
                if step.turn.control.steers():
                    return None
            return self.finish_answer(step.turn)
        return stop

    def run_calls(self, step, calls, first):
        """`first()`, then each call in order, then the step record and step_end's
        decision. A parked call leaves the step open: no record until it ends.

        Calls next to each other that may run side by side
        (the "side_by_side" trait and allows_side_by_side hooks: a read, a
        search, a fetch from the internet, none of which asks) are decided
        one by one, run together,
        and answered in their order; the same call twice waits for the
        first, as the repeat guard holds it back. Every other call runs
        alone, in its place."""
        self.active_step = step
        parked = False
        together = []
        try:
            first()
            for call in calls:
                if self.goes_side_by_side(call, together):
                    # Those before it run first if it parks after all
                    self.decide(call, before_park=lambda: self.run_together(
                        together))
                    together.append(call)
                    continue
                self.run_together(together)
                self.run_call(call)
            self.run_together(together)
        except (Parked, BlockedOnApproval):
            parked = True
            raise
        finally:
            # Also on Ctrl+C, so an interrupted step is still logged
            if not parked:
                step.seconds = time.monotonic() - step.started
                step.errors = self.hooks.take_errors()
                stop = self.hooks.decide("step_end", step)
                step.errors += self.hooks.take_errors()
                self.write("step", **step.record())
        if stop and stop.outcome == "answered" and step.content:
            step.turn.reply = step.legacy_reply
            step.turn.answer = step.content
        return stop

    def call_with_retries(self, step):
        """Call the model, retrying while a hook says Retry."""
        retry_scope = getattr(self.model, "retry_scope", nullcontext)
        with retry_scope():
            return self._call_model_attempts(step)

    def _call_model_attempts(self, step):
        attempt = 0
        while True:
            if step.turn.control is not None:
                step.turn.control.check()
                self.take_steers(step.turn)
            stop = self.hooks.decide("before_model", step)
            if isinstance(stop, ModelAsk):
                if self.tool_context.get("ask_policy") == "return_to_caller":
                    pending_ask = {
                        "id": f"ask-{secrets.token_hex(16)}",
                        "tool": "",
                        "call_id": None,
                        "command": stop.command,
                        "kind": "permission",
                        "why": stop.why,
                        "reason": "",
                        "about": stop.about,
                        "requires_user": True,
                        "choices": choices(stop.notes),
                        "choice_labels": None,
                    }
                    raise BlockedOnApproval(pending_ask)
                self.park_turn(
                    step.turn, ask=f"ask-{secrets.token_hex(16)}", step=step.number,
                    call="", tool="", command=stop.command, why=stop.why,
                    reason="", about=stop.about,
                    notes={**stop.notes, "before_model": True},
                    choices=choices(stop.notes),
                )
            if stop is not None:
                return stop
            try:
                self.describe_answer(step.turn)
                reply = self.call_model(step)
                if isinstance(reply, Stop):
                    return reply
                step.reply = reply
            except InvalidHistory as error:
                return Stop("failed", str(error))
            except model_errors() as e:
                report = self.model_request_failure(e, "generate_reply")
                if is_quota_exhausted(e):
                    return self.quota_stop(step.turn, report)
                if isinstance(e, InterruptedStream):
                    step.turn.model_failure = {**report, "next_action": "stop"}
                    return Stop("model_error", failure_text(report))
                if isinstance(e, ModelAuthorizationError):
                    step.turn.disposition = timeline.AUTHORIZATION_DENIED
                    step.turn.model_failure = {**report, "next_action": "stop"}
                    return Stop("failed", f"{type(e).__name__}: {failure_text(report)}")
                retry = self.hooks.decide(
                    "model_error", ModelFailure(step, e, attempt),
                )
                spare = self.spare_model() if retry is None else None
                if spare is not None:
                    self.use_fallback(e, spare, report)
                    attempt = 0
                    continue
                if retry is None:
                    step.turn.model_failure = {**report, "next_action": "stop"}
                    return Stop("model_error", f"{type(e).__name__}: "
                                f"{failure_text(report)}")
                # A watcher sees the retry as soon as it is scheduled.
                self.write(
                    "retry", step=step.number, retry=attempt + 1,
                    error=failure_text(report),
                    delay=round(retry.delay, 1),
                    model_failure={**report, "next_action": "retry"},
                )
                if step.turn.control is None:
                    time.sleep(retry.delay)
                else:
                    step.turn.control.stop.wait(retry.delay)
                attempt += 1
                continue
            step.retries = attempt
            self.prompt_tokens = step.reply.prompt_tokens
            return None

    def take_steers(self, turn):
        if turn.control is None:
            return
        steers = turn.resume_steers if turn.resume_steers is not None else turn.control.steers()
        turn.resume_steers = None
        for steer in steers:
            fields = attribution.steer_fields(steer)
            if turn.inbox:
                fields["turn_inbox"] = turn.inbox
            if steer.get("reply_to") is None:
                fields = self.with_turn_input_entries(fields)
            fields = self.fitted(fields)
            turn.control.deliver(steer, lambda: self.write("user", **fields))

    def with_turn_input_entries(self, fields):
        source = fields.get("source")
        if fields.get("reply_to") is not None or not (
            source is None or attribution.is_user_source(source) or source == "mcp"
        ):
            return fields
        children = tuple(fields.get("entries") or ())
        if any(entries.has(child, "skill_loaded") for child in children):
            return fields
        collected = self.hooks.collect_entries("turn_input_entries", self, fields["text"], source)
        return {**fields, "entries": (*children, *collected)} if collected else fields

    def fitted(self, fields):
        """A user record's fields, a notice's text fitted by the hooks first
        (one past its share goes to a file), and marked `left_behind` when the
        record its sender started from (`started_from_seq`) is off the current branch:
        a rewind left it behind."""
        if not attribution.is_notice(fields):
            return fields
        fields = {**fields, "text": self.hooks.pipe("notice", fields["text"], self)}
        started_from = fields.get("started_from_seq")
        if started_from is not None and started_from not in {
            record.seq for record in self.log.branch()
        }:
            fields["left_behind"] = True
        return fields

    def call_model(self, step):
        """One streamed model call (core/llm.py, complete), on every path with
        the clock on the model's silence. With a server's control, a stop
        abandons the reply at once, so it never writes to the session, and
        each chunk's draft goes out to the server's watchers; a draft is
        never a record."""
        control = step.turn.control
        check = on_delta = None
        if control is not None:
            check = control.check

            def on_delta(draft):
                control.draft(step.number, draft)

        conversation = self.entries
        schemas = self.tool_schemas()
        step.prepared_request = None
        step.native_media_count = 0
        step.native_media_tokens = 0
        stop = self.hooks.decide("before_model_request", step, conversation, schemas)
        if stop is not None:
            return stop
        output = {}
        if step.max_output_tokens is not None:
            output["max_output_tokens"] = step.max_output_tokens
        if step.prepared_request is not None:
            output["prepared"] = step.prepared_request
        return self.model.call(
            conversation, schemas, check=check, on_delta=on_delta, **output,
        )

    def run_call(self, call, approved=None):
        """Answer one tool call: its error, a denial, or the tool's result.

        `approved`: a parked call the user said yes to, with the remark for the
        model; approve isn't asked again, but before_tool checks it again.
        """
        if self.decide(call, approved):
            if call.turn.control is not None:
                call.turn.control.check()
            self.take_answer(call, self.execute(call))
        self.answer(call)

    def decide(self, call, approved=None, before_park=None):
        """Whether the call runs: every check, then its approver; a malformed
        call gets its error and a denied one its reason, and neither runs. A
        call that asks parks the turn here, `before_park()` first.
        `approved`: as run_call's."""
        if call.turn.control is not None:
            call.turn.control.check()
        if call.error:
            call.result = call.error
            return False
        if call.tool_entry is not tools.entry_of(call.name):
            call.result = tools.TOOL_CHANGED
            call.denied = True
            return False
        if not tools.allowed_in_context(call.tool_entry, self.tool_context):
            call.result = "This tool is outside the agent’s available tools."
            call.denied = True
            return False
        decision = self.hooks.decide("before_tool", call)
        from_approve = False
        # The human is only asked about calls every check let through
        if not isinstance(decision, Deny) and approved is None:
            decision = self.hooks.decide("approve", call)
            from_approve = True
        if isinstance(decision, Park):
            if before_park is not None:
                before_park()
            if self.tool_context.get("ask_policy") == "return_to_caller":
                self.block_on_approval(call, decision)
            self.park(call, decision)
        if isinstance(decision, Deny):
            if (
                from_approve
                and call.notes.get("soft_limit_fallback")
                and not call.notes.get("rule")
            ):
                call.notes["soft_limit_declined"] = True
                return True
            call.denied, call.result = True, decision.reason
            return False
        if approved:
            call.remarks.append(approved)
        return True

    def take_answer(self, call, answer):
        """The tool's Result as the call's: its entries, fields and text as the
        log keeps it, one past its share in a file (the tool_result pipe),
        the hooks' remarks below."""
        call.fields, call.failed = answer.fields, answer.failed
        call.entries = answer.entries
        call.keep_in_context = answer.keep_in_context
        call.result = self.hooks.pipe("tool_result", answer.text, call)
        # Where its output starts, while the text is the tool's own
        if answer.head and call.result == answer.text:
            call.output_at = len(answer.head)
        if call.remarks:
            call.result += "\n\n" + "\n".join(call.remarks)

    def answer(self, call):
        """The call's record written, and the hooks told it ended."""
        self.write("tool", **call.record())
        self.hooks.notify("after_tool", call)

    def goes_side_by_side(self, call, together):
        """Whether the call joins the calls before it that run side by side:
        well formed, its tool carries `side_by_side`, no hook vetoes parallel
        execution, and not the same call as one of them."""
        return (not call.error
                and tools.entry_has_trait(call.tool_entry, "side_by_side", call.args)
                and self.hooks.allows("allows_side_by_side", call)
                and all(other.key != call.key for other in together))

    def run_together(self, calls):
        """Run the calls decided to run side by side, then answer each in
        their order; the list is emptied. A stop reaches every call in
        flight (each tool watches the turn's stop, as one running alone
        does); once all have returned, each is answered, an interrupted one
        as execute answers it, and the stop goes on."""
        batch, calls[:] = list(calls), []
        running = [call for call in batch if not call.denied and not call.error]
        outcomes = {}
        if len(running) == 1:
            call = running[0]
            if call.turn.control is not None:
                call.turn.control.check()
            outcomes[call.id] = self.run_tool(call)
        elif running:
            with ThreadPoolExecutor(
                max_workers=min(len(running), SIDE_BY_SIDE_MOST),
                thread_name_prefix="side-by-side",
            ) as pool:
                futures = {call.id: pool.submit(copy_context().run, self.run_tool, call)
                           for call in running}
            outcomes = {cid: future.result() for cid, future in futures.items()}
        stopped = None
        quota = None
        for call in batch:
            outcome = outcomes.get(call.id)
            if isinstance(outcome, KeyboardInterrupt):
                self.interrupted_call(call, outcome)
                stopped = stopped or outcome
                continue
            if isinstance(outcome, QuotaExhausted):
                self.quota_call(call, outcome)
                quota = quota or outcome
                continue
            if outcome is not None:
                self.take_answer(call, outcome)
            self.answer(call)
        if quota is not None:
            raise quota
        if stopped is not None:
            raise stopped

    def run_tool(self, call):
        """Return the result or stop to the thread that commits the batch."""
        call.ran = True
        call.started_at = time.monotonic()
        try:
            return tools.run(call.name, call.args, self.call_context(call),
                             expected_entry=call.tool_entry)
        except (KeyboardInterrupt, QuotaExhausted) as error:
            return error

    def block_on_approval(self, call, decision):
        """Return an approval ask cleanly to the caller instead of parking the session."""
        command = tools.summary(call.name, call.args, call.arguments)
        reason = decision.reason or str(call.args.get("reason") or "").strip()
        is_question = isinstance(decision, Question)
        pending_ask = {
            "id": f"ask-{secrets.token_hex(16)}",
            "tool": call.name,
            "call_id": call.id,
            "command": command,
            "kind": decision.kind if is_question else "permission",
            "why": decision.why,
            "reason": reason,
            "about": decision.about,
            "requires_user": bool(attribution.requires_user({"notes": call.notes})),
            "choices": list(decision.labels) if is_question else choices(call.notes),
            "choice_labels": dict(decision.labels) if is_question else None,
        }
        raise BlockedOnApproval(pending_ask)

    def park(self, call, decision):
        """Write the call's `ask` record and stop the turn there, its parts
        kept apart: the reason the user reads (the approver's, else the agent's
        own `reason` argument; "" for none) and, where the rule says it,
        what the ask is about. `why`, the rule's words with the reason, is
        what the models that answer or hear of the ask read."""
        command = tools.summary(call.name, call.args, call.arguments)
        asked = {}
        if decision.about is not None:
            asked["about"] = decision.about
        if isinstance(decision, Question):
            asked["kind"] = decision.kind
            asked["choice_labels"] = decision.labels
            if decision.storage_notice is not None:
                asked["storage_notice"] = decision.storage_notice
        reason = decision.reason or str(call.args.get("reason") or "").strip()
        self.park_turn(
            call.turn, ask=f"ask-{secrets.token_hex(16)}", step=call.step.number,
            call=call.id, tool=call.name, command=command, why=decision.why,
            reason=reason, notes=call.notes,
            choices=(list(decision.labels) if isinstance(decision, Question)
                     else choices(call.notes)),
            arguments=call.arguments,
            **asked,
        )

    def park_turn(self, turn, **fields):
        def write():
            return self.write("ask", **fields)

        record = write() if turn.control is None else turn.control.write_ask(write)
        raise Parked(record)

    def turn_from_ask(self, pending, parked, control):
        """The parked turn and its time waiting for this reply."""
        user = pending[0].entry
        asked = datetime.fromisoformat(parked.time)
        waited = (timeline.clock_for(datetime.now(), parked.time) - asked).total_seconds()
        before, earlier = timeline.turn_times(pending, end_at=parked.time)
        turn = Turn(
            self, attribution.delivered_text(user), user.get("inbox"),
            user.get("source"), parked.entry.get("step"),
            control=control, opened_at=user.created_at,
        )
        # Count wall time from the first question and exclude every wait from agent time.
        turn.reply_schema = replies.schema_of(pending)
        if parked.entry.get("kind") == "observation":
            # Event waits count against active wall time. Only a human pause stops that clock.
            watch = parked.entry.get("notes")["observation"]
            before = earlier + watch["active_seconds"] + max(0, time.time() - watch["started_at"])
            waited = 0.0
        turn.started -= before + waited
        turn.waiting = waited + earlier
        return turn, waited

    @prompts.continuing
    def end_parked_for_quota(
        self, pending, parked, report, *, reply_id, source, text, child_entries=(),
    ):
        """End the turn when reading the user's reply reached the model quota."""
        turn, waited = self.turn_from_ask(pending, parked, control=None)
        turn.model_failure = {**report, "next_action": "stop"}
        # The reply is consumed before closing any tool call, even if we crash.
        self.write(
            "answer", ask=parked.entry.id, inbox=reply_id, source=source, text=text,
            entries=child_entries,
            waited=round(waited, 1), outcome="quota_exhausted", model_failure=turn.model_failure,
        )
        self.quota_stop(turn, turn.model_failure)
        return self.run(turn)

    def saved_parked_reply(self, pending, parked):
        """Verify a waiting tool call's saved author and namespace before consent."""
        if (parked.entry.get("notes") or {}).get("before_model"):
            return None
        assistant = next(
            r for r in pending
            if entries.has(r.entry, "assistant_reply") and r.entry.get("step")
            == parked.entry.get("step")
        )
        saved_reply = assistant.entry
        author = saved_reply.get("fallback") or self.primary_name
        entries.ensure_executable(replace(saved_reply, fields=None),
                                  tool_namespace=self.tool_namespace(author))
        return assistant

    @prompts.continuing
    def reply(self, fields, control=None, *, admitted=False, assistant=None):
        """Take the reply to the parked call: write the `answer` record and return
        the turn, ready for run() to finish the call's step and go on.

        `fields`: ask (its id), yes (a plain yes, from the consent check), inbox,
        source, text, consent (the check's verdict or None).
        """
        pending = self.log.unfinished_turn()
        parked = timeline.parked_ask(pending, current_turn=True)
        if parked is None or parked.entry.id != fields["ask"]:
            raise ValueError(f"no open ask {fields['ask']!r} in this session")
        ask = parked.entry
        notes = ask.get("notes") or {}
        fields = {**fields, "question_text": ask.get("command")}
        if kind := ask.get("kind"):
            fields["kind"] = kind
        if attribution.requires_user(ask):
            actor = fields.get("actor")
            allowed = (
                attribution.is_user_actor(actor)
                if actor is not None
                else attribution.is_user_source(fields.get("source"))
            )
            if not allowed:
                raise ValueError("this change needs an answer from the user")
            if notes.get("requires_choice"):
                fields["yes"] = fields.get("choice") == "yes"
            if fields.get("choice") in ("yes", "no"):
                fields["decision"] = ("approve" if fields["choice"] == "yes"
                                      else "decline")
        if (not fields.get("yes") and fields.get("choice") != NO
                and ask.get("kind", "permission") == "permission"
                and not notes.get("before_model")):
            fields["as_message"] = True
        turn, waited = self.turn_from_ask(pending, parked, control)
        step_number = turn.number
        if not admitted:
            turn.registration_id = self.restore_turn_model(pending)
        if notes.get("before_model"):
            self.write("answer", call="", waited=round(waited, 1), **fields)
            return turn
        if assistant is None:
            assistant = self.saved_parked_reply(pending, parked)
        saved_reply = assistant.entry
        author = saved_reply.get("fallback") or self.primary_name
        step = Step(turn, step_number, author=author)
        step.content = entries.project(saved_reply)
        step.legacy_reply = saved_reply.get("reply")
        step.calls = [Call(step, raw) for raw in replay.calls(assistant)]
        answered = {replay.result_target(r) for r in pending
                    if entries.has(r.entry, "tool_result")}
        target = entries.linked_to(ask, "asks_about")
        index = next(i for i, c in enumerate(step.calls) if c.id == target)
        call = step.calls[index]
        if "arguments" in (ask.fields or {}):
            call.set_arguments(ask.get("arguments"))
        call.notes.update(entries.thaw(notes))
        later = [c for c in step.calls[index + 1:] if c.id not in answered]
        # Written once the step is rebuilt, so the log never holds an answer the
        # turn couldn't act on
        answer = self.write("answer", call=target, waited=round(waited, 1), **fields)
        turn.unpark = (step, call, later, {**fields, "waited": waited}, answer.entry)
        return turn

    def finish_parked(self, turn):
        """Finish a parked step. A question records its answer before later
        calls. On permission yes the call runs (before_tool checks it again)
        and so do the calls after it; on the box's No
        it is declined, the rest are closed unstarted, and the turn ends;
        otherwise the call gets CANCELLED, the rest are closed unstarted, and
        the reply joins the turn."""
        step, call, later, fields, receipt = turn.unpark
        turn.unpark = None
        rule_notes = call.notes.get("rule") if isinstance(call.notes.get("rule"), Mapping) else {}
        needs_user = bool(
            call.notes.get("requires_user")
            or rule_notes.get("requires_user")
        )
        if needs_user:
            actor = fields.get("actor")
            allowed = (
                attribution.is_user_actor(actor)
                if actor is not None
                else attribution.is_user_source(fields.get("source"))
            )
            if not allowed:
                raise ValueError("this change needs an answer from the user")
        answer_choice, text = fields.get("choice"), fields["text"]
        if "observation" in call.notes:
            def observed():
                call.ran = True
                self.take_answer(call, tools.Result(text))
                self.answer(call)

            return self.run_calls(step, later, observed)
        if "private_input" in call.notes:
            def private_answered():
                call.ran = answer_choice == "yes"
                results = self.tool_context.get("private_input_results", {})
                call.result = results.get(answer_choice, text)
                self.answer(call)

            return self.run_calls(step, later, private_answered)
        if "question" in call.notes:
            def answered_question():
                labels = call.notes["question"]["choice_labels"]
                answer = labels.get(answer_choice, text)
                call.result = attribution.question_result(receipt, answer)
                call.ran = True
                self.answer(call)

            return self.run_calls(step, later, answered_question)
        if answer_choice == NO:
            if (
                call.notes.get("soft_limit_fallback")
                and not any(
                    call.notes.get(name)
                    for name in ("rule", "permission")
                )
            ):
                call.notes["soft_limit_declined"] = True
                return self.run_calls(
                    step, later, lambda: self.run_call(call, approved="")
                )

            def decline():
                call.result, call.denied = DECLINED_STOP, True
                self.write("tool", **call.record())
                self.hooks.notify("after_tool", call)
                self.close_dangling_calls(NOT_ASKED, "not_started")

            self.run_calls(step, [], decline)
            return Stop("declined", "the user said no")
        if fields["yes"]:
            waited = fields["waited"]
            remark = APPROVED
            if waited >= 60:
                remark = APPROVED_LATE.format(waited=duration(waited))
            return self.run_calls(
                step, later, lambda: self.run_call(call, approved=remark)
            )

        def cancel():
            call.result, call.notes["cancelled"] = CANCELLED, True
            self.write("tool", **call.record())
            self.hooks.notify("after_tool", call)
            self.close_dangling_calls(NOT_ASKED, "not_started")

        return self.run_calls(step, [], cancel)

    def write_reply(self, answer, *, recorded_at=None):
        """A reply that wasn't a yes joins the turn as the user's message."""
        fields = {
            "text": answer.get("text"), "steer": True, "inbox": answer.get("inbox"),
        }
        if (source := answer.get("source")) is not None:
            fields["source"] = source
        if (actor := answer.get("actor")) is not None:
            fields["actor"] = actor
        if answer.entries:
            fields["entries"] = answer.entries
        self.write("user", time=recorded_at, **fields)

    def call_context(self, call):
        """What the call's tool gets besides its arguments: the session's
        tool context, the call's own notes (where a file tool puts what it
        changed), the turn's words, and the turn's stop and steers."""
        context = {**self.tool_context, "notes": call.notes, "inbox": call.turn.inbox}
        context["request"] = call.turn.question
        context["idempotency_key"] = f"{call.turn.inbox}:{call.id}"
        if call.turn.control is not None:
            context["stop"] = call.turn.control.stop
            # What has come for the turn and waits for its next step,
            # for a call that holds the turn until something does
            context["steers"] = call.turn.control.steers
        return context

    def execute(self, call):
        """The call run: its tool's Result (core/tools.py)."""
        outcome = self.run_tool(call)
        if isinstance(outcome, tools.Observation):
            watch = dict(outcome.fields, active_seconds=call.turn.agent_seconds(), started_at=time.time())
            remaining = self.tool_context.get("remaining_timeout_seconds")
            if remaining is not None and (seconds := remaining()) is not None:
                watch["deadline"] = min(watch["deadline"], time.time() + seconds)
            call.notes["observation"] = watch
            self.park_turn(
                call.turn, ask=f"event-{secrets.token_hex(16)}", step=call.step.number,
                call=call.id, tool=call.name, command=tools.summary(call.name, call.args, call.arguments),
                kind="observation", notes=call.notes, arguments=call.arguments, choices=[],
                choice_labels={}, why="", reason="",
            )
        if isinstance(outcome, KeyboardInterrupt):
            self.interrupted_call(call, outcome)
            raise outcome
        if isinstance(outcome, QuotaExhausted):
            self.quota_call(call, outcome)
            raise outcome
        return outcome

    def quota_call(self, call, error):
        self.take_answer(call, tools.Result(f"Model quota exhausted. {error}", failed=True))
        self.answer(call)

    def interrupted_call(self, call, error):
        """A call a stop cut off while it ran, answered so."""
        call.failed = True
        call.result = (
            f"Interrupted by the user while running, after "
            f"{time.monotonic() - call.started_at:.1f} s. It may have partly "
            "run, so its outcome is unknown."
        )
        call.result += getattr(error, "output_detail", "")
        self.answer(call)

    def close_dangling_for_end(self, turn, result=NOT_STARTED, *, recorded_at=None,
                               extra_fields=None):
        """Keep the turn's outcome and any unwritten closures when cleanup fails."""
        step = self.active_step
        ran_calls = (
            {(step.number, call.id) for call in step.calls if call.ran}
            if step is not None and step.turn is turn else ()
        )
        pending = {}
        try:
            return self.close_dangling_calls(
                result, recorded_at=recorded_at, ran_calls=ran_calls,
                pending=pending, extra_fields=extra_fields,
            )
        except Exception:
            error = traceback.format_exc(chain=False)
            turn.error = f"{turn.error}\n{error}" if turn.error else error
            turn.unresolved_calls = tuple(
                {"call": fields["call"], "closed": fields.get("closed"),
                 **({"result": result} if fields.get("closed") == "not_started" else {})}
                for fields in pending.values()
            )
            return 0

    def close_dangling_calls(self, result=NOT_STARTED, closed="not_started", *,
                             recorded_at=None, ran_calls=(), pending=None,
                             extra_fields=None):
        """Close calls without results and leave failed writes in pending."""
        if pending is None:
            pending = {}
        for fields in timeline.closing_results(self.log.unfinished_turn(), result, closed):
            key = fields["step"], fields["call"]
            if key in ran_calls and "closed" in fields:
                fields.update(result=replay.UNKNOWN, closed="unknown")
            pending[key] = fields
        written = 0
        for key, fields in tuple(pending.items()):
            merged = (
                {**fields, **extra_fields}
                if extra_fields and written == 0 else fields
            )
            self.write("tool", time=recorded_at, **merged)
            del pending[key]
            written += 1
        return written


def duration(seconds):
    """63 minutes, 2 hours, 3 days: how long an ask waited, for the model."""
    minutes = int(seconds // 60)
    for size, unit in ((1440, "day"), (60, "hour"), (1, "minute")):
        if minutes >= size * (2 if size > 1 else 1):
            count = minutes // size
            return f"{count} {unit}{'' if count == 1 else 's'}"
    return f"{int(seconds)} seconds"
