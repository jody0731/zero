"""Turn execution, resumption, and recovery from the session log."""

import json
import os
import threading
import time
import traceback
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path
from types import MappingProxyType

import paths as zero_paths
from core import attribution, entries, replay, timeline
from core.asking import NO, PARK
from core.control import Control
from core.llm import ModelAuthorizationError, QuotaExhausted, UnsupportedModelRequest, failure_text
from core.loop import Session
from core.prompts import PROMPTS
from server import rebuild
from server.admission import picked
from server.rebuild import FAILED
from server.services import Principal, Refused
from server.session_actions import (
    EFFORT_RESETS, SWITCH_ACTORS, SWITCH_FROM, _check_principal_ceiling,
    effort_reset_text, pending_switch, title,
)
from sessions import repair
from sessions.lock import Busy
from sessions.log import DamagedLog, fresh_log

MAX_RESUMES = 3


def _row_ceiling_problem(ceiling, *, mode, network, context):
    """Check a persisted inbox row's caller ceiling against actual execution pins."""
    if not isinstance(ceiling, dict):
        return None
    principal = Principal(
        max_mode=ceiling.get("max_mode"),
        max_network=ceiling.get("max_network"),
    )
    return _check_principal_ceiling(
        principal, mode=mode, network=network, context=context,
    )


def _payload_entries(payload):
    """Reconstruct child entries (e.g. attachments/file) from an inbox payload."""
    raw = payload.get("entries") if isinstance(payload, dict) else None
    if not raw:
        return ()
    return tuple(entries.Entry.from_dict(item, root=False) for item in raw)


def turn_registration_id(payload, pending):
    """The original account, checked against any surviving inbox copy."""
    name = "require_registration_id"
    logged = (pending[0].entry.fields or {}) if pending else {}
    if name not in logged and name not in payload:
        return None
    registration_id = logged.get(name, payload.get(name))
    if not entries.nonempty(registration_id) or (
        name in payload and registration_id != payload[name]
    ):
        raise Refused("The ChatGPT account for this turn could not be verified.")
    return registration_id


def switch_note(changes, session, *, actor=None):
    from core.prompts import PROMPTS

    who = "The user" if actor is None or attribution.is_user_actor(actor) else attribution.validate_actor(actor).label
    lines = session.hooks.collect("switched", session, changes)
    return PROMPTS.notice("switch", actor=who, changes=lines)


def has_established_log(info):
    return info is not None and (info["log_seq"] > 0 or bool(json.loads(info.get("forked_from") or "null")))


def needs_fork_ids(row):
    """Whether a fork row in SQLite is missing any expected ancestor cutoff or entry ID."""
    raw = row.get("forked_from")
    if not raw or raw == "{}":
        return False
    try:
        fork = json.loads(raw)
    except (TypeError, ValueError):
        return False
    if not isinstance(fork, dict) or not entries.nonempty(fork.get("session")):
        return False
    ids = fork.get("ancestor_cutoff_ids")
    cutoffs = fork.get("ancestor_cutoffs")
    if not isinstance(ids, dict) or not isinstance(cutoffs, dict):
        return True
    expected = {fork["session"]}
    ancestors = fork.get("ancestors")
    if isinstance(ancestors, list):
        expected.update(ancestor for ancestor in ancestors if entries.nonempty(ancestor))
    expected.update(ancestor for ancestor in cutoffs if entries.nonempty(ancestor))
    expected.update(ancestor for ancestor in ids if entries.nonempty(ancestor))
    return any(
        not entries.nonempty(ids.get(ancestor)) or ancestor not in cutoffs
        for ancestor in expected
    )


def terminal_index(records, inbox, owner_key=""):
    inherited = attribution.copied_through(records[0] if records else None)
    latest = None
    for index, opening in enumerate(rebuild.turn_openings(records)):
        record = records[index]
        if (record.seq > inherited and entries.has(record.entry, "turn_end")
                and record.entry.get("inbox") == inbox
                and attribution.entry_owner_key(opening.entry if opening else record.entry) == owner_key):
            latest = index
    return latest


def submitting_actor(row, payload=None):
    """A standalone end needs the owner that would have been on its opening."""
    owner = row.get("owner_key")
    if payload is None:
        payload = json.loads(row["payload"])
    actor = payload.get("actor")
    if actor and attribution.entry_owner_key({"actor": actor}) == (owner or ""):
        return actor
    if not owner:
        return attribution.DEFAULT_USER_ACTOR.to_dict()
    kind, identifier = owner.split(":", 1)
    return attribution.validate_actor({"kind": kind, "id": identifier}).to_dict()


def _matches_row_turn(entry, row):
    """Whether `entry` belongs to the same `(owner_key, inbox_id)` as `row`."""
    if entry.get("inbox") != row["id"]:
        return False
    return attribution.entry_owner_key(entry) == (row.get("owner_key") or "")


class TurnRunner:
    def __init__(self, runtime):
        self.runtime = runtime

    def check_log_tail(self, log, records, *, may_have_lost_header=False, info=None):
        """Send torn writes with a durable side effect through terminal repair."""
        sid = log.path.stem
        rebuild.check_modes(records)
        if timeline.pending_header_repair(records, sid) is not None:
            raise DamagedLog(f"unfinished header repair at {log.path}")
        if not records and may_have_lost_header:
            if info is None:
                info = self.runtime.store.session(sid)
            if has_established_log(info) or self.damaged_owner(sid) is not None:
                raise DamagedLog(f"lost session header at {log.path}")
        if not log.has_torn_tail():
            return
        if not records:
            if info is None:
                info = self.runtime.store.session(sid)
            if info is not None and (info["log_seq"] or info["state"] in ("running", "waiting")):
                raise DamagedLog(f"torn session header at {log.path}")

    def turn_records(self, log, *, may_have_lost_header=False, info=None):
        """The current branch and its open turn."""
        records = log.records()
        self.check_log_tail(log, records, may_have_lost_header=may_have_lost_header, info=info)
        return log.branch(), log.unfinished_turn()

    def required_registration(self, payload, pending, records, *, info):
        """A confined ChatGPT turn needs its own certification, including after recovery."""
        registration_id = turn_registration_id(payload, pending)
        if (registration_id is None and info.get("confinement")
                and (models := self.runtime.services.get("models")) is not None):
            selected = timeline.running_with(records) if pending else pending_switch(info)
            models.require_certified_registration(selected.get("model", info["model"]), None, None)
        return registration_id

    def adopt_logs(self):
        """Design rule 9: a log with no row (its database lost or replaced,
        a fork cut off between its log and its row, a log copied in) is
        listed again, its row made from its header (rebuild.adopted_row),
        its other rows then rebuilt from it as any log ahead of its rows
        is. A file that isn't a session's log is left alone."""
        runtime = self.runtime
        known = runtime.store.session_ids()
        # Reconcile staged fork logs before adoption: promote committed rows, drop pre-commit orphans.
        for staged in sorted(runtime.paths.sessions.glob(".*.fork.tmp")):
            child_sid = staged.name[1:].removesuffix(".fork.tmp")
            target = runtime.paths.sessions / f"{child_sid}.jsonl"
            if child_sid in known and not target.exists():
                try:
                    zero_paths.promote_file(staged, target)
                except OSError:
                    pass
            else:
                staged.unlink(missing_ok=True)
        for path in sorted(runtime.paths.sessions.glob("*.jsonl")):
            sid = path.stem
            # A model name can contain dots. Exclude only numbered backup suffixes.
            _, separator, suffix = sid.rpartition(".format-")
            if sid in known or (separator and suffix.isdecimal()):
                continue
            try:
                log = runtime.log(sid)
                header = log.first_record()
                if header is None or not entries.has(header.entry, "header"):
                    # Not a session's log
                    continue
                try:
                    records = log.records()
                except DamagedLog:
                    records = log.read_prefix().records
                rebuild.check_modes(records)
                row = rebuild.adopted_row(sid, records, title)
                if row is None:
                    continue
                runtime.store.add_session(sid, row)
                print(f"ZERO's server: listed {sid} again from its log "
                      "(it had no row)", flush=True)
            except timeline.UNOPENABLE_LOG_ERRORS:
                continue
            except Exception:
                traceback.print_exc()

    def rebuild_ahead(self):
        """Design rule 9: rebuild the rows of each session whose log is
        ahead of them (past its row's `log_seq`), from the log, under the
        session's lock: the kernel's (server/rebuild.py) and each service's,
        in one transaction. A session in step is only looked at: its log's
        last record, read from the end. A log with no row is adopted first.
        Return the session settings snapshots for the rest of boot repair."""
        runtime = self.runtime
        runtime.adopt_logs()
        services = [service.rebuild for service in runtime.services.values()]
        missing = {row["id"] for row in runtime.store.query(
            "SELECT id FROM sessions WHERE state IN ('running', 'waiting') "
            "AND NOT EXISTS (SELECT 1 FROM inbox WHERE session = sessions.id "
            "AND status = 'delivered')"
        )}
        for service in runtime.services.values():
            missing.update(service.stale_sessions())
        recovering = {}
        before_unfinished = set()
        for row in runtime.store.unfinished_rows():
            before_unfinished.add(row["arrival"])
            payload = json.loads(row["payload"])
            if row["status"] == "delivered" or row["kind"] == "stop" or payload.get("resuming"):
                owners = recovering.setdefault(row["session"], set())
                if row["kind"] != "stop" and not payload.get("reply_to"):
                    owners.add((row["owner_key"], row["id"]))
        tracked_children = None
        sessions = {row["id"]: row for row in runtime.store.sessions()}
        for sid, row in sessions.items():
            if (state := runtime.states.get(sid)) is not None and state.blocked:
                continue
            log = runtime.log(sid)
            try:
                try:
                    last_record = log.last_record()
                    last = last_record.seq if last_record is not None else 0
                except timeline.UNOPENABLE_LOG_ERRORS:
                    raise
                except (ValueError, TypeError, KeyError, RecursionError):
                    last = None
                needs_fork = needs_fork_ids(row)
                settled = (
                    last is not None and sid not in recovering and sid not in missing
                    and last <= row["log_seq"] and (last > 0 or not has_established_log(row))
                )
                if settled and needs_fork:
                    try:
                        header = log.first_record()
                    except timeline.UNOPENABLE_LOG_ERRORS:
                        raise
                    except (ValueError, TypeError, KeyError, RecursionError):
                        header = None
                    header_fork = (
                        entries.thaw(header.entry.get("forked_from"))
                        if header is not None and entries.has(header.entry, "header")
                        else None
                    )
                    saved_fork = json.loads(row["forked_from"])
                    needs_fork = rebuild.merge_fork_metadata(saved_fork, header_fork) is not None
                if settled and not needs_fork:
                    continue
                try:
                    log.records()
                except timeline.UNOPENABLE_LOG_ERRORS:
                    raise
                except (ValueError, TypeError, KeyError, RecursionError):
                    pass
                lock = runtime.session_lock(sid)
                lock.acquire()
                try:
                    log.lock = lock
                    try:
                        records = log.records()
                        self.check_log_tail(log, records, may_have_lost_header=True, info=row)
                    except timeline.UNOPENABLE_LOG_ERRORS:
                        raise
                    except (ValueError, TypeError, KeyError, RecursionError):
                        self.fail_broken_log_turn(log, info=row)
                        continue
                    if row.get("parent") is not None:
                        if tracked_children is None:
                            tracked_children = runtime.tracked_receipt_sessions()
                        unprojected_after = row["log_seq"] if sid in tracked_children else None
                    else:
                        unprojected_after = None
                    if self.project_log_repairs(
                        log, records, inboxes=recovering.get(sid, ()),
                        after_seq=unprojected_after, info=row,
                    ):
                        continue
                    if sid in missing or needs_fork or (records and records[-1].seq > row["log_seq"]):
                        runtime.store.rebuild(sid, rebuild.kernel_rows(records), records, services)
                finally:
                    lock.release()
            except (Busy, OSError, *timeline.UNOPENABLE_LOG_ERRORS) as error:
                runtime.state(sid).block()
                print(f"Skipping boot rebuild for {sid}: {error}")
            except Exception:
                # A broken log: its next turn records the failure.
                traceback.print_exc()
        # Reconcile any parent whose inbox received a projected child notice after its pass.
        newly_queued = {
            row["session"] for row in runtime.store.unfinished_rows()
            if row["arrival"] not in before_unfinished
        }
        for sid in newly_queued:
            state = runtime.state(sid)
            if state.blocked:
                continue
            log = runtime.log(sid)
            try:
                records = log.records()
                if not records:
                    continue
                lock = runtime.session_lock(sid)
                lock.acquire()
                try:
                    with state.lock:
                        if not state.blocked and (records := log.records()):
                            self.check_log_tail(log, records)
                            runtime.store.rebuild(sid, rebuild.kernel_rows(records), records, services)
                finally:
                    lock.release()
            except timeline.UNOPENABLE_LOG_ERRORS:
                state.block()
            except (Busy, OSError, ValueError, TypeError, KeyError, RecursionError):
                continue
        return sessions

    def repair(self, row, lock=None, *, info=None):
        runtime = self.runtime
        own = lock is None
        lock = lock or runtime.session_lock(row["session"])
        if own:
            try:
                self.check_turn_log(row["session"])
            except timeline.UNOPENABLE_LOG_ERRORS:
                return
            lock.acquire()
        try:
            runtime._repair(row, lock, info=info)
        finally:
            if own:
                lock.release()

    def _repair(self, row, lock, *, info=None):
        runtime = self.runtime
        sid = row["session"]
        state = runtime.state(sid)
        if state.blocked:
            return
        current_rows = runtime.store.query(
            "SELECT * FROM inbox WHERE arrival = ?", row["arrival"],
        )
        if not current_rows:
            return
        current = current_rows[0]
        if current["status"] == "done":
            return
        row = current
        state.checked_log_stamp = None
        log = runtime.log(sid, lock)
        try:
            all_records, pending = self.turn_records(
                log, may_have_lost_header=row["status"] == "delivered" or row["kind"] == "stop",
                info=info,
            )
            records = [r.entry for r in all_records
                       if _matches_row_turn(r.entry, row)]
            index = terminal_index(all_records, row["id"], row.get("owner_key", ""))
            end = all_records[index] if index is not None else None
            outcome = end.entry.get("outcome") if end is not None else None
        except timeline.UNOPENABLE_LOG_ERRORS:
            state.block()
            return
        except OSError:
            raise
        except Exception as error:
            self.fail_broken_log_turn(log, row, error=error, info=info)
            return
        # A reply to an ask already in the log: the ask closed with it, if the
        # server died before its row was
        answer = next((entry for entry in reversed(records)
                       if entries.has(entry, "answer")), None)
        open_ask = (runtime.store.open_ask(sid)
                    if answer is not None and not timeline.is_consent_quota(answer) else None)
        if open_ask and open_ask["id"] == entries.linked_to(answer, "answers"):
            runtime.store.close_ask(open_ask["id"], row["id"],
                                    bool(answer.get("yes")), row["source"],
                                    arrival=row["arrival"])
            return
        # A steer, or a reply to an ask, already in the log
        if answer is not None or any(entry.get("steer") for entry in records):
            runtime.store.mark_steer_done(row["id"], arrival=row["arrival"])
            return
        if row["kind"] == "stop":
            if not pending:
                runtime.store.mark_steer_done(row["id"], arrival=row["arrival"])
            return
        owns_pending = bool(pending) and _matches_row_turn(pending[0].entry, row)
        if owns_pending:
            if timeline.recorded_stop(pending) is not None:
                self.settle_logged_turn(log, row, info=info)
                return
            if self.settle_committed_turn(log, row, info=info):
                return
        if end is not None:
            # It ended; only the row's update was lost (and the services'
            # word of it, which they keep once)
            if timeline.is_terminal_receipt(end, sid):
                self.project_log_repairs(log, log.records(), info=info)
            else:
                self.settle_ended_ask(log, row, outcome, info=info)
        elif records:
            stops = runtime.store.stops(sid, row)
            if not stops and owns_pending and (ask := timeline.parked_ask(pending, current_turn=True)):
                if info is None:
                    info = runtime.store.session(sid)
                try:
                    self.required_registration(
                        json.loads(row["payload"]), pending, all_records, info=info,
                    )
                except Refused as error:
                    runtime.repair_end(log, pending, row, "failed", str(error), info=info)
                    self.settle_ended_ask(log, row, "failed", info=info)
                    return
                # Parked: it waits for its reply, with no resume and no budget used
                runtime.store.park(sid, ask, row["id"], row.get("owner_key", ""))
                return
            exhausted = not stops and not row["clean_stop"] and row["resume_count"] >= MAX_RESUMES
            detail = "cut off after 3 resumes" if exhausted else None
            steers = ()
            if not stops and not exhausted and timeline.final_answer(pending) is not None:
                steers = runtime.store.steers(sid, row["arrival"])
            if owns_pending and self.settle_saved_answer(
                log, row, all_records, pending, steers=steers,
                completed_only=bool(stops), info=info,
            ):
                return
            if stops:
                runtime.store.withdraw_messages(
                    sid, row["arrival"], stops[-1]["arrival"],
                )
                stop_actor = json.loads(stops[-1]["payload"]).get("actor")
                runtime.repair_end(log, pending, row, "interrupted",
                                "stopped before a restart", stopped=True,
                                info=info, actor=stop_actor)
                self.settle_ended_ask(log, row, "interrupted", info=info)
                return
            if exhausted:
                runtime.repair_end(log, pending, row, "failed", detail, info=info)
                self.settle_ended_ask(log, row, "failed", info=info)
            else:
                # A clean stop cut it off without using a try.
                runtime.store.resume(row["arrival"], sid, counted=not row["clean_stop"])
        elif row["status"] == "delivered":
            # Marked begun with no record of it: nothing ran, so it can run
            runtime.store.requeue(row["arrival"], sid)

    def write_terminal_record(
        self, sid, log, ending, *, info=None, session=None, notify=True,
        damaged=False, prefix=None, records=None,
    ):
        """Write a `turn_end` record with any service fields from committed state."""
        runtime = self.runtime
        if "terminal_notice" not in ending:
            turn_source = (
                prefix.records if prefix is not None
                else (records if records is not None else ())
            )
            log_settings = None
            if prefix is None and log is not None and log.path.exists():
                try:
                    log_settings = log.settings_now()
                except timeline.UNOPENABLE_LOG_ERRORS:
                    log_settings = None
            extra_turn_fields = {}
            for service in runtime.services.values():
                added = service.turn_end_fields(
                    sid, turn_source, ending, info=info, settings=log_settings,
                )
                if added:
                    extra_turn_fields.update(added)
            if extra_turn_fields:
                ending = {**extra_turn_fields, **ending}
        needs_fields = (
            "terminal_notice" not in ending
            and runtime.needs_turn_end_fields(sid, info=info)
        )
        finalizers = ()
        if needs_fields:
            source_records = (
                prefix.records if prefix is not None
                else (log.records() if log.path.exists() else ())
            )
            finalizers = runtime.prepare_turn_end_fields(
                sid, source_records, ending, info=info,
            )

        def record_damage(fields):
            inbox = fields["inbox"]
            # For an unfinished turn, an applied first ID must belong to
            # someone else. For an already completed turn, reproduce its
            # previous choice even if the log has been lost a second time.
            receipt_id = timeline.repair_receipt_id(sid, inbox)
            if prefix.last and timeline.matches_repair_header(prefix.last, sid):
                owner = attribution.entry_owner_key(fields)
                row = runtime.store.inbox_row(inbox, owner_key=owner)
                if row and row["session"] == sid and row["status"] == "done":
                    receipt_id = prefix.receipt_id_for(sid, inbox, fields, reserved=True)
            applied = runtime.store.query(
                "SELECT 1 FROM turn_receipts WHERE session = ? AND id = ?", sid, receipt_id,
            )
            return repair.record_failure(
                log, inbox, None, prefix=prefix, ending=fields, reserved=bool(applied),
            )

        if not finalizers:
            if damaged:
                return record_damage(ending)
            if session is not None:
                return session.write("turn_end", **ending)
            return log.append("turn_end", notify=notify, **ending)
        log.path.parent.mkdir(parents=True, exist_ok=True)

        def read_fields(db):
            extra = {}
            for finalize in finalizers:
                added = finalize(db)
                if added:
                    extra.update(added)
            return {**extra, **ending}

        publish = log._publish_lock if not damaged else nullcontext()
        # Admit and rename commit under this same session lock.
        with runtime.state(sid).lock, publish:
            merged = runtime.store.read(read_fields)
            if damaged:
                record = record_damage(merged)
            else:
                record = log.append("turn_end", notify=False, **merged)
            if session is not None:
                session.entries += replay.model_entries(record)
            if notify and not damaged and log.on_append is not None:
                log.on_append(record)
            return record

    def repair_writer(self, sid, log, *, info=None):
        """The log writer for recovery that needs no model."""
        writer = self.runtime.state(sid).harness
        if writer is None:
            return Session(
                None, [], "", log, {},
                write_turn_end=lambda sess, fields, _info=info: self.write_terminal_record(
                    sid, sess.log, fields, info=_info, session=sess,
                    records=sess.log.branch(),
                ),
            )
        writer.restore(log)
        return writer

    def fail_broken_log_turn(self, log, row=None, *, error=None, info=None):
        """Project the owning turn's terminal decision under the session writer lock."""
        log.check_lock()
        runtime = self.runtime
        sid = log.path.stem
        runtime.state(sid).checked_log_stamp = None
        prefix = log.read_prefix()
        records = prefix.records
        self.project_log_repairs(log, records, info=info)
        if not records or timeline.pending_header_repair(records, sid) is not None:
            return self.repair_first_record(log, prefix, error, info=info)
        if prefix.invalid_offset is None and error is None:
            return None
        branch = timeline.branch(records)
        pending = timeline.unfinished_turn(branch)
        end = prefix.terminal
        new_turn = (row is not None and row["kind"] != "stop"
                    and not json.loads(row["payload"]).get("reply_to"))
        if end is None and pending and (inbox := pending[0].entry.get("inbox")):
            owner = runtime.store.inbox_row(inbox, owner_key=attribution.entry_owner_key(pending[0].entry))
            ending = self.broken_turn_end(sid, owner, records, pending)
            ending = {
                **ending, "inbox": inbox,
                "entries": rebuild.unfinished_call_results(pending, prefix.cutoff_at),
            }
            end = self.write_terminal_record(
                sid, log, ending, info=info, damaged=True, prefix=prefix,
            )
            records = (*records, end)
        elif not pending and new_turn and terminal_index(records, row["id"], row.get("owner_key", "")) is None:
            if end is not None and prefix.invalid_offset is not None:
                records = (*records, repair.seal_damage(log, prefix, end))
            else:
                # The log could not be opened for a message that never started.
                recorded_at = datetime.fromtimestamp(row["created_at"]).astimezone().isoformat()
                ending = {
                    "inbox": row["id"], "outcome": "crashed", "actor": submitting_actor(row),
                    "time": prefix.cutoff_at or recorded_at,
                    "error": f"{type(error).__name__}: {error}",
                }
                end = self.write_terminal_record(
                    sid, log, ending, info=info, damaged=True, prefix=prefix,
                )
                records = (*records, end)
        if end is not None:
            log.sync()
            self.project_terminal(sid, records, end, info=info)
        return None if end is None else end.entry.get("inbox")

    def damaged_owner(self, sid, *, inbox=None, has_damage=False, lost_established=False):
        """Prefer the known turn owner when its opening survived."""
        store = self.runtime.store
        rows = [(row, json.loads(row["payload"])) for row in store.rows(sid)
                if inbox is None or row["id"] == inbox]
        turns = [(row, payload) for row, payload in rows if row["kind"] != "stop"
                 and not payload.get("reply_to") and not payload.get("withdrawn")]
        stops = [(row["arrival"], payload.get("turn")) for row, payload in rows
                 if row["kind"] == "stop" and row["status"] != "done"]
        committed = {row["arrival"] for row, payload in turns if isinstance(end := payload.get("turn_end"), dict)
                     and end.get("inbox") == row["id"]}
        asks = store.asks_for(sid)
        asked = {(ask["turn_owner"], ask["turn"]) for ask in asks}
        active = [(row, payload) for row, payload in turns if row["status"] != "done"]
        parked = {(ask["turn_owner"], ask["turn"]) for ask in asks if ask["status"] == "open"}
        for row, _ in active:
            if (row["owner_key"], row["id"]) in parked:
                return row
        for row, payload in active:
            target_id = row["id"]
            if ((row["owner_key"], target_id) in asked
                    or row["arrival"] in committed or payload.get("resuming")
                    or any(arrival > row["arrival"] and target in (None, target_id) for arrival, target in stops)):
                return row
        if inbox is not None:
            return next((row for row, _ in active), turns[-1][0] if turns else None)
        if has_damage or lost_established:
            delivered = next((row for row, payload in active if row["status"] == "delivered"
                              and payload.get("handled_as") != "steered"), None)
            if delivered is not None:
                return delivered
        prior = next((row for row, _ in reversed(turns) if row["arrival"] in committed), None)
        if prior is not None or not has_damage:
            return prior
        # A malformed log can also refuse a user's request to start it.
        return next((row for row, payload in turns if row["status"] == "queued" and row["kind"] == "user"
                     and payload.get("handled_as") not in ("steered", "queued")), None)

    def repair_first_record(self, log, prefix, error, *, info=None):
        runtime = self.runtime
        sid = log.path.stem
        lost_header = not prefix.records
        if lost_header:
            if info is None:
                info = runtime.store.session(sid)
            if info is None:
                return None
            has_damage = prefix.invalid_offset is not None
            established = has_established_log(info)
            owner = self.damaged_owner(sid, has_damage=has_damage, lost_established=established)
            if owner is None and not has_damage and not established:
                return None
            settings = {name: info[name] for name in (*timeline.CORE_SWITCHABLE, "confinement")}
            fields = {"model": info["model"], "mode": info["mode"],
                      "settings": settings, "row": runtime.header_row_for(sid, info),
                      "needs_model_settings": True}
            if fork := json.loads(info.get("forked_from") or "null"):
                parent, last_copied = fork["session"], fork["seq"]
                cutoffs = dict(fork.get("ancestor_cutoffs") or {})
                cutoff_ids = dict(fork.get("ancestor_cutoff_ids") or {})
                if parent not in cutoffs:
                    clamped = {}
                    for ancestor, end in cutoffs.items():
                        if end > last_copied:
                            cutoff_ids.pop(ancestor, None)
                        clamped[ancestor] = min(end, last_copied)
                    cutoffs = {**clamped, parent: last_copied}
                repaired_fork = {**fork, "seq": 0, "ancestor_cutoffs": cutoffs}
                if cutoff_ids:
                    repaired_fork["ancestor_cutoff_ids"] = cutoff_ids
                else:
                    repaired_fork.pop("ancestor_cutoff_ids", None)
                fields["forked_from"] = repaired_fork
            if owner is not None:
                ending = self.broken_turn_end(sid, owner, (), (), error=error)
                ending = {**ending, "actor": submitting_actor(owner)}
                fields.update(repair_inbox=owner["id"], repair_turn_end=ending)
                ended_at = datetime.fromisoformat(ending["time"])
                header_at = min(datetime.fromtimestamp(info["created_at"], ended_at.tzinfo), ended_at)
            else:
                header_at = datetime.fromtimestamp(info["created_at"]).astimezone()
            header = repair.restore_header(log, prefix, fields=fields, recorded_at=header_at.isoformat())
            prefix = log.read_prefix()
            if not prefix.records or prefix.records[0] != header:
                raise DamagedLog(f"could not verify the replacement header at {log.path}")

        inbox = timeline.pending_header_repair(prefix.records, sid)
        if inbox is not None:
            ending = entries.thaw(prefix.records[0].entry.get("repair_turn_end"))
            if ending is None:
                ending = self.broken_turn_end(sid, self.damaged_owner(sid, inbox=inbox), (), (),
                                              error=error, recorded_at=prefix.cutoff_at)
            end = self.write_terminal_record(
                sid, log, {**ending, "inbox": inbox},
                info=info, damaged=True, prefix=prefix,
            )
            records = log.records()
            if end not in records:
                raise DamagedLog(f"could not verify the header repair at {log.path}")
            if self.project_log_repairs(log, records, info=info):
                return inbox
        elif not lost_header:
            return None
        else:
            records = log.records()
            if not records or not entries.has(records[0].entry, "header"):
                raise DamagedLog(f"could not verify the header repair at {log.path}")
        log.sync()
        runtime.store.rebuild(sid, rebuild.kernel_rows(records), records,
                              [service.rebuild for service in runtime.services.values()])
        return inbox

    def broken_turn_end(self, sid, owner, records, pending, *, error=None, recorded_at=None):
        if (committed := self.committed_turn_end(owner)) is not None:
            return committed
        if (stop := timeline.recorded_stop(pending)) is not None:
            if timeline.is_blocked_approval_stop(stop.entry):
                ending = rebuild.turn_end_fields(pending, "blocked_on_approval")
                pending_ask = timeline.blocked_pending_ask(pending)
                if pending_ask is not None:
                    ending["pending_ask"] = pending_ask
                    if why := pending_ask.get("why"):
                        ending["detail"] = why
                return ending
            outcome = timeline.compaction_stop_outcome(stop.entry)
            if timeline.is_consent_quota(stop.entry) or outcome == "quota_exhausted":
                report = {**(stop.entry.get("model_failure") or {}), "next_action": "stop"}
                return {
                    **rebuild.turn_end_fields(pending, "quota_exhausted"), "model_failure": report,
                    "detail": f"Model quota exhausted. {failure_text(report)}",
                }
            return {**rebuild.turn_end_fields(pending, outcome), "detail": stop.entry.get("detail")}
        stops = self.runtime.store.stops(sid, owner) if owner is not None else ()
        outcome = "interrupted" if stops else "crashed"
        diagnostic = ({"detail": "stopped before a restart"} if stops else
                      {"error": f"{type(error).__name__}: {error}" if error else "The session log is damaged."})
        if pending:
            return {**rebuild.turn_end_fields(pending, outcome), **diagnostic}
        if owner is not None:
            cutoff_at = self.header_recovery_cutoff_at(sid, owner, stops)
            cutoff_at = timeline.clock_for(cutoff_at, recorded_at).isoformat()
        else:
            cutoff_at = recorded_at
        return {"outcome": outcome, "time": cutoff_at, "seconds": 0.0,
                "agent_seconds": 0.0, "wait_seconds": 0.0, **diagnostic}

    def header_recovery_cutoff_at(self, sid, owner, stops):
        """The newest durable time for an inbox whose log records were lost."""
        runtime = self.runtime
        evidence = [owner["created_at"]]
        if stops:
            evidence.append(stops[0]["created_at"])
        asks = [ask for ask in runtime.store.asks_for(sid, turn=owner["id"])
                if ask["turn_owner"] == owner["owner_key"]]
        if asks:
            closed = [ask["closed_at"] for ask in asks if ask["closed_at"] is not None]
            if closed:
                evidence.extend(
                    ask["closed_at"] if ask["closed_at"] is not None else ask["created_at"]
                    for ask in asks
                )
            elif not stops:
                return datetime.fromtimestamp(max(ask["created_at"] for ask in asks)).astimezone()
            else:
                evidence.extend(ask["created_at"] for ask in asks)
        return datetime.fromtimestamp(max(evidence)).astimezone()

    def receipt_writes(self, sid, records, receipt, *, info=None, use_records=None,
                       has_queued_followup=False):
        writes, _ = self.prepare_receipts(
            sid, records, receipt, info=info,
            use_records=use_records, has_queued_followup=has_queued_followup,
        )
        return writes

    def prepare_receipts(self, sid, records, receipt, *, info=None, use_records=None,
                         has_queued_followup=False):
        if receipt is None:
            return (), None
        writes, prepared = [], {}
        for name, service in self.runtime.services.items():
            write = service.prepare_receipt(
                sid, records, receipt, info=info,
                use_records=use_records, has_queued_followup=has_queued_followup,
            )
            prepared[name] = write
            if write is not None:
                writes.append(write)
        return writes, prepared

    def project_terminal(self, sid, records, receipt, *, info=None, has_queued_followup=False):
        if receipt.seq <= attribution.copied_through(records[0]):
            return False
        runtime = self.runtime
        branch = timeline.branch(records)
        writes, prepared = self.prepare_receipts(
            sid, branch, receipt, info=info,
            use_records=records, has_queued_followup=has_queued_followup,
        )
        tracked = self.is_tracked_terminal(sid, receipt, writes, info=info)
        services = [service.rebuild for service in runtime.services.values()]
        with runtime.state(sid).lock:
            applied = runtime.store.rebuild(
                sid, rebuild.kernel_rows(records), records, services,
                receipt=receipt, receipt_writes=writes, record_receipt=tracked,
            )
        if applied:
            runtime.publish(sid, {"record": receipt})
            runtime.turn_ended(
                sid, receipt.entry.get("outcome"), records=branch, receipt=receipt,
                info=info, prepared=prepared,
            )
        return applied

    def project_log_repairs(self, log, records, *, inboxes=(), after_seq=None, info=None):
        """Apply each durable decision to its own turn before rebuilding later records."""
        log.check_lock()
        runtime = self.runtime
        sid = log.path.stem
        inherited = attribution.copied_through(records[0] if records else None)
        timeline.check_terminal_ids(records, after_seq=inherited)
        repairs = []
        for index, opening in enumerate(rebuild.turn_openings(records)):
            record = records[index]
            if record.seq <= inherited or not entries.has(record.entry, "turn_end"):
                continue
            owner = attribution.entry_owner_key(opening.entry if opening else record.entry)
            inbox = record.entry.get("inbox")
            if ((owner, inbox) in inboxes or timeline.is_terminal_receipt(record, sid)
                    or after_seq is not None and record.seq > after_seq and entries.nonempty(inbox)):
                repairs.append((index, record, owner))
        if not repairs:
            return False
        applied = {row["id"] for row in runtime.store.query(
            "SELECT id FROM turn_receipts WHERE session = ?", sid,
        )}
        repairs = [(index, receipt, owner) for index, receipt, owner in repairs if receipt.entry.id not in applied]
        if not repairs:
            return False
        projected = False
        last_index = -1
        for index, receipt, owner in repairs:
            next_turn = next(
                (r for r in records[index + 1:]
                 if attribution.is_turn_input(r.entry) and not r.entry.get("steer")),
                None,
            )
            has_queued_followup = next_turn is not None and bool(next_turn.entry.get("queued"))
            inbox_id = receipt.entry.get("inbox")
            if (owner, inbox_id) not in inboxes and not timeline.is_terminal_receipt(receipt, sid):
                row = runtime.store.inbox_row(inbox_id, owner_key=owner)
                # Reindexing history alone never commissions another delivery.
                # An interrupted inbox or an explicit notice still owns its effect.
                pending = row and row["session"] == sid and row["status"] != "done"
                if (not pending and info and receipt.seq <= info["end_seq"]
                        and "terminal_notice" not in receipt.entry.fields):
                    continue
                if row and row["session"] == sid and row["status"] == "done":
                    branch = timeline.branch(records[:index + 1])
                    writes, _ = self.prepare_receipts(
                        sid, branch, receipt, info=info,
                        use_records=records[:index + 1],
                        has_queued_followup=has_queued_followup,
                    )
                    if all(getattr(w, "already_settled", lambda _s: False)(runtime.store) for w in writes):
                        continue
            if not projected:
                log.sync()
                projected = True
            self.project_terminal(
                sid, records[:index + 1], receipt, info=info,
                has_queued_followup=has_queued_followup,
            )
            last_index = index
        if not projected:
            return False
        if last_index + 1 < len(records):
            services = [service.rebuild for service in runtime.services.values()]
            with runtime.state(sid).lock:
                runtime.store.rebuild(sid, rebuild.kernel_rows(records), records, services)
        return True

    def deny_resumption(self, log, row, pending, error, *, parked=None, info=None):
        runtime = self.runtime
        sid = row["session"]
        saved = timeline.final_answer(pending) is not None
        outcome = "answered" if saved else "failed"
        ending = rebuild.turn_end_fields(
            pending, outcome, recorded_at=parked.time if parked is not None else None,
        )
        if not saved:
            ending["detail"] = str(error)
        state = runtime.state(sid)
        with state.lock:
            state.clear_harness()
        end = self.write_terminal_record(
            sid, log,
            {
                **ending,
                "disposition": timeline.AUTHORIZATION_DENIED,
                "entries": rebuild.unfinished_call_results(pending, ending["time"]),
            },
            info=info, notify=False, records=pending,
        )
        self.project_terminal(sid, log.records(), end, info=info)

    def settle_logged_turn(self, log, row, *, turn_end=None, info=None, records=None):
        """Close the recorded work without building a model."""
        writer = self.repair_writer(row["session"], log, info=info)
        if turn_end is None:
            outcome = writer.run(writer.resume(inbox=row["id"]))
        else:
            writer.close_dangling_calls(replay.UNKNOWN, "unknown", recorded_at=turn_end["time"])
            self.write_terminal_record(
                row["session"], log, turn_end, info=info, session=writer, records=records,
            )
            outcome = turn_end["outcome"]
        self.settle_ended_ask(log, row, outcome, info=info)

    def settle_committed_turn(self, log, row, *, info=None):
        """Close a parent after its service already committed the turn."""
        turn_end = self.committed_turn_end(row)
        if turn_end is None:
            return False
        self.settle_logged_turn(log, row, turn_end=turn_end, info=info)
        return True

    @staticmethod
    def committed_turn_end(row):
        if row is not None:
            turn_end = json.loads(row["payload"]).get("turn_end")
            if isinstance(turn_end, dict) and turn_end.get("inbox") == row["id"]:
                return turn_end
        return None

    def settle_saved_answer(self, log, row, records, pending, *, steers=None,
                            completed_only=False, info=None):
        """Settle a saved answer. A queued stop yields only to a completed end."""
        if timeline.ended_fresh(pending) is None:
            if completed_only or steers or timeline.final_answer(pending) is None:
                return False
        ending = rebuild.turn_end_fields(pending, "answered")
        if ending.get("error") == "reply_invalid":
            # Let the loop spend a remaining repair attempt, if any.
            return False
        self.settle_logged_turn(log, row, turn_end=ending, info=info, records=records)
        return True

    def repair_end(self, log, pending, row, outcome, detail=None, stopped=False, *,
                   error=None, info=None, actor=None):
        """Close a cut-off turn without calling either model."""
        runtime = self.runtime
        writer = self.repair_writer(row["session"], log, info=info)
        write = writer.write
        cut_at = pending[-1].time if pending else None
        seconds, waited = timeline.turn_times(pending)
        for fields in timeline.closing_results(pending, replay.UNKNOWN, "unknown"):
            write("tool", time=cut_at, **fields)
        if stopped:
            if not any(entries.has(r.entry, "note") and r.entry.get("kind") == "interrupted"
                       for r in pending):
                write("note", kind="interrupted", text=PROMPTS.notice("interrupted"), time=cut_at)
            for steer in runtime.store.steers(
                row["session"], row["arrival"], notices_only=True,
            ):
                write("user", time=cut_at, **attribution.steer_fields(steer))
                runtime.store.mark_steer_done(
                    steer["inbox"], arrival=steer.get("arrival"),
                )
        diagnostic = {"error": error} if error is not None else {"detail": detail}
        recorded_at = cut_at or datetime.now().astimezone().isoformat(timespec="seconds")
        ending = {
            "inbox": row["id"], "outcome": outcome, "time": recorded_at,
            "seconds": round(seconds, 1),
            "agent_seconds": round(max(seconds - waited, 0.0), 1),
            "wait_seconds": round(waited, 1), **diagnostic,
        }
        if actor is not None:
            ending["actor"] = actor
        self.write_terminal_record(
            row["session"], log, ending, info=info, session=writer, records=pending,
        )

    def end_unstarted_turn(self, log, row, text, outcome, *, child_entries=(),
                           registration_id=None, info=None, **diagnostic):
        """Give a turn that could not start its own opening and ending records."""
        payload = json.loads(row["payload"])
        fields = {"inbox": row["id"], "source": row["source"], "text": text}
        fields.update({name: payload[name] for name in self.runtime.message_fields()
                       if name != "attachments" and payload.get(name) is not None})
        if payload.get("continue"):
            fields["continue"] = True
        if payload.get("follow_up"):
            fields["queued"] = True
        if child_entries:
            fields["entries"] = child_entries
        if registration_id is not None:
            fields["require_registration_id"] = registration_id
        harness = self.runtime.state(row["session"]).harness
        with self.runtime.state(row["session"]).lock:
            if log.first_record() is None:
                if harness is not None:
                    harness.write_header()
                else:
                    if info is None:
                        info = self.runtime.store.session(row["session"])
                    self._initial_header(log, row["session"], info)
            write = log.append if harness is None else harness.write
            user = write("user", **fields)
            self.runtime.store.begin(row["arrival"], row["session"])
        ending = {"inbox": row["id"], "outcome": outcome, "time": user.time, **diagnostic}
        self.write_terminal_record(
            row["session"], log, ending, info=info, session=harness, records=(user,),
        )
        self.settle_ended_ask(log, row, outcome, info=info)

    def refuse_queued_turn(self, log, row, payload, detail, *, info=None):
        """Durably fail a queued turn before start without logging a replayable user prompt
        or calling `store.begin` (zero prompt replay pollution, zero pin mutation)."""
        runtime = self.runtime
        sid = row["session"]
        state = runtime.state(sid)
        harness = state.harness
        with state.lock:
            if info is None:
                info = runtime.store.session(sid)
            if log.first_record() is None:
                if harness is not None:
                    harness.write_header()
                elif info is not None:
                    self._initial_header(log, sid, info)
        recorded_at = datetime.now().astimezone().isoformat(timespec="seconds")
        ending = {
            "inbox": row["id"],
            "outcome": "failed",
            "time": recorded_at,
            "detail": detail,
            "actor": submitting_actor(row, payload),
        }
        end = self.write_terminal_record(
            sid, log, ending, info=info, session=harness, records=(),
        )
        all_records = log.records()
        branch = log.branch()
        writes, prepared = self.prepare_receipts(
            sid, branch, end, info=info, use_records=all_records,
        )
        tracked = self.is_tracked_terminal(sid, end, writes, info=info)
        with state.lock:
            state.active_turn_pins = None
            state.active_turn_mode = None
            state.active_turn_network = None
            state.active_turn_model = None
            state.active_turn_effort = None
            state.active_turn_registration_id = None
            runtime.store.finish(
                row["arrival"], sid, "failed", log.last_seq,
                receipt=end if tracked else None, receipt_writes=writes,
            )
        runtime.turn_ended(sid, "failed", records=branch, receipt=end, info=info, prepared=prepared)

    def is_tracked_terminal(self, sid, end, writes, *, info=None):
        if end is None:
            return False
        if writes or timeline.is_terminal_receipt(end, sid):
            return True
        if info is None:
            info = self.runtime.store.session(sid)
        return (
            info is not None and info.get("parent") is not None
            and self.runtime.tracks_receipts(sid)
        )

    def settle_ended_ask(self, log, row, outcome, *, reply_id=None, info=None):
        """Retire an ended turn's open question and any unaccepted reply."""
        runtime = self.runtime
        sid = row["session"]
        if info is None:
            info = runtime.store.session(sid)
        records = log.records()
        services = [service.rebuild for service in runtime.services.values()]
        with runtime.state(sid).lock:
            index = terminal_index(records, row["id"], row.get("owner_key", ""))
            end = records[index] if index is not None else None
            branch = timeline.branch(records[:index + 1]) if end is not None else ()
            use_records = records[:index + 1] if end is not None else None
            writes, prepared = self.prepare_receipts(
                sid, branch, end, info=info, use_records=use_records,
            )
            tracked = self.is_tracked_terminal(sid, end, writes, info=info)
            runtime.store.rebuild(
                sid, rebuild.kernel_rows(records), records, services,
                receipt=end, receipt_writes=writes, record_receipt=tracked,
            )
            if reply_id is not None:
                runtime.store.mark_steer_done(reply_id, session=sid)
        runtime.turn_ended(sid, outcome, records=branch, receipt=end, info=info, prepared=prepared)

    def dispatch(self, sid=None):
        """Start a runner for the session `sid`, if a message of it can
        start a turn and none runs; for every such session when `sid` is
        None (the start, a service's notice)."""
        runtime = self.runtime
        if not runtime.accepting:
            return
        for each in ([sid] if sid is not None else runtime.store.waiting_sessions()):
            runtime.start_runner(each)

    def start_runner(self, sid):
        runtime = self.runtime
        state = runtime.states.get(sid)
        if state is None:
            # Avoid recreating state for a deleted session.
            if not runtime.store.has_queued(sid):
                return
            state = runtime.state(sid)
        with state.lock:
            if (state.runner is not None or state.blocked
                    or runtime.is_stopping_descendant(sid)
                    or runtime.refuse_admit_reason(sid) is not None
                    or not runtime.store.has_queued(sid)):
                return
            thread = threading.Thread(
                target=runtime.runner, args=(sid, state), name=f"session-{sid}",
                # A stop doesn't wait on a thread past the drain
                daemon=True,
            )
            # The idle close come first: the message waits for the next start
            if runtime.hold_runner(state, thread, while_accepting=True):
                thread.start()

    def runner(self, sid, state):
        """Run a session's queued messages one at a time, then leave."""
        runtime = self.runtime
        drained = False
        lock = runtime.session_lock(sid)
        try:
            try:
                self.check_turn_log(sid)
                lock.acquire()
            except (Busy, *timeline.UNOPENABLE_LOG_ERRORS) as error:
                print(f"Skipping {sid}: {error}")
                return
            drained = runtime.run_queued(sid, state, lock)
        finally:
            try:
                with state.lock:
                    try:
                        lock.release()
                    finally:
                        if not drained:
                            # A blocked queue waits for repair on the next start.
                            state.block()
                        runtime.let_go(state, leaving=True)
                if drained:
                    self.publish_settled(sid)
            finally:
                runtime.said_last_word(sid, state)

    def publish_settled(self, sid):
        runtime = self.runtime
        settled = runtime.settled(sid)
        if settled is not None:
            runtime.publish(sid, {"settled": settled})
        runtime.dispatch(sid)

    def run_queued(self, sid, state, lock):
        runtime = self.runtime
        while True:
            # Checking for work and leaving are one step, so a message admitted
            # meanwhile either is seen here or finds no runner and starts one
            with state.lock:
                if runtime.is_stopping_descendant(sid):
                    return True
                row = runtime.store.next_queued(sid) if runtime.accepting else None
                if row is None:
                    return True
            try:
                runtime.run_turn(sid, row, lock=lock)
            except timeline.UNOPENABLE_LOG_ERRORS as error:
                print(f"Skipping {sid}: {error}")
                return False
            except Exception:
                # The log or the database failed, not the turn: leave this session
                # to the next start's repair rather than loop on it
                traceback.print_exc()
                return False

    def check_turn_log(self, sid, *, log=None, require_whole=False):
        """Refuse unsafe logs before the session lock file is written."""
        state = self.runtime.state(sid)
        if log is None:
            log = self.runtime.read_log(sid)
        try:
            if (stamp := state.checked_log_stamp) is not None:
                if not require_whole and log.file_stamp() == stamp:
                    return
                state.checked_log_stamp = None
            rebuild.check_modes(log.records())
            if require_whole and log.has_torn_tail():
                raise DamagedLog(f"torn session log at {log.path}")
        except timeline.UNOPENABLE_LOG_ERRORS:
            state.block()
            raise
        except OSError:
            state.checked_log_stamp = None
            raise
        except (ValueError, TypeError, KeyError, RecursionError):
            state.checked_log_stamp = None
            if require_whole:
                raise
            # A damaged log is handled under the writer lock.
        else:
            if not require_whole and not state.blocked:
                state.checked_log_stamp = log.checked_stamp

    def run_turn(self, sid, row, lock=None):
        runtime = self.runtime
        state = runtime.state(sid)
        if state.blocked:
            raise Refused("This session's log is blocked.")
        own = lock is None
        lock = lock or runtime.session_lock(sid)
        if own:
            self.check_turn_log(sid)
            lock.acquire()

        def deliver(steer, write):
            with state.lock:
                if control.stop.is_set() and not attribution.is_notice(steer):
                    return
                write()
                runtime.store.mark_steer_done(
                    steer["inbox"], arrival=steer.get("arrival"),
                )

        def check_park():
            if runtime.is_stopping_descendant(sid):
                control.stop_outcome = "stopped"
                control.stop_detail = "ancestor stop"
                control.stop.set()
                control.check()
            harness = state.harness
            if harness is not None:
                claim = harness.tool_context.get("claim_park_before_timeout")
                if callable(claim):
                    claim()
                    control.check()

        def filtered_steers():
            if not runtime.accepting:
                return []
            # A reply row resumes the original turn. Its own arrival is later
            # than any messages which woke the turn while the runner was released.
            with state.lock:
                active = state.running[1] if state.running is not None else row
            raw_steers = runtime.store.steers(
                sid, active["arrival"], notices_only=control.stop.is_set(),
            )
            with state.lock:
                cur_mode = state.active_turn_mode
                cur_network = state.active_turn_network
                cur_reg = state.active_turn_registration_id
            allowed = []
            for steer in raw_steers:
                if _row_ceiling_problem(
                    steer.get("ceiling"),
                    mode=cur_mode,
                    network=cur_network,
                    context="steer delivery",
                ):
                    runtime.store.mark_steer_done(
                        steer["inbox"], arrival=steer.get("arrival"),
                    )
                    continue
                steer_reg = steer.get("require_registration_id")
                if steer_reg is not None and steer_reg != cur_reg:
                    runtime.store.mark_steer_done(
                        steer["inbox"], arrival=steer.get("arrival"),
                    )
                    continue
                allowed.append(steer)
            return allowed

        control = Control(
            steers=filtered_steers,
            deliver=deliver,
            draft=lambda step, draft: runtime.draft(sid, step, draft),
            park_lock=state.lock,
            check_park=check_park,
        )
        with state.lock:
            if state.withdrawn_before_start == row["arrival"]:
                state.withdrawn_before_start = None
                if own:
                    lock.release()
                return
            if runtime.is_stopping_descendant(sid):
                runtime.store.write(
                    lambda db, _arrival=row["arrival"]: db.execute(
                        "UPDATE inbox SET status = 'done', "
                        "payload = json_set(payload, '$.withdrawn', 1) "
                        "WHERE arrival = ? AND status IN ('queued', 'delivered')",
                        (_arrival,),
                    )
                )
                if own:
                    lock.release()
                return
            current = runtime.store.query(
                "SELECT status, json_extract(payload, '$.withdrawn') AS withdrawn "
                "FROM inbox WHERE arrival = ?",
                row["arrival"],
            )
            if current and current[0]["status"] == "done" and current[0]["withdrawn"]:
                if own:
                    lock.release()
                return
            state.running = (control, row)
        try:
            runtime._run_turn(sid, row, lock, control)
        finally:
            with state.lock:
                state.running = None
            if own:
                lock.release()

    def _run_turn(self, sid, row, lock, control):
        runtime = self.runtime
        if runtime.state(sid).blocked:
            raise Refused("This session's log is blocked.")
        log = runtime.read_log(sid)
        log.lock = lock
        payload = json.loads(row["payload"])
        try:
            records, pending = self.turn_records(
                log, may_have_lost_header=row["status"] == "delivered" or bool(payload.get("resuming")),
            )
        except timeline.UNOPENABLE_LOG_ERRORS:
            runtime.state(sid).block()
            raise
        except OSError:
            raise
        except Exception as error:
            if self.fail_broken_log_turn(log, row, error=error) == row["id"]:
                return
            records, pending = self.turn_records(log)
        begun = any(
            attribution.is_turn_input(r.entry) and _matches_row_turn(r.entry, row)
            for r in records
        )
        ask = timeline.parked_ask(pending, current_turn=True)
        if payload.get("reply_to") is not None:
            # An old inbox can contain submissions from before admission checks.
            expected = payload.get("reply_kind")
            entry = ask.entry if ask is not None else None
            kind = entry.get("kind", "permission") if entry is not None else None
            private = runtime.private_ask_kinds
            reply_actor = payload.get("actor")
            is_human_reply = (
                attribution.is_user_actor(reply_actor)
                if reply_actor is not None
                else attribution.is_user_source(row["source"])
            )
            matches = (
                entry is not None and entry.id == payload["reply_to"]
                and (not expected or expected == kind)
                and (kind not in private or expected == kind)
                and (not attribution.requires_user(entry) or is_human_reply)
                and (payload.get("choice") is None or picked(ask, payload))
            )
            if matches:
                turn_id = pending[0].entry.get("inbox")
                turn_owner = attribution.entry_owner_key(pending[0].entry)
                runtime.take_reply(
                    sid, row, ask, turn_id, log, control, turn_owner=turn_owner,
                )
            else:
                # A stale submission in an older inbox cannot become a new turn.
                runtime.store.mark_steer_done(row["id"], arrival=row["arrival"])
            return
        if pending and not _matches_row_turn(pending[0].entry, row):
            raise ValueError("the queued message is not the log's open turn")
        if begun and not pending:
            raise ValueError("no open turn to resume")
        if timeline.recorded_stop(pending) is not None:
            self.settle_logged_turn(log, row)
            return
        if begun and self.settle_committed_turn(log, row):
            return
        state = runtime.state(sid)
        if begun:
            cur_info = runtime.store.session(sid)
            logged_sw = log.running_with()
            restored_mode = logged_sw.get("mode", cur_info["mode"]) if cur_info else logged_sw.get("mode")
            restored_network = logged_sw.get("network", cur_info["network"]) if cur_info else logged_sw.get("network")
            base_model = logged_sw.get("model", cur_info["model"]) if cur_info else logged_sw.get("model")
            restored_model = timeline.turn_model(pending, base_model) if base_model else base_model
            restored_effort = logged_sw.get(
                "thinking_effort", runtime.config().get("thinking_effort", "default"),
            )
            try:
                restored_reg = turn_registration_id(payload, pending)
            except Refused:
                restored_reg = None
            with state.lock:
                state.active_turn_mode = restored_mode
                state.active_turn_network = restored_network
                state.active_turn_model = restored_model
                state.active_turn_effort = restored_effort
                state.active_turn_registration_id = restored_reg
        steers = ()
        if begun and ask is None:
            stopping = control.stop.is_set()
            if (not stopping and timeline.final_answer(pending) is not None
                    and timeline.ended_fresh(pending) is None):
                steers = tuple(control.steers())
            if self.settle_saved_answer(
                log, row, records, pending, steers=steers, completed_only=stopping,
            ):
                return
        cont_overrides = payload.get("continuation_overrides") if not begun else None
        if not begun and isinstance(row_ceiling := payload.get("ceiling"), dict):
            pre_info = runtime.store.session(sid)
            if pre_info is not None:
                pre_sw = pending_switch(pre_info)
                ov_fields = (
                    cont_overrides.get("fields")
                    if isinstance(cont_overrides, dict) and isinstance(cont_overrides.get("fields"), dict)
                    else {}
                )
                eff_mode = ov_fields.get("mode", pre_sw.get("mode", pre_info["mode"]))
                eff_network = ov_fields.get("network", pre_sw.get("network", pre_info["network"]))
                if ceiling_error := _row_ceiling_problem(
                    row_ceiling,
                    mode=eff_mode,
                    network=eff_network,
                    context="queued turn execution",
                ):
                    self.refuse_queued_turn(log, row, payload, ceiling_error, info=pre_info)
                    return
        validated_continuation = None
        if isinstance(cont_overrides, dict):
            try:
                validated_continuation = runtime.validate_continuation_for_turn(sid, cont_overrides)
            except Refused as error:
                info = runtime.store.session(sid)
                self.end_unstarted_turn(
                    log, row, payload["text"], "failed",
                    child_entries=_payload_entries(payload), info=info, detail=str(error),
                )
                return
        with state.lock:
            info = runtime.store.session(sid)
            ceiling_error = None
            if not begun and info is not None and isinstance(row_ceiling := payload.get("ceiling"), dict):
                pre_sw = pending_switch(info)
                ov_fields = (
                    cont_overrides.get("fields")
                    if isinstance(cont_overrides, dict) and isinstance(cont_overrides.get("fields"), dict)
                    else {}
                )
                eff_mode = ov_fields.get("mode", pre_sw.get("mode", info["mode"]))
                eff_network = ov_fields.get("network", pre_sw.get("network", info["network"]))
                ceiling_error = _row_ceiling_problem(
                    row_ceiling,
                    mode=eff_mode,
                    network=eff_network,
                    context="queued turn execution",
                )
            if ceiling_error is None and isinstance(cont_overrides, dict):
                try:
                    runtime.apply_continuation_overrides(
                        sid, cont_overrides, validated=validated_continuation, state=state,
                    )
                except Refused as error:
                    info = runtime.store.session(sid)
                    cont_error = error
                else:
                    info = runtime.store.session(sid)
                    cont_error = None
            else:
                cont_error = None
            if ceiling_error is None:
                switch_revisions = state.switch_revisions.copy()
                pins_revision = state.pins_revision
                exec_mode = None
                exec_network = None
                exec_model = None
                exec_effort = None
                if info is not None:
                    if begun:
                        logged_sw = log.running_with()
                        exec_mode = logged_sw.get("mode", info["mode"])
                        exec_network = logged_sw.get("network", info["network"])
                        base_model = logged_sw.get("model", info["model"])
                        exec_model = timeline.turn_model(pending, base_model)
                        exec_effort = logged_sw.get(
                            "thinking_effort", runtime.config().get("thinking_effort", "default"),
                        )
                    else:
                        queued_sw = pending_switch(info)
                        exec_mode = queued_sw.get("mode", info["mode"])
                        exec_network = queued_sw.get("network", info["network"])
                        exec_model = queued_sw.get("model", info["model"])
                        exec_effort = queued_sw.get(
                            "thinking_effort", runtime.config().get("thinking_effort", "default"),
                        )
                        # An empty snapshot must also survive an ask and server restart.
                        state.active_turn_pins = info.get("pins") or "{}"
                    state.active_turn_mode = exec_mode
                    state.active_turn_network = exec_network
                    state.active_turn_model = exec_model
                    state.active_turn_effort = exec_effort
        if ceiling_error is not None:
            self.refuse_queued_turn(log, row, payload, ceiling_error, info=info)
            return
        if cont_error is not None:
            self.end_unstarted_turn(
                log, row, payload["text"], "failed",
                child_entries=_payload_entries(payload), info=info, detail=str(cont_error),
            )
            return
        if begun and control.stop.is_set():
            runtime.repair_end(
                log, pending, row, "interrupted", control.stop_detail,
                stopped=True, info=info, actor=control.stop_actor,
            )
            self.settle_ended_ask(log, row, "interrupted", info=info)
            return
        try:
            registration_id = self.required_registration(payload, pending, records, info=info)
        except Refused as error:
            if begun:
                self.deny_resumption(log, row, pending, error, info=info)
            else:
                self.end_unstarted_turn(log, row, payload["text"], "failed",
                                        child_entries=_payload_entries(payload), info=info, detail=str(error))
            return
        with state.lock:
            state.active_turn_registration_id = registration_id
        text = payload["text"]
        child_entries = _payload_entries(payload)
        workspace = Path(info["workspace"])
        if not workspace.is_dir():
            runtime.end_for_missing_workspace(
                sid, row, log, records, begun, text, workspace,
                child_entries=child_entries, registration_id=registration_id, info=info,
            )
            return
        try:
            session = runtime.harness_for_turn(
                sid, log, records, begun, info=info,
                switch_revisions=switch_revisions, pins_revision=pins_revision,
            )
        except Exception as error:
            if begun and isinstance(error, ModelAuthorizationError):
                self.deny_resumption(log, row, pending, error, info=info)
                return
            if (begun and isinstance(error, (UnsupportedModelRequest, entries.UnsupportedCondition))
                    and self.settle_saved_answer(
                        log, row, records, pending, info=info,
                    )):
                return
            if isinstance(error, ModelAuthorizationError):
                outcome, failure = "failed", {"detail": str(error)}
            else:
                outcome, failure = "crashed", {"error": traceback.format_exc()}
            if begun:
                runtime.store.begin(row["arrival"], sid)
                runtime.repair_end(log, pending, row, outcome, info=info, **failure)
                self.settle_ended_ask(log, row, outcome, info=info)
            else:
                self.end_unstarted_turn(log, row, text, outcome, child_entries=child_entries,
                                        registration_id=registration_id, info=info, **failure)
            return
        if begun:
            try:
                turn = session.resume(
                    inbox=row["id"], control=control, steers=steers,
                    registration_id=registration_id,
                )
                # Append happens outside state.lock (no fsync under lock); inbox
                # transition serializes under state.lock with check_expected_seq.
                with state.lock:
                    runtime.store.begin(row["arrival"], sid)
            except ModelAuthorizationError as error:
                self.deny_resumption(log, row, pending, error, info=info)
                return
            except entries.UnsupportedCondition as error:
                runtime.store.begin(row["arrival"], sid)
                runtime.repair_end(log, pending, row, "failed", str(error), info=info)
                self.settle_ended_ask(log, row, "failed", info=info)
                return
        else:
            carried = {
                name: payload[name] for name in runtime.message_fields()
                if payload.get(name) is not None and name != "attachments"
            }
            if child_entries:
                carried["entries"] = child_entries
            if registration_id is not None:
                carried["require_registration_id"] = registration_id
            turn = session.open_turn(
                text, inbox=row["id"], source=row["source"], control=control,
                continued=bool(payload.get("continue")),
                queued=bool(payload.get("follow_up")),
                carried=carried,
            )
            with state.lock:
                runtime.store.begin(row["arrival"], sid)
        runtime.finish_turn(sid, session, turn, row, registration_id=registration_id, info=info)

    def end_for_missing_workspace(self, sid, row, log, records, begun, text, workspace,
                                  *, child_entries=(), registration_id=None, info=None):
        """End the turn, its history kept: no command can run in a folder that
        isn't there."""
        runtime = self.runtime
        detail = f"this session's workspace {workspace} is gone"
        pending = timeline.unfinished_turn(records)
        if begun and self.settle_saved_answer(
            log, row, records, pending, info=info,
        ):
            return
        if begun:
            runtime.store.begin(row["arrival"], sid)
            runtime.repair_end(log, pending, row, "failed", detail, info=info)
            self.settle_ended_ask(log, row, "failed", info=info)
        else:
            self.end_unstarted_turn(log, row, text, "failed", child_entries=child_entries,
                                    registration_id=registration_id, info=info, detail=detail)

    def finish_turn(self, sid, session, turn, row, *, registration_id=None, info=None):
        """Run the turn, then settle its row: done, or still delivered while it
        waits on an ask."""
        runtime = self.runtime
        if info is None and isinstance(getattr(session, "header_fields", None), dict):
            info = session.header_fields.get("row")
        registration_id = turn.registration_id or registration_id
        registration = (nullcontext() if registration_id is None else
                        runtime.services["models"].require_registration(session, registration_id))
        try:
            with registration:
                outcome = session.run(turn)
        except Exception:
            records = session.log.branch()
            index = terminal_index(records, row["id"], row.get("owner_key", ""))
            if index is None:
                raise
            outcome = records[index].entry.get("outcome")
        if outcome == "waiting":
            pending_turn = session.log.unfinished_turn()
            ask = timeline.parked_ask(pending_turn, current_turn=True)
            if runtime.is_stopping_descendant(sid):
                runtime.repair_end(
                    session.log, pending_turn, row, "stopped",
                    "ancestor stop", stopped=True, info=info,
                )
                self.settle_ended_ask(session.log, row, "stopped", info=info)
                return
            turn_owner = row.get("owner_key", "")
            with runtime.state(sid).lock:
                parked_pins = runtime.state(sid).active_turn_pins
            if turn_owner or parked_pins is not None:
                runtime.store.park(sid, ask, row["id"], turn_owner, parked_pins)
            else:
                runtime.store.park(sid, ask, row["id"])
            if runtime.is_stopping_descendant(sid):
                runtime.repair_end(
                    session.log, pending_turn, row, "stopped",
                    "ancestor stop", stopped=True, info=info,
                )
                self.settle_ended_ask(session.log, row, "stopped", info=info)
                return
            if ask.entry.get("kind") == "observation":
                for service in runtime.services.values():
                    service.observing(sid, ask)
            else:
                runtime.turn_ended(sid, outcome, info=info)
            return
        records = session.log.branch()
        index = terminal_index(records, row["id"], row.get("owner_key", ""))
        end = records[index] if index is not None else None
        branch = records[:index + 1] if end is not None else ()
        ended = "failed" if outcome in FAILED else "idle"
        use_records = None
        if end is not None and (info is None or info.get("parent") is not None):
            use_records = tuple(r for r in session.log.records() if r.seq <= end.seq)
        writes, prepared = self.prepare_receipts(
            sid, branch, end, info=info, use_records=use_records,
        )
        tracked = self.is_tracked_terminal(sid, end, writes, info=info)
        with runtime.state(sid).lock:
            runtime.state(sid).active_turn_pins = None
            runtime.state(sid).active_turn_mode = None
            runtime.state(sid).active_turn_network = None
            runtime.state(sid).active_turn_model = None
            runtime.state(sid).active_turn_effort = None
            runtime.state(sid).active_turn_registration_id = None
            # Its stops done with it; its rows in step up to its turn_end
            runtime.store.finish(row["arrival"], sid, ended, session.log.last_seq,
                                 receipt=end if tracked else None, receipt_writes=writes)
        runtime.turn_ended(
            sid, outcome, records=branch, receipt=end, info=info, prepared=prepared,
        )

    def take_reply(self, sid, row, ask, turn_id, log, control, *, turn_owner=None):
        """The parked session's next message is the reply to its ask: what it
        answers is the reply step's (a service's, permissions/service.py: the box's
        choice, or words the consent check reads), or else the choice picked
        at the box alone. A yes runs the call; anything else cancels the ask
        and joins the turn as a message. The box's No declines the call and
        ends the turn."""
        runtime = self.runtime
        if runtime.state(sid).blocked:
            raise Refused("This session's log is blocked.")
        try:
            records, pending = self.turn_records(log)
        except timeline.UNOPENABLE_LOG_ERRORS:
            runtime.state(sid).block()
            raise
        payload = json.loads(row["payload"])
        if turn_owner is None and pending:
            turn_owner = attribution.entry_owner_key(pending[0].entry)
        turn_rows = (
            runtime.store.query(
                "SELECT * FROM inbox WHERE session = ? AND id = ? AND owner_key = ? "
                "ORDER BY (status = 'delivered') DESC, arrival DESC LIMIT 1",
                sid, turn_id, turn_owner,
            )
            if turn_owner is not None
            else []
        )
        if not turn_rows:
            turn_rows = runtime.store.query(
                "SELECT * FROM inbox WHERE session = ? AND id = ? "
                "ORDER BY (status = 'delivered') DESC, arrival DESC LIMIT 1",
                sid, turn_id,
            )
        turn_row = turn_rows[0]
        info = runtime.store.session(sid)
        entry = ask.entry
        try:
            registration_id = self.required_registration(
                json.loads(turn_row["payload"]), pending, records, info=info,
            )
            session = runtime.harness_for_turn(sid, log, records, begun=True, info=info)
            registration_id = session.restore_turn_model(pending, registration_id=registration_id)
        except (Refused, ModelAuthorizationError) as error:
            self.deny_resumption(log, turn_row, pending, error, parked=ask, info=info)
            return
        except entries.UnsupportedCondition as error:
            runtime.repair_end(log, pending, turn_row, "failed", str(error), info=info)
            self.settle_ended_ask(log, turn_row, "failed", reply_id=row["id"], info=info)
            return
        logged_reply_sw = log.running_with()
        restored_mode = logged_reply_sw.get("mode", info["mode"]) if info else logged_reply_sw.get("mode")
        restored_network = logged_reply_sw.get("network", info["network"]) if info else logged_reply_sw.get("network")
        state = runtime.state(sid)
        with state.lock:
            state.active_turn_mode = restored_mode
            state.active_turn_network = restored_network
            state.active_turn_model = session.model.name
            state.active_turn_effort = getattr(session.model, "effort", None) or logged_reply_sw.get(
                "thinking_effort", runtime.config().get("thinking_effort", "default"),
            )
            state.active_turn_registration_id = registration_id
        if _row_ceiling_problem(
            payload.get("ceiling"),
            mode=restored_mode,
            network=restored_network,
            context="parked reply delivery",
        ):
            # Refuse delivering a capped caller's reply into a wider restored harness,
            # leaving the parked ask open for an authorized caller.
            runtime.store.mark_steer_done(row["id"], arrival=row["arrival"])
            return
        assistant = session.saved_parked_reply(pending, ask)
        text = payload["text"]
        child_entries = _payload_entries(payload)
        try:
            reply_payload = {**payload, "source": row["source"]}
            choice, verdict = runtime.reply_step(
                sid, ask, reply_payload, model=session.model.name,
                registration_id=registration_id,
            )
        except QuotaExhausted as error:
            outcome = session.end_parked_for_quota(
                pending, ask, error.report, reply_id=row["id"], source=row["source"], text=text,
                child_entries=child_entries,
            )
            self.settle_ended_ask(log, turn_row, outcome, info=info)
            return
        except ModelAuthorizationError as error:
            self.deny_resumption(log, turn_row, pending, error, parked=ask, info=info)
            return
        yes = choice is not None and choice != NO
        fields = {
            "ask": entry.id, "yes": yes, "inbox": row["id"],
            "source": row["source"], "text": text, "consent": verdict,
        }
        if child_entries:
            fields["entries"] = child_entries
        if payload.get("actor") is not None:
            fields["actor"] = payload["actor"]
        if payload.get("sender_session"):
            fields["sender_session"] = payload["sender_session"]
        if choice is not None:
            fields["choice"] = choice
        if kind := entry.get("kind"):
            fields["kind"] = kind
        if kind == "question":
            fields["yes"] = False
            if payload.get("choice") is not None:
                fields["text"] = entry.get("choice_labels").get(choice, text)
        state = runtime.state(sid)
        with state.lock:
            # Keep reply append, close_ask, and state.running handoff atomic under state.lock.
            turn = session.reply(fields, control=control, admitted=True, assistant=assistant)
            runtime.store.close_ask(
                entry.id, row["id"], fields["yes"], row["source"],
                arrival=row["arrival"],
            )
            # A stop now belongs to the parked turn, not to the reply
            state.running = (control, turn_row)
        runtime.finish_turn(sid, session, turn, turn_row, registration_id=registration_id, info=info)

    def reply_step(self, sid, ask, payload, *, model, registration_id=None):
        """(choice, verdict) for a reply to a parked ask."""
        runtime = self.runtime
        for service in runtime.services.values():
            answer = service.reply(
                sid, ask, payload, model=model, registration_id=registration_id,
            )
            if answer is not None:
                return answer
        return picked(ask, payload), None

    def configure_session(self, sid, session, info):
        # Its header, when its first turn writes it, carries its row.
        session.header_fields = {"row": self.runtime.header_row_for(sid, info)}
        # Delegate from the same row that built the sandbox, including on resume.
        # A session/set may already have committed the next turn's permissions.
        pins = info.get("pins")
        session.tool_context["turn_authority"] = MappingProxyType({
            **{key: info.get(key) for key in ("mode", "network", "workspace", "confinement", "parent")},
            "pins": pins if isinstance(pins, str) else json.dumps(pins or {}),
        })

    def _install_session(self, sid, session, info):
        self.configure_session(sid, session, info)
        session.write_turn_end = lambda sess, fields, _info=info: self.write_terminal_record(
            sid, sess.log, fields, info=_info, session=sess,
        )
        state = self.runtime.state(sid)
        with state.lock:
            state.harness = session
            if isinstance(info, dict):
                if info.get("mode") is not None:
                    state.active_turn_mode = info["mode"]
                if info.get("network") is not None:
                    state.active_turn_network = info["network"]
        self.runtime.session_built(sid, session)

    def harness_for_turn(self, sid, log, records, begun, *, info, switch_revisions=None,
                         pins_revision=None):
        """The harness a turn runs on. A new turn takes what the user set
        since the last one (mode, model, workspace, thinking effort, and services),
        logged as a switch, a note the model reads when it names what the
        agent knows of itself; a begun one (parked, or cut off by a restart)
        keeps what it started with. For a new turn, take the queued settings
        and their revisions from the same snapshot."""
        runtime = self.runtime
        logged = log.running_with()
        head = records[0] if records else None
        needs_model_settings = (
            head is not None and (head.entry.get("needs_model_settings") or timeline.matches_repair_header(head, sid))
            and not {"price", "reference_price", "billing"} <= log.settings_now().keys()
        )
        state = runtime.state(sid)
        if begun:
            restored = {**info, **logged, "_resuming": True}
            with state.lock:
                parked_pins = state.active_turn_pins
                state.active_turn_mode = restored.get("mode")
                state.active_turn_network = restored.get("network")
            if parked_pins is None:
                open_ask = runtime.store.open_ask(sid)
                if open_ask is not None and open_ask.get("turn_pins") is not None:
                    parked_pins = open_ask["turn_pins"]
            if parked_pins is not None:
                # Retain the parked turn's original pins instead of next-turn DB retunes,
                # and repopulate active_turn_pins so a second park in this turn also keeps them.
                restored["pins"] = parked_pins
                with state.lock:
                    if state.active_turn_pins is None:
                        state.active_turn_pins = parked_pins
            restored["_turn_model"] = timeline.turn_model(timeline.unfinished_turn(records), restored["model"])
            session = runtime.harness(sid, log, info=restored)
            if needs_model_settings and records:
                pending = timeline.unfinished_turn(records)
                cut_at = pending[-1].time if pending else records[-1].time
                if replay.system_now(records) is None:
                    session.rebuild_system("model", recorded_at=cut_at)
                session.write(
                    "switch",
                    time=cut_at,
                    **{"from": {}, "to": {}, "settings": session.fresh_settings},
                )
                log.sync()
                session.settings = session.fresh_settings
            return session
        queued = pending_switch(info)
        effort_resets = queued.pop(EFFORT_RESETS, {})
        switch_actors = queued.pop(SWITCH_ACTORS, {})
        switch_from = queued.pop(SWITCH_FROM, {})
        with state.lock:
            pins_dirty = state.pins_dirty
            if pins_dirty and (pins_revision is None or state.pins_revision == pins_revision):
                state.pins_dirty = False
        if not queued and not needs_model_settings:
            if pins_dirty:
                with state.lock:
                    keep_dirty = (
                        pins_revision is not None and state.pins_revision != pins_revision
                    )
                    state.clear_harness()
                    if keep_dirty:
                        state.pins_dirty = True
            return runtime.harness(sid, log, info=info)
        switch = queued
        with state.lock:
            keep_dirty = pins_revision is not None and state.pins_revision != pins_revision
            state.clear_harness()
            if keep_dirty:
                state.pins_dirty = True
        # The switch carries settings without a session column.
        session = runtime.harness(sid, log, info={**info, **switch})
        had_records = bool(records)
        if had_records:
            before = logged
            changes = {name: (before.get(name), new) for name, new in switch.items()
                       if before.get(name) != new}
        else:
            changes = {
                name: (switch_from.get(name), new)
                for name, new in switch.items()
                if name in switch_actors and switch_from.get(name) != new
            }
        # Consume the fork header's pending switch durably, even when it was
        # cancelled back to the copied settings before this turn.
        inherited_switch = (
            queued and head and (head.entry.get("row") or {}).get("switch")
            and not any(timeline.is_switch(record) for record in records
                        if record.seq > attribution.copied_through(head))
        )
        # A first-turn selection belongs to the header even when no switch
        # note is needed. Readers must see it before the database queue clears.
        if not had_records and (queued or effort_resets):
            session.write_header()
            records = log.branch()
        if (changes or needs_model_settings or inherited_switch) and (had_records or changes):
            if had_records and "model" in changes:
                # A new model loses the cache anyway: the system message is
                # written again for it, which names it
                session.rebuild_system("model")
            groups = []
            last_key = None
            for name, change in changes.items():
                actor = switch_actors.get(name)
                key = json.dumps(actor, sort_keys=True) if actor is not None else None
                if groups and key == last_key:
                    groups[-1][1][name] = change
                else:
                    groups.append((actor, {name: change}))
                    last_key = key
            if not groups:
                fallback_actor = next(iter(switch_actors.values()), None)
                groups = [(fallback_actor, {})]
            progressive_settings = dict(log.settings_now())
            if not had_records:
                for name, (old, _) in changes.items():
                    if old is not None:
                        progressive_settings[name] = old
            for idx, (group_actor, group_changes) in enumerate(groups):
                is_last = idx == len(groups) - 1
                if is_last:
                    entry_settings = session.fresh_settings
                else:
                    for name, (_, new) in group_changes.items():
                        progressive_settings[name] = new
                    entry_settings = dict(progressive_settings)
                moved = {
                    "from": {name: old for name, (old, _) in group_changes.items()},
                    "to": {name: new for name, (_, new) in group_changes.items()},
                    "settings": entry_settings,
                }
                if group_actor is not None:
                    moved["actor"] = group_actor
                seen = {k: v for k, v in group_changes.items() if k in timeline.MODEL_VISIBLE}
                if seen:
                    # The model reads what changed of what it knows of itself
                    session.write(
                        "note",
                        kind="switch",
                        text=switch_note(seen, session, actor=group_actor),
                        **moved,
                    )
                else:
                    # Nothing visible to the model changed.
                    session.write("switch", **moved)
            session.settings = session.fresh_settings
        if effort_resets:
            # A restart can leave the note in the log beside its queued reset.
            saved = {record.entry.id for record in records
                     if record.entry.get("kind") == "effort_selection"}
            for reset in effort_resets.values():
                if reset["entry_id"] not in saved:
                    text = PROMPTS.notice("effort_selection", text=effort_reset_text(reset))
                    session.write("note", entry=entries.make("note", id=reset["entry_id"]),
                                  kind="effort_selection", text=text)
        if queued or needs_model_settings:
            log.sync()
        if queued:
            with state.lock:
                current = pending_switch(runtime.store.session(sid))
                pending_resets = current.pop(EFFORT_RESETS, {})
                pending_actors = current.pop(SWITCH_ACTORS, {})
                pending_from = current.pop(SWITCH_FROM, {})
                for name, value in queued.items():
                    if (current.get(name) == value
                            and state.switch_revisions.get(name) == switch_revisions.get(name)):
                        current.pop(name, None)
                        pending_resets.pop(name, None)
                        pending_actors.pop(name, None)
                        pending_from.pop(name, None)
                        state.switch_revisions.pop(name, None)
                if pending_resets:
                    current[EFFORT_RESETS] = pending_resets
                remaining_actors = {
                    name: actor for name, actor in pending_actors.items()
                    if name in current
                }
                if remaining_actors:
                    current[SWITCH_ACTORS] = remaining_actors
                remaining_from = {
                    name: val for name, val in pending_from.items()
                    if name in current
                }
                if remaining_from:
                    current[SWITCH_FROM] = remaining_from
                runtime.store.update_session(sid, switch=json.dumps(current) if current else None)
        return session

    def harness(self, sid, log=None, info=None):
        """Build once per runtime; the harness owns its history on disk.
        `info`: the session's row, or what its log runs with (a begun turn)."""
        runtime = self.runtime
        state = runtime.state(sid)
        if (state.harness is not None and state.harness.main_model is None
                and not (info and info.get("_resuming"))):
            state.clear_harness()
        if state.harness is None:
            if info is None:
                info = runtime.store.session(sid)
            session = runtime.make_session(sid, info, log=log or runtime.log(sid),
                                        ask=PARK)
            self._install_session(sid, session, info)
        elif log is not None:
            session = state.harness
            session.log.lock = log.lock
            session.log.last_seq = None
            if session.log.branch():
                session.restore(session.log)
        return state.harness

    def append_between_turns(self, sid, refused, type, **fields):
        """Append a record to a session's log while no turn runs or waits for
        an answer (a grant taken back, permissions/service.py); else Refused,
        with `refused`."""
        runtime = self.runtime
        state = runtime.state(sid)
        with state.lock:
            if state.blocked:
                raise Refused("This session's log is blocked.")
            row = runtime.store.session(sid)
            if (row is None or state.runner is not None or runtime.store.has_queued(sid)
                    or row["state"] in ("running", "waiting")):
                raise Refused(refused)
            lock = runtime.session_lock(sid)
            try:
                log = self._prepare_idle_side_log(sid, lock)
                lock.acquire()
                self.check_side_log(log)
                log.append(type, **fields)
            except timeline.UNOPENABLE_LOG_ERRORS as error:
                state.block()
                raise Refused(str(error)) from None
            except (Busy, DamagedLog) as error:
                raise Refused(str(error)) from None
            finally:
                lock.release()

    def prepare_side_writer(self, sid, *, timeout=10.0):
        """Check for a writable log before billing."""
        self._side_record(sid, None, timeout)

    def append_side_record(self, sid, entry, *, timeout=10.0, expected_seq=None,
                           before_append=None):
        """Append a non-turn entry through the session's single writer."""
        if expected_seq is None and before_append is None:
            return self._side_record(sid, entry, timeout)
        return self._side_record(
            sid, entry, timeout, expected_seq=expected_seq, before_append=before_append,
        )

    def _initial_header(self, log, sid, info):
        """Record session settings without opening a model until the first turn."""
        settings = {name: info[name] for name in (*timeline.CORE_SWITCHABLE, "confinement")}
        log.append("session", model=info["model"], mode=info["mode"], settings=settings,
                   row=self.runtime.header_row_for(sid, info), needs_model_settings=True)

    def _seq_advanced_after_race(self, sid, expected_seq, current_seq):
        mismatch = self.runtime.check_expected_seq(sid, expected_seq)
        if mismatch is not None:
            return mismatch
        return {
            "status": "seq_advanced",
            "current_seq": current_seq,
            "events": [],
        }

    def _side_record(self, sid, entry, timeout, *, expected_seq=None, before_append=None):
        start_if_empty = entry is not None and entries.has(entry, "starts_log")
        runtime = self.runtime
        if runtime.store.session(sid) is None:
            raise Refused(f"no session {sid!r}")
        state = runtime.state(sid)
        deadline = time.monotonic() + timeout
        while True:
            with state.lock:
                try:
                    if runtime.store.session(sid) is None:
                        raise Refused(f"no session {sid!r}")
                    if state.blocked:
                        raise Refused("This session's log is blocked.")
                    if expected_seq is not None:
                        mismatch = runtime.check_expected_seq(sid, expected_seq)
                        if mismatch is not None:
                            return mismatch
                    if state.runner is None:
                        lock = runtime.session_lock(sid)
                        log = runtime.log(sid, lock) if start_if_empty else self._prepare_idle_side_log(sid, lock)
                        lock.acquire()
                        try:
                            if start_if_empty and not log.records() and not log.has_torn_tail():
                                info = runtime.store.session(sid)
                                if info is None or has_established_log(info):
                                    raise Refused("This session's log header is missing.")
                                self._initial_header(log, sid, info)
                            self.check_side_log(log)
                            if entry is not None:
                                if expected_seq is not None:
                                    appended, outcome = log.append_if_seq(
                                        entry,
                                        expected_seq=expected_seq,
                                        before_append=before_append,
                                    )
                                    if not appended:
                                        return self._seq_advanced_after_race(
                                            sid, expected_seq, outcome,
                                        )
                                    return outcome
                                if before_append is not None:
                                    before_append()
                                return log.append(entry)
                            return None
                        finally:
                            lock.release()
                    harness = state.harness
                    if harness is not None:
                        log = harness.log
                        if log.lock is not None and log.lock.held:
                            self.check_side_log(log)
                            if entry is not None:
                                if expected_seq is not None:
                                    appended, outcome = log.append_if_seq(
                                        entry,
                                        expected_seq=expected_seq,
                                        before_append=before_append,
                                    )
                                    if not appended:
                                        return self._seq_advanced_after_race(
                                            sid, expected_seq, outcome,
                                        )
                                    return outcome
                                if before_append is not None:
                                    before_append()
                                return log.append(entry)
                            return None
                except timeline.UNOPENABLE_LOG_ERRORS as error:
                    state.block()
                    raise Refused(str(error)) from None
                except (Busy, DamagedLog) as error:
                    raise Refused(str(error)) from None
            if time.monotonic() >= deadline:
                raise Refused("wait limit exceeded for session writer")
            time.sleep(0.02)

    def check_side_log(self, log):
        records = log.records()
        if log.has_torn_tail():
            raise DamagedLog(f"torn session log at {log.path}")
        if not records or not entries.has(records[0].entry, "header"):
            raise Refused("this session has no log to write")
        if not os.access(log.path, os.W_OK):
            raise Refused("The session log could not be opened for append.")

    def _prepare_idle_side_log(self, sid, lock):
        log = self.runtime.log(sid, lock)
        self.check_side_log(log)
        return log

    def run_on_session(self, sid, name, fn, *, if_busy=None, precheck=None):
        """Run `fn(session)` on a background thread held as `sid`'s runner.

        When the session is busy, call `if_busy(harness, row)` under
        `state.lock` and return its result (or raise Refused when `if_busy`
        is None). When idle, run `precheck()` under `state.lock` before
        holding the runner and starting the thread, then return None.
        """
        runtime = self.runtime
        if runtime.store.session(sid) is None:
            raise Refused(f"no session {sid!r}")
        state = runtime.state(sid)
        with state.lock:
            if not runtime.accepting:
                raise Refused("the server is shutting down")
            if state.blocked:
                raise Refused("This session's log is blocked.")
            row = runtime.store.session(sid)
            if row is None:
                raise Refused(f"no session {sid!r}")
            try:
                self.check_turn_log(sid, require_whole=True)
            except (DamagedLog, *timeline.UNOPENABLE_LOG_ERRORS) as error:
                raise Refused(str(error)) from None
            busy = (state.runner is not None or runtime.store.has_queued(sid)
                    or row["state"] in ("running", "waiting"))
            if busy:
                if if_busy is None:
                    raise Refused("the session is busy")
                return if_busy(state.harness, row)
            if precheck is not None:
                precheck()
            thread = threading.Thread(
                target=runtime._run_on_session, args=(sid, state, fn),
                name=f"{name}-{sid}", daemon=True,
            )
            runtime.hold_runner(state, thread)
        thread.start()
        return None

    def _run_on_session(self, sid, state, fn):
        runtime = self.runtime
        lock = runtime.session_lock(sid)
        try:
            try:
                lock.acquire()
                try:
                    log = runtime.log(sid, lock)
                    self.check_turn_log(sid, log=log, require_whole=True)
                    fn(runtime.harness(sid, log))
                finally:
                    with state.lock:
                        lock.release()
            except Exception:
                traceback.print_exc()
            finally:
                with state.lock:
                    # Its last word is still to say, as a turn runner's is
                    runtime.let_go(state, leaving=True)
            self.publish_settled(sid)
        finally:
            runtime.said_last_word(sid, state)
