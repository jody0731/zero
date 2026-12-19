"""Server service for executable Python workschemes, trust gates, and durable replay."""

import asyncio
from concurrent.futures import ThreadPoolExecutor, wait as cf_wait
import inspect
import json
import sqlite3
import sys
import threading
import time
import traceback
from collections.abc import Mapping
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import dataclass, field, replace
from datetime import datetime

from core import attribution, entries, timeline
from protocol import messages
from core.json_schema import schema_problem
from core.tools import Result
from server import agent_scope, observations
from server.idempotency import caller_scope, request_hash
from server.services import Principal, Refused, Service
from server.session_actions import ID_TRIES, new_id
from components.workschemes import discovery, host, questions, trust
from components.workschemes.prompts import PROMPTS
from components.workschemes.engine import (
    ReplayLog,
    execute_workscheme_run,
    is_step_key_under_prefix,
    validate_json_value,
)
from components.workschemes.entries import (
    WORKSCHEME_ENDED_TYPE,
    WORKSCHEME_STARTED_TYPE,
    WORKSCHEME_STEP_COMPLETED_TYPE,
    WORKSCHEME_STEP_STARTED_TYPE,
    WORKSCHEME_STOPPING_TYPE,
    make_workscheme_ended_entry,
    make_workscheme_started_entry,
    make_workscheme_stopping_entry,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS workscheme_runs (
    session TEXT PRIMARY KEY REFERENCES sessions(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    scope TEXT NOT NULL,
    path TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    workspace TEXT,
    args_json TEXT NOT NULL DEFAULT '{}',
    ceiling_json TEXT,
    commissioned_by_json TEXT,
    project_id TEXT,
    owner_key TEXT NOT NULL DEFAULT '',
    request_id TEXT,
    request_digest TEXT,
    status TEXT NOT NULL,
    outcome TEXT,
    result_json TEXT,
    error TEXT,
    elapsed_seconds REAL,
    started_at REAL NOT NULL,
    ended_at REAL
);
CREATE INDEX IF NOT EXISTS workscheme_runs_request ON workscheme_runs (owner_key, request_id);
CREATE TABLE IF NOT EXISTS workscheme_children (
    session TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    child_session TEXT NOT NULL,
    step_key TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (session, child_session)
);
CREATE INDEX IF NOT EXISTS workscheme_children_by_child ON workscheme_children (child_session);
"""

_TERMINAL_STATUSES = frozenset(("completed", "failed", "stopped"))


@dataclass(slots=True)
class _RunHandle:
    """Active in-memory handle for one running or stopping workscheme coroutine."""

    run_id: str
    started_at: float
    done_event: threading.Event = field(default_factory=threading.Event)
    task_done_event: threading.Event = field(default_factory=threading.Event)
    task: asyncio.Task | None = None
    cancel_reason: str | None = None
    closing: bool = False
    parked_ask_id: str | None = None
    pending_cleanup: bool = False
    pending_outcome: str | None = None
    pending_error: str | None = None
    settling: bool = False
    finished: bool = False
    quiesce_failures: int = 0


def _parse_json(raw, default=None):
    if raw is None:
        return default
    if isinstance(raw, (dict, list)):
        return raw
    if not isinstance(raw, str):
        return default
    try:
        return json.loads(raw)
    except ValueError:
        return default


def _format_run_summary(row, children):
    if row is None:
        return None
    return {
        "name": row["name"],
        "scope": row["scope"],
        "path": row["path"],
        "sha256": row["sha256"],
        "status": row["status"],
        "outcome": row["outcome"],
        "result": _parse_json(row["result_json"], None),
        "error": row["error"],
        "elapsed_seconds": row["elapsed_seconds"],
        "started_at": row["started_at"],
        "ended_at": row["ended_at"],
        "children": list(children),
    }


def _iso_to_timestamp(iso_str, fallback):
    if not isinstance(iso_str, str):
        return fallback
    try:
        return datetime.fromisoformat(iso_str).timestamp()
    except ValueError:
        return fallback


class SessionWorkschemes:
    """Scope internal tools to this active turn, including a pending switch's old settings."""

    def __init__(self, service, sid, session):
        self.service = service
        self.sid = sid
        self.session = session

    def save_scope(self, scope):
        # A guided design has one destination selected by the person starting it.
        row = self.session.tool_context["turn_authority"]
        selected = agent_scope.read_pins(row).get("agent", {}).get("workscheme_destination")
        if selected and scope and selected != scope:
            raise Refused(f"This design saves in {selected} scope.")
        return selected or scope or "user"

    def save_path(self, name, scope):
        if scope == "user":
            root = self.service._user_workschemes_root()
            folder = root.parent.resolve() / root.name
        else:
            folder = self.session.tool_context["sandbox"].workspace / ".zero" / "workschemes"
        self.session.tool_context["sandbox"].check_publication(folder, project=scope == "project")
        return folder / f"{name}.py"

    def review(self, args, notes):
        try:
            scope = self.save_scope(args.get("scope"))
            name = discovery.validate_workscheme_name(args.get("name"))
            source = args.get("source") or ""
            data = source.encode("utf-8")
            discovery.validate_program(data)
            path = self.save_path(name, scope)
        except (Refused, ValueError, OSError):
            # Invalid saves fail in the tool before publication.
            return None
        if scope != "user":
            return None
        if notes is not None:
            notes.setdefault("workscheme_save", [str(path), discovery.compute_sha256(data)])
        return {
            "rule": "workscheme_save", "reason": f"Save {name} in the global library",
            "fact": f"{path}\n\n{source}",
            "requires_user": True, "require_direct_approval": True,
        }

    def call(self, action, **options):
        try:
            result = self._call(action, options)
            fields = {}
            if action == "save":
                fields["saved_workscheme"] = {k: result["workscheme"][k] for k in ("name", "scope", "sha256")}
            if action == "run":
                fields["run_id"] = result["agent_id"]
            return Result(json.dumps(result, ensure_ascii=False), fields=fields)
        except (Refused, ValueError, OSError) as exc:
            return Result(str(exc), failed=True)

    def _call(self, action, options):
        context = self.session.tool_context
        agents = context.get("session_subagents")
        if not agents or not agents.can_start():
            raise Refused("Workschemes require subagents.")
        runtime = self.service.runtime
        sid = self.sid
        row = context["turn_authority"]
        pins = agent_scope.read_pins(row)
        mode = context["mode"]
        network = self.session.settings.get("network") or row["network"]
        root = context["sandbox"].workspace
        workspace = None if root == root.parent else str(root)
        caller = Principal(
            actor=attribution.Actor("caller", sid, f"Agent {sid}"),
            max_mode=mode, max_network=network,
        )
        fields = {key: value for key, value in options.items() if value is not None}
        fields.update(workspace=workspace)
        if action != "run":
            if action == "save":
                scope = fields["scope"] = self.save_scope(fields.get("scope"))
                path = self.save_path(fields.get("name"), scope)
                review = fields.pop("review", None)
                if (mode == "workspace" and scope == "user") or review is not None:
                    source = fields.get("script") or ""
                    if review != [str(path), discovery.compute_sha256(source.encode("utf-8"))]:
                        raise Refused("The reviewed destination or Python source differs from this save.")
            return self.service.catalog({"action": action, **fields}, caller, sandbox=context["sandbox"])
        if agents.max_depth() and agents.depth() >= agents.max_depth():
            raise Refused("This agent has reached its subagent depth limit.")
        budget, timeout = agents.remaining_limits()
        if any(value is not None and value <= 0 for value in (budget, timeout)):
            raise Refused("The agent has exhausted its budget or timeout.")
        bounds = {k: pins[k] for k in (
            "writable_paths", "managed_worktree", "agent_workspace", "tools",
        ) if k in pins}
        if budget is not None:
            bounds["budget_weighted_tokens"] = budget
        if timeout is not None:
            bounds["timeout_seconds"] = timeout
        fields.setdefault("id", new_id())
        fields["source"] = f"agent:{sid}"
        run = self.service.launch(fields, caller, parent=sid, bounds=bounds)
        return runtime.services["agents"].snapshot(agent_scope.agent(sid), run)


class WorkschemesService(Service):
    name = "workschemes"
    schema = SCHEMA
    tables = ("workscheme_runs", "workscheme_children")
    volatile_replies = ("workscheme/run",)
    principal_messages = ("workscheme/catalog", "workscheme/design", "workscheme/run")
    deferred_wait_messages = ("workscheme/run",)

    def __init__(self, clock=time.time):
        self.clock = clock
        # Leaf lock guarding `_active_runs`, `_loop`, `_loop_thread`, `_executor`,
        # and `_inflight_step_futures`. Never held across state.lock, Writer, or I/O.
        self._lock = threading.Lock()
        self._active_runs = {}
        self._stopping_runs = set()
        self._known_runs = set()
        self._inflight_step_futures = {}
        self._loop = None
        self._loop_thread = None
        self._executor = None
        self._shutting_down = False
        self._questions_lock = threading.Lock()
        # Leaf lock serializing concurrent duplicate `(owner_key, request_id)` launches.
        self._inflight_lock = threading.Lock()
        self._inflight_requests = {}

    def session_built(self, sid, session):
        session.tool_context["session_workschemes"] = SessionWorkschemes(self, sid, session)

    def messages(self):
        return {
            "workscheme/catalog": self.catalog,
            "workscheme/design": self.design,
            "workscheme/run": self.run_workscheme_message,
        }

    def _user_workschemes_root(self):
        return self.runtime.paths.workschemes

    def _projects_service(self):
        return self.runtime.services.get("projects")

    def _ensure_loop(self):
        """Lazily start the single shared background asyncio event loop thread under lock."""
        with self._lock:
            if self._shutting_down:
                raise asyncio.CancelledError("Workschemes service is shutting down.")
            if self._loop is not None and not self._loop.is_closed():
                return self._loop
            ready = threading.Event()
            holder = {}

            def _loop_main():
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                holder["loop"] = loop
                ready.set()
                try:
                    loop.run_forever()
                finally:
                    pending = asyncio.all_tasks(loop)
                    for task in pending:
                        task.cancel()
                    if pending:
                        loop.run_until_complete(
                            asyncio.gather(*pending, return_exceptions=True),
                        )
                    loop.close()

            thread = threading.Thread(
                target=_loop_main,
                name="workschemes-loop",
                daemon=True,
            )
            thread.start()
            ready.wait()
            self._loop = holder["loop"]
            self._loop_thread = thread
            return self._loop

    def release_idle_workers(self):
        """Drop the shared RPC workers when the last in-flight request has drained."""
        with self._lock:
            if self._inflight_step_futures:
                return
            pool, self._executor = self._executor, None
        if pool is not None:
            pool.shutdown(wait=False)

    def _submit_tracked_future(self, run_id, fn):
        """Submit `fn` to the bounded executor and register its future atomically under lock."""
        with self._lock:
            if self._shutting_down:
                raise asyncio.CancelledError("Workschemes service is shutting down.")
            if self._executor is None:
                self._executor = ThreadPoolExecutor(
                    max_workers=4,
                    thread_name_prefix="workscheme-step",
                )
            cf_fut = self._executor.submit(fn)
            self._inflight_step_futures.setdefault(run_id, set()).add(cf_fut)
        return cf_fut

    async def run_tracked_sync_step(self, run_id, fn):
        """Execute synchronous `fn` on the bounded executor while tracking it for stop/shutdown."""
        cf_fut = self._submit_tracked_future(run_id, fn)

        def _cleanup(_done_fut):
            with self._lock:
                bucket = self._inflight_step_futures.get(run_id)
                if bucket is not None:
                    bucket.discard(cf_fut)
                    if not bucket:
                        self._inflight_step_futures.pop(run_id, None)
                handle = self._active_runs.get(run_id)
                # The tree stop owns settlement until it hands off unfinished cleanup.
                needs_quiesce = handle and not handle.finished and handle.pending_cleanup
            if needs_quiesce:
                self._schedule_quiescence_check(run_id)

        cf_fut.add_done_callback(_cleanup)
        return await asyncio.wrap_future(cf_fut)

    def _wait_step_futures(self, run_id, deadline):
        """Wait for any currently executing host request handlers of `run_id` to exit."""
        while True:
            with self._lock:
                futs = [
                    fut for fut in (self._inflight_step_futures.get(run_id) or ())
                ]
            if not futs:
                return True
            remaining = max(0.0, deadline - time.monotonic())
            if remaining <= 0:
                return all(f.done() for f in futs)
            _, not_done = cf_wait(futs, timeout=remaining)
            if not_done:
                return False

    def _run_row(self, sid):
        rows = self.runtime.store.query(
            "SELECT * FROM workscheme_runs WHERE session = ?", sid,
        )
        return rows[0] if rows else None

    def _run_rows_for(self, sids):
        if not sids:
            return {}
        rows = self.runtime.store.query(
            "SELECT * FROM workscheme_runs "
            "WHERE session IN (SELECT value FROM json_each(?))",
            json.dumps(list(sids)),
        )
        return {row["session"]: row for row in rows}

    def _children_of(self, sid):
        rows = self.runtime.store.query(
            "SELECT child_session FROM workscheme_children "
            "WHERE session = ? ORDER BY rowid",
            sid,
        )
        return [row["child_session"] for row in rows]

    def _children_map_for(self, sids):
        if not sids:
            return {}
        rows = self.runtime.store.query(
            "SELECT session, child_session FROM workscheme_children "
            "WHERE session IN (SELECT value FROM json_each(?)) "
            "ORDER BY rowid",
            json.dumps(list(sids)),
        )
        found = {}
        for row in rows:
            found.setdefault(row["session"], []).append(row["child_session"])
        return found

    def append_parent_entry(self, run_id, entry):
        """Durably append an Entry to `run_id`'s log and advance SQLite `log_seq`."""
        if (entry.type == WORKSCHEME_STEP_COMPLETED_TYPE
                and entry.get("kind") == "parallel" and entry.get("error")):
            # Serialize with answers. The failure receipt itself retires the
            # question so a crash cannot leave a separate cancellation unwritten.
            with self.runtime.tree_stop_gate.shared(), self._questions_lock:
                parked = timeline.parked_ask(self.runtime.read_records(run_id), current_turn=True)
                if parked and is_step_key_under_prefix(parked.entry.get("work_step"), entry.get("step_key")):
                    entry = replace(entry, links=(entries.Link(timeline.CANCELS_ASK, parked.entry.id),))
                return self._append_record(run_id, entry)
        return self._append_record(run_id, entry)

    def _append_record(self, run_id, entry):
        record = self.runtime.append_side_record(run_id, entry)
        if record is not None:
            now = self.clock()

            def persist(db):
                if cancelled := entries.linked_to(entry, timeline.CANCELS_ASK):
                    db.execute(
                        "UPDATE asks SET status='cancelled', closed_at=? "
                        "WHERE session=? AND id=? AND status='open'",
                        (datetime.fromisoformat(record.time).timestamp(), run_id, cancelled),
                    )
                    db.execute("UPDATE sessions SET state='running' WHERE id=? AND state='waiting'", (run_id,))
                db.execute(
                    "UPDATE sessions SET log_seq = MAX(log_seq, ?), updated_at = ? "
                    "WHERE id = ?",
                    (record.seq, now, run_id),
                )

            self.runtime.store.write(persist)
        return record

    def _ancestor_workscheme_run(self, sid):
        """Walk parent links to find the owning workscheme run ID for `sid`, if any."""
        seen = set()
        current = sid
        while current and current not in seen:
            seen.add(current)
            ws_parent = self.parent_session(current)
            if ws_parent is not None:
                return ws_parent
            # Also follow subagent/generic parent links upward toward an owning workscheme.
            next_parent = None
            for svc in self.runtime.services.values():
                if svc is self:
                    continue
                found = svc.parent_session(current)
                if found is not None:
                    next_parent = found
                    break
            if next_parent is None:
                info = self.runtime.store.session(current)
                if info is not None and isinstance(info.get("parent"), str):
                    next_parent = info["parent"]
            current = next_parent
        return None

    def _schedule_quiescence_check(self, run_id):
        """Completion-driven finalization: finalize a `stopping` run once all children go quiescent."""
        def _check():
            with self._lock:
                handle = self._active_runs.get(run_id)
                shutting_down = self._shutting_down
            if shutting_down:
                return
            row = self._run_row(run_id)
            if row is None or row["status"] in _TERMINAL_STATUSES:
                return
            if handle is None:
                if row["status"] != "stopping":
                    return
                handle = _RunHandle(run_id=run_id, started_at=float(row["started_at"]))
                handle.cancel_reason = "stopped"
                handle.closing = True
                handle.task_done_event.set()
                with self._lock:
                    self._active_runs.setdefault(run_id, handle)
                    handle = self._active_runs[run_id]
            with self._lock:
                if handle.finished or handle.settling:
                    return
                if not (
                    handle.pending_cleanup
                    or handle.cancel_reason == "stopped"
                    or row["status"] == "stopping"
                ):
                    return
                outcome = handle.pending_outcome or "stopped"
                error = handle.pending_error
            if not handle.task_done_event.is_set():
                return
            with self._lock:
                has_inflight_steps = any(
                    not fut.done()
                    for fut in (self._inflight_step_futures.get(run_id) or ())
                )
            if has_inflight_steps:
                return
            for child_sid in self._children_of(run_id):
                if self.runtime.store.session(child_sid) is None:
                    continue
                if not self._child_subtree_is_quiescent(child_sid):
                    return
            elapsed = max(0.0, self.clock() - handle.started_at)
            try:
                self.finish_run(
                    handle,
                    outcome=outcome,
                    result=None,
                    error=error,
                    elapsed_seconds=elapsed,
                )
            except Exception:
                traceback.print_exc(file=sys.stderr)

        threading.Thread(
            target=_check,
            name=f"ws-quiesce-{run_id}",
            daemon=True,
        ).start()

    def _maybe_finalize_stopping_ancestor(self, sid):
        with self._lock:
            if not self._stopping_runs:
                return
        run_id = self._ancestor_workscheme_run(sid)
        if run_id is None:
            return
        with self._lock:
            if run_id not in self._stopping_runs:
                return
            handle = self._active_runs.get(run_id)
            needs_check = handle and not handle.finished and handle.pending_cleanup
        if needs_check:
            self._schedule_quiescence_check(run_id)

    def turn_ended(self, sid, outcome, *, records=None, receipt=None, info=None, prepared=...):
        self._maybe_finalize_stopping_ancestor(sid)

    def messages_withdrawn(self, sid, withdrawn_ids):
        self._maybe_finalize_stopping_ancestor(sid)

    def session_released(self, sid):
        self._maybe_finalize_stopping_ancestor(sid)

    def cancel_reason_of(self, run_handle):
        with self._lock:
            return run_handle.cancel_reason

    def is_run_pending_cleanup(self, run_handle):
        with self._lock:
            return bool(run_handle.pending_cleanup)

    def schedule_quiescence_check(self, run_id):
        """Schedule a completion-driven quiescence check for a stopping run."""
        self._schedule_quiescence_check(run_id)

    def begin_run_closing(self, run_id):
        """Close child admission for `run_id` before snapshotting children for cleanup."""
        with self._lock:
            handle = self._active_runs.get(run_id)
            if handle is not None:
                handle.closing = True

    def mark_run_pending_cleanup(self, run_id, *, outcome, error):
        """Keep `run_id` nonterminal (`stopping`) until active children reach quiescence."""
        with self._lock:
            self._stopping_runs.add(run_id)
            self._known_runs.add(run_id)
            handle = self._active_runs.get(run_id)
            if handle is not None and not handle.finished:
                handle.closing = True
                handle.pending_cleanup = True
                if handle.pending_outcome is None:
                    handle.pending_outcome = outcome
                    handle.pending_error = error
        self.runtime.store.write(
            lambda db, _sid=run_id: db.execute(
                "UPDATE workscheme_runs SET status = 'stopping' "
                "WHERE session = ? AND status = 'running'",
                (_sid,),
            )
        )

    def require_active_unclosing(self, run_id):
        """Fail closed unless `run_id` has an active, non-closing, non-cancelling run handle."""
        with self._lock:
            handle = self._active_runs.get(run_id)
            if (
                handle is None
                or handle.closing
                or handle.pending_cleanup
                or handle.cancel_reason is not None
                or handle.finished
            ):
                raise asyncio.CancelledError("Workscheme run is stopping or closing.")

    def _find_ended_record(self, run_id):
        """Return existing `workschemes/ended` Record from `run_id`'s log if already appended."""
        try:
            records = self.runtime.read_records(run_id)
        except Exception:
            return None
        for rec in reversed(records):
            if rec.entry.type == WORKSCHEME_ENDED_TYPE:
                return rec
        return None

    def finish_run(self, run_handle, *, outcome, result, error, elapsed_seconds):
        """Strictly durable-first, retryable, single-owner terminal settlement."""
        run_id = run_handle.run_id
        with self._lock:
            if run_handle.finished:
                return True
            if run_handle.settling:
                return False
            # Arbitrate outcome ownership: never publish completed once stop/cleanup/closing claimed it.
            if outcome == "completed" and (
                run_handle.cancel_reason is not None
                or run_handle.closing
                or run_handle.pending_cleanup
            ):
                return False
            run_handle.settling = True

        try:
            gate_ctx = (
                self.runtime.tree_stop_gate.shared()
                if outcome == "completed"
                else nullcontext()
            )
            with gate_ctx:
                existing_end = self._find_ended_record(run_id)
                if existing_end is not None:
                    ee = existing_end.entry
                    outcome = ee.get("outcome") or outcome
                    result = entries.thaw(ee.get("result"))
                    error = ee.get("error")
                    elapsed_seconds = float(ee.get("elapsed_seconds") or elapsed_seconds or 0.0)
                    end_record = existing_end
                else:
                    # Under tree_stop_gate.shared(), serialize completion against concurrent
                    # root stops so log append and SQLite status commit atomically.
                    if outcome == "completed":
                        with self._lock:
                            stop_claimed = (
                                run_handle.cancel_reason is not None
                                or run_handle.closing
                                or run_handle.pending_cleanup
                                or run_id in self._stopping_runs
                            )
                        cur_row = self._run_row(run_id)
                        if stop_claimed or (cur_row is not None and cur_row["status"] != "running"):
                            with self._lock:
                                run_handle.settling = False
                            self._schedule_quiescence_check(run_id)
                            return False
                    end_entry = make_workscheme_ended_entry(
                        recorded_at=datetime.fromtimestamp(self.clock()).astimezone().isoformat(),
                        outcome=outcome,
                        result=result,
                        error=error,
                        elapsed_seconds=elapsed_seconds,
                    )
                    # Step 1: Durably append `workschemes/ended` BEFORE updating SQLite or releasing handle.
                    end_record = self.runtime.append_side_record(run_id, end_entry)
                    if end_record is None or not hasattr(end_record, "seq"):
                        raise RuntimeError(
                            f"Failed to durably append workschemes/ended for {run_id}."
                        )

                end_seq = end_record.seq
                ended_at = datetime.fromisoformat(end_record.time).timestamp()
                target_state = "failed" if outcome == "failed" else "idle"
                result_json = (
                    json.dumps(result, ensure_ascii=False) if result is not None else None
                )

                # Step 2: Commit terminal SQLite state with conditional update for new `completed`.
                def persist(db):
                    db.execute(
                        "UPDATE asks SET status='cancelled', closed_at=? WHERE session=? AND status='open'",
                        (ended_at, run_id),
                    )
                    if outcome == "completed" and existing_end is None:
                        cur = db.execute(
                            "UPDATE workscheme_runs "
                            "SET status = ?, outcome = ?, result_json = ?, error = ?, "
                            "elapsed_seconds = ?, ended_at = ? "
                            "WHERE session = ? AND status = 'running'",
                            (
                                outcome,
                                outcome,
                                result_json,
                                error,
                                round(float(elapsed_seconds), 4),
                                ended_at,
                                run_id,
                            ),
                        )
                        if cur.rowcount == 0:
                            return False
                    else:
                        db.execute(
                            "UPDATE workscheme_runs "
                            "SET status = ?, outcome = ?, result_json = ?, error = ?, "
                            "elapsed_seconds = ?, ended_at = ? "
                            "WHERE session = ?",
                            (
                                outcome,
                                outcome,
                                result_json,
                                error,
                                round(float(elapsed_seconds), 4),
                                ended_at,
                                run_id,
                            ),
                        )
                    db.execute(
                        "UPDATE sessions "
                        "SET state = ?, updated_at = ?, "
                        "log_seq = MAX(log_seq, ?), end_seq = MAX(end_seq, ?) "
                        "WHERE id = ?",
                        (target_state, ended_at, end_seq, end_seq, run_id),
                    )
                    db.execute(
                        "INSERT OR IGNORE INTO _touched_sessions (id) VALUES (?)",
                        (run_id,),
                    )
                    return True

                committed = self.runtime.store.write(persist)
                if not committed:
                    with self._lock:
                        run_handle.settling = False
                    self._schedule_quiescence_check(run_id)
                    return False
        except BaseException:
            # Leave handle retryable for recovery or retry stop if either durable write failed,
            # capping automatic quiescence retries so an unwritable log never loops forever.
            with self._lock:
                run_handle.settling = False
                should_recheck = (
                    run_id in self._stopping_runs and run_handle.quiesce_failures < 3
                )
                if should_recheck:
                    run_handle.quiesce_failures += 1
            if should_recheck:
                self._schedule_quiescence_check(run_id)
            raise

        # Step 3: ONLY after BOTH log + SQLite succeeded, mark finished, release handle & wake.
        with self._lock:
            run_handle.finished = True
            run_handle.settling = False
            self._stopping_runs.discard(run_id)
            if self._active_runs.get(run_id) is run_handle:
                self._active_runs.pop(run_id, None)
        run_handle.done_event.set()
        self.runtime.watcher_hub._notify_waiters((run_id,))
        settled = self.runtime.settled(run_id)
        if settled is not None:
            self.runtime.publish(run_id, {"settled": settled})
        return True

    def detach_run_on_shutdown(self, run_handle):
        """Detach an in-memory run handle during server shutdown without ending the run."""
        with self._lock:
            if self._active_runs.get(run_handle.run_id) is run_handle:
                self._active_runs.pop(run_handle.run_id, None)
        run_handle.task_done_event.set()
        run_handle.done_event.set()

    def _child_subtree_is_quiescent(self, child_sid):
        """Verify `child_sid` and all its descendants have 0 active runners, asks, or jobs."""
        runtime = self.runtime
        targets = [child_sid, *runtime.descendant_sessions(child_sid)]
        jobs_svc = runtime.services.get("jobs")
        for target_sid in targets:
            state = runtime.states.get(target_sid)
            if state is not None:
                with state.lock:
                    if state.runner is not None or state.running is not None or state.leaving:
                        return False
            if runtime.store.open_ask(target_sid) is not None:
                return False
            if runtime.store.has_queued(target_sid):
                return False
            if jobs_svc is not None and jobs_svc.store.jobs(target_sid, running=True):
                return False
        return True

    def stop_specific_children(self, child_sids, run_id, principal, source, *, deadline=None):
        """Stop and reap a specific set of child session trees cleanly via `stop_turn`."""
        all_settled = True
        for idx, child_sid in enumerate(child_sids):
            if self.runtime.store.session(child_sid) is None:
                continue
            stop_id = f"ws-clean-stop:{run_id}:{idx}:{child_sid}:{int(time.monotonic() * 1000)}"
            kwargs = {"principal": principal, "stop_root_ask": True}
            if deadline is not None:
                kwargs["settle_timeout_seconds"] = max(0.5, deadline - time.monotonic())
            try:
                res = self.runtime.stop_turn(child_sid, stop_id, source, **kwargs)
                if isinstance(res, dict) and res.get("settled") is False:
                    all_settled = False
                elif not self._child_subtree_is_quiescent(child_sid):
                    all_settled = False
            except Exception:
                all_settled = False
                traceback.print_exc(file=sys.stderr)
        return all_settled

    def stop_all_children_for_failure(self, run_id, principal, source, *, deadline=None):
        """Stop and reap all child sessions of `run_id` after an exception, hash mismatch, or boot stop."""
        children = self._children_of(run_id)
        return self.stop_specific_children(
            children, run_id, principal, source, deadline=deadline,
        )

    # ---- Service lifecycle & tree integration hooks ----

    def begin(self):
        """Pre-register any unended workscheme runs before boot repair completes."""
        all_rows = self.runtime.store.query(
            "SELECT session, started_at, status FROM workscheme_runs",
        )
        with self._lock:
            self._shutting_down = False
            self._stopping_runs.clear()
            self._known_runs = {row["session"] for row in all_rows}
            for row in all_rows:
                sid = row["session"]
                status = row["status"]
                if status == "stopping":
                    self._stopping_runs.add(sid)
                if status in ("running", "stopping") and sid not in self._active_runs:
                    handle = _RunHandle(run_id=sid, started_at=float(row["started_at"]))
                    if status == "stopping":
                        handle.cancel_reason = "stopped"
                    self._active_runs[sid] = handle

    def before_dispatch(self):
        """Reap interrupted `stopping` and unreplayable runs BEFORE boot dispatches queued children."""
        rows = self.runtime.store.query(
            "SELECT * FROM workscheme_runs "
            "WHERE status IN ('running', 'stopping') ORDER BY started_at",
        )
        for row in rows:
            self._prepare_boot_run_before_dispatch(row)

    def _prepare_boot_run_before_dispatch(self, row):
        run_id = row["session"]
        started_at = float(row["started_at"])
        with self._lock:
            if self._shutting_down:
                return
            handle = self._active_runs.get(run_id)
            if handle is None:
                handle = _RunHandle(run_id=run_id, started_at=started_at)
                if row["status"] == "stopping":
                    handle.cancel_reason = "stopped"
                self._active_runs[run_id] = handle

        try:
            records = self.runtime.read_records(run_id)
        except Exception as exc:
            self._fail_unreplayable_run(
                handle,
                row,
                f"Could not read workscheme log for replay: {exc}",
            )
            return

        replay = ReplayLog(records)
        if replay.ended_entry is not None:
            end = replay.ended_entry
            self.finish_run(
                handle,
                outcome=end.get("outcome") or "failed",
                result=entries.thaw(end.get("result")),
                error=end.get("error"),
                elapsed_seconds=float(end.get("elapsed_seconds") or 0.0),
            )
            return

        has_stop_inbox = bool(
            self.runtime.store.query(
                "SELECT 1 FROM inbox WHERE session = ? AND kind = 'stop' LIMIT 1",
                run_id,
            )
        )
        if row["status"] == "stopping" or replay.stopping_entry is not None or has_stop_inbox:
            with self._lock:
                handle.cancel_reason = "stopped"
            if replay.stopping_entry is None:
                self._record_durable_stopping(run_id, "boot_recovery")
            self._finish_interrupted_stop_on_boot(handle, row)
            return

        if not replay.source(row["sha256"]):
            self._fail_unreplayable_run(handle, row, "Invalid workscheme launch snapshot.")

    def after_start(self):
        """Replay valid unended `running` runs and retry any still-unsettled `stopping` runs."""
        rows = self.runtime.store.query(
            "SELECT * FROM workscheme_runs "
            "WHERE status IN ('running', 'stopping') ORDER BY started_at",
        )
        for row in rows:
            self._resume_unended_run(row)

    def _resume_unended_run(self, row):
        run_id = row["session"]
        started_at = float(row["started_at"])
        with self._lock:
            if self._shutting_down:
                return
            handle = self._active_runs.get(run_id)
            if handle is not None and handle.task is not None and not handle.task.done():
                return
            handle = _RunHandle(run_id=run_id, started_at=started_at)
            if row["status"] == "stopping":
                handle.cancel_reason = "stopped"
            self._active_runs[run_id] = handle

        try:
            records = self.runtime.read_records(run_id)
        except Exception as exc:
            self.finish_run(
                handle,
                outcome="failed",
                result=None,
                error=f"Could not read workscheme log for replay: {exc}",
                elapsed_seconds=max(0.0, self.clock() - started_at),
            )
            return

        replay = ReplayLog(records)
        if replay.ended_entry is not None:
            end = replay.ended_entry
            self.finish_run(
                handle,
                outcome=end.get("outcome") or "failed",
                result=entries.thaw(end.get("result")),
                error=end.get("error"),
                elapsed_seconds=float(end.get("elapsed_seconds") or 0.0),
            )
            return

        # Interrupted user stop: finish reaping any surviving children and write durable ended.
        if row["status"] == "stopping" or replay.stopping_entry is not None:
            handle.cancel_reason = "stopped"
            self._finish_interrupted_stop_on_boot(handle, row)
            return

        source_bytes = replay.source(row["sha256"])
        if not source_bytes:
            self._fail_unreplayable_run(handle, row, "Invalid workscheme launch snapshot.")
            return

        args = _parse_json(row["args_json"], {})
        ceiling = _parse_json(row["ceiling_json"], {}) or {}
        relayed = bool(ceiling.get("relayed")) if isinstance(ceiling, dict) else False
        self._schedule_run_task(
            handle,
            name=row["name"],
            scope=row["scope"],
            path=row["path"],
            sha256=row["sha256"],
            workspace=row["workspace"],
            args=args if isinstance(args, dict) else {},
            ceiling=ceiling,
            relayed=relayed,
            source_bytes=source_bytes,
            replay=replay,
            started_at=started_at,
        )

    def _principal_for_row(self, run_id, row):
        actor = attribution.Actor("workscheme", run_id, row["name"])
        ceiling = _parse_json(row["ceiling_json"], {}) or {}
        return Principal(
            relayed=bool(ceiling.get("relayed")) if isinstance(ceiling, dict) else False,
            actor=actor,
            max_mode=ceiling.get("max_mode") if isinstance(ceiling, dict) else None,
            max_network=ceiling.get("max_network") if isinstance(ceiling, dict) else None,
        )

    def _finish_interrupted_stop_on_boot(self, handle, row):
        run_id = handle.run_id
        self.begin_run_closing(run_id)
        principal = self._principal_for_row(run_id, row)
        reaped = self.stop_all_children_for_failure(
            run_id, principal, f"workscheme:{row['name']}",
        )
        handle.task_done_event.set()
        if not reaped:
            self.mark_run_pending_cleanup(run_id, outcome="stopped", error=None)
            return
        self.finish_run(
            handle,
            outcome="stopped",
            result=None,
            error=None,
            elapsed_seconds=max(0.0, self.clock() - handle.started_at),
        )

    def _fail_unreplayable_run(self, handle, row, error_text):
        run_id = handle.run_id
        self.begin_run_closing(run_id)
        principal = self._principal_for_row(run_id, row)
        reaped = self.stop_all_children_for_failure(
            run_id, principal, f"workscheme:{row['name']}",
        )
        handle.task_done_event.set()
        if not reaped:
            self.mark_run_pending_cleanup(run_id, outcome="failed", error=error_text)
            return
        self.finish_run(
            handle,
            outcome="failed",
            result=None,
            error=error_text,
            elapsed_seconds=max(0.0, self.clock() - handle.started_at),
        )

    def _schedule_run_task(
        self,
        handle,
        *,
        name,
        scope,
        path,
        sha256,
        workspace,
        args,
        ceiling,
        relayed,
        source_bytes,
        replay,
        started_at,
    ):
        loop = self._ensure_loop()

        def _spawn():
            with self._lock:
                cancel_reason = handle.cancel_reason
                shutting_down = self._shutting_down
            if shutting_down or cancel_reason == "shutdown":
                self.detach_run_on_shutdown(handle)
                return
            if cancel_reason == "stopped":
                handle.task_done_event.set()
                return

            coro = execute_workscheme_run(
                self,
                handle,
                name=name,
                scope=scope,
                path=path,
                sha256=sha256,
                workspace=workspace,
                args=args,
                ceiling=ceiling,
                relayed=relayed,
                source_bytes=source_bytes,
                replay=replay,
                started_at=started_at,
            )
            task = loop.create_task(coro)

            def _on_task_done(done_task):
                handle.task_done_event.set()
                if done_task.cancelled():
                    if handle.cancel_reason == "shutdown":
                        self.detach_run_on_shutdown(handle)
                    return
                exc = done_task.exception()
                if exc is not None:
                    traceback.print_exception(
                        type(exc), exc, exc.__traceback__, file=sys.stderr,
                    )
                    with self._lock:
                        can_finalize = (
                            not handle.finished
                            and not handle.pending_cleanup
                            and not handle.closing
                            and handle.cancel_reason is None
                        )
                    if can_finalize:
                        try:
                            self.finish_run(
                                handle,
                                outcome="failed",
                                result=None,
                                error=f"{type(exc).__name__}: {exc}",
                                elapsed_seconds=max(0.0, self.clock() - handle.started_at),
                            )
                        except Exception:
                            traceback.print_exc(file=sys.stderr)

            task.add_done_callback(_on_task_done)
            with self._lock:
                handle.task = task
                if handle.cancel_reason is not None and not task.done():
                    task.cancel()

        loop.call_soon_threadsafe(_spawn)

    def shutdown(self):
        """Stop the shared event loop and wait for in-flight sync steps before returning."""
        with self._lock:
            self._shutting_down = True
            handles = list(self._active_runs.values())
            loop = self._loop
            thread = self._loop_thread
            executor = self._executor
            step_futs = [
                fut
                for bucket in self._inflight_step_futures.values()
                for fut in bucket
            ]
            self._loop = None
            self._loop_thread = None
            self._executor = None

        for handle in handles:
            if handle.cancel_reason is None:
                handle.cancel_reason = "shutdown"

        if loop is not None and not loop.is_closed():
            def _cancel_all():
                for handle in handles:
                    if handle.task is not None and not handle.task.done():
                        handle.task.cancel()
                    elif handle.task is None:
                        handle.task_done_event.set()
                        handle.done_event.set()

            try:
                loop.call_soon_threadsafe(_cancel_all)
            except RuntimeError:
                pass
            deadline = time.monotonic() + 5.0
            for handle in handles:
                remaining = max(0.0, deadline - time.monotonic())
                handle.task_done_event.wait(timeout=remaining)
            try:
                loop.call_soon_threadsafe(loop.stop)
            except RuntimeError:
                pass
            if thread is not None and thread.is_alive():
                thread.join(timeout=5.0)

        # Wait for all executing host request handlers so none outlive shutdown.
        if step_futs:
            cf_wait(step_futs, timeout=5.0)
        if executor is not None:
            executor.shutdown(wait=True, cancel_futures=True)

        with self._lock:
            self._inflight_step_futures.clear()

    @contextmanager
    def parked_question(self, sid, ask_id):
        """Only the bridge can confirm the host and all parallel branches exited."""
        ask = self.runtime.store.open_ask(sid)
        if not ask or ask["id"] != ask_id:
            yield False
            return
        with self._lock:
            handle = self._active_runs[sid]
            handle.parked_ask_id = ask_id
        try:
            yield True
        finally:
            # Count resumption before any more work, including question polling.
            with self.runtime.door:
                with self._lock:
                    handle.parked_ask_id = None
                    if not self.runtime.accepting:
                        handle.cancel_reason = handle.cancel_reason or "shutdown"
                        raise asyncio.CancelledError
                    self.runtime.admissions += 1

    def check_update(self, database, records):
        for row in database.query("SELECT * FROM workscheme_runs WHERE status IN ('running','stopping')"):
            sid = row["session"]
            history = records(sid)
            replay = ReplayLog(history)
            ask = database.open_ask(sid)
            parked = timeline.parked_ask(history, current_turn=True) if history else None
            if not (row["status"] == "running" and parked and ask and parked.entry.id == ask["id"]
                    and replay.can_resume(row, parked.entry.get("work_step"))):
                raise ValueError(f"Finish or stop workscheme {sid} with the previous version before updating.")

    def busy_with(self):
        with self._lock:
            runs = [(sid, h.parked_ask_id if not (h.closing or h.cancel_reason or h.pending_cleanup
                                                  or self._inflight_step_futures.get(sid)) else None)
                    for sid, h in self._active_runs.items()]
        active = sorted(sid for sid, parked in runs
                        if not parked or (self.runtime.store.open_ask(sid) or {}).get("id") != parked)
        return {"workschemes": active} if active else {}

    def session_busy(self, sid):
        with self._lock:
            handle = self._active_runs.get(sid)
            if handle is not None and not handle.finished and not handle.settling:
                return True
        row = self._run_row(sid)
        return row is not None and row["status"] in ("running", "stopping")

    def descendants(self, sid):
        """Return direct live child sessions of workscheme run `sid`."""
        children = self._children_of(sid)
        children.extend(row["session"] for row in self.runtime.store.query(
            "SELECT session FROM workscheme_runs JOIN sessions ON session=id WHERE parent=?", sid,
        ))
        return [
            child for child in children
            if self.runtime.store.session(child) is not None
        ]

    def parent_session(self, sid):
        rows = self.runtime.store.query(
            "SELECT session FROM workscheme_children WHERE child_session = ? LIMIT 1",
            sid,
        )
        if not rows:
            return None
        parent = rows[0]["session"]
        return parent if self.runtime.store.session(parent) is not None else None

    def parent_session_in_db(self, db, sid):
        try:
            row = db.execute(
                "SELECT session FROM workscheme_children WHERE child_session = ? LIMIT 1",
                (sid,),
            ).fetchone()
        except Exception:
            return None
        return row["session"] if row is not None else None

    def on_stop_commit(self, db, sid):
        """Atomically persist `stopping` status in SQLite (zero in-memory mutation before commit)."""
        db.execute(
            "UPDATE workscheme_runs SET status = 'stopping' "
            "WHERE session = ? AND status = 'running'",
            (sid,),
        )

    def on_stop_committed(self, sid):
        """Set in-memory `cancel_reason` ONLY after the SQLite root-stop transaction committed."""
        with self._lock:
            if sid not in self._known_runs and sid not in self._active_runs:
                return
        row = self._run_row(sid)
        if row is None or row["status"] != "stopping":
            return
        with self._lock:
            self._stopping_runs.add(sid)
            handle = self._active_runs.get(sid)
            if handle is not None and not handle.finished and handle.cancel_reason is None:
                handle.cancel_reason = "stopped"
                handle.closing = True

    def _record_durable_stopping(self, sid, by):
        """Persist `workschemes/stopping` to log + SQLite before cancelling coroutine."""
        stop_entry = make_workscheme_stopping_entry(reason="stopped", by=by)
        rec = self.runtime.append_side_record(sid, stop_entry)
        if rec is None or not hasattr(rec, "seq"):
            raise RuntimeError(f"Failed to durably append workschemes/stopping for {sid}.")
        seq = rec.seq
        now = self.clock()
        self.runtime.store.write(
            lambda db, _sid=sid, _seq=seq, _now=now: (
                db.execute(
                    "UPDATE workscheme_runs SET status = 'stopping' "
                    "WHERE session = ? AND status = 'running'",
                    (_sid,),
                ),
                db.execute(
                    "UPDATE sessions SET log_seq = MAX(log_seq, ?), updated_at = ? "
                    "WHERE id = ?",
                    (_seq, _now, _sid),
                ),
            )
        )

    def stop_session_work(self, sid, *, by="ancestor_stop"):
        """Durably mark `sid` stopping and cancel its active workscheme task."""
        with self._lock:
            handle = self._active_runs.get(sid)
            loop = self._loop
        if handle is None:
            row = self._run_row(sid)
            if row is not None and row["status"] in ("running", "stopping"):
                handle = _RunHandle(run_id=sid, started_at=float(row["started_at"]))
                handle.task_done_event.set()
                with self._lock:
                    self._active_runs[sid] = handle
            else:
                return ()
        with self._lock:
            if handle.finished:
                return ()
            self._stopping_runs.add(sid)
            handle.cancel_reason = "stopped"
            task = handle.task
        # Persist durable stop intent before signalling cancellation; propagate errors loudly.
        self._record_durable_stopping(sid, by)
        if loop is not None and not loop.is_closed():
            def _cancel():
                with self._lock:
                    current_task = handle.task
                if current_task is not None and not current_task.done():
                    current_task.cancel()
                else:
                    handle.task_done_event.set()

            try:
                loop.call_soon_threadsafe(_cancel)
            except RuntimeError:
                handle.task_done_event.set()
        elif task is None:
            handle.task_done_event.set()
        return (handle,)

    def wait_stopped_work(self, handles, deadline):
        """Wait for cancelled workscheme coroutine(s) AND in-flight host request handlers."""
        settled = True
        for handle in handles:
            remaining = max(0.0, deadline - time.monotonic())
            if not handle.task_done_event.wait(timeout=remaining):
                settled = False
            if not self._wait_step_futures(handle.run_id, deadline):
                settled = False
        return settled

    def after_tree_stop(self, sid, *, settled=True):
        """Write durable `workschemes/ended(outcome="stopped")` strictly after descendants reap."""
        with self._lock:
            handle = self._active_runs.get(sid)
        if handle is None:
            row = self._run_row(sid)
            if row is None or row["status"] != "stopping":
                return
            handle = _RunHandle(run_id=sid, started_at=float(row["started_at"]))
            handle.cancel_reason = "stopped"
            handle.task_done_event.set()
        if handle.cancel_reason != "stopped" or handle.finished:
            return
        with self._lock:
            has_inflight_steps = any(
                not fut.done()
                for fut in (self._inflight_step_futures.get(sid) or ())
            )
        if not settled or has_inflight_steps:
            # Keep status='stopping' and arm completion-driven finalization once children/steps exit.
            self.mark_run_pending_cleanup(sid, outcome="stopped", error=None)
            self._schedule_quiescence_check(sid)
            return
        elapsed = max(0.0, self.clock() - handle.started_at)
        self.finish_run(
            handle,
            outcome="stopped",
            result=None,
            error=None,
            elapsed_seconds=elapsed,
        )

    def refuse_delete(self, sid):
        with self._lock:
            if sid in self._active_runs:
                return "a workscheme run is active in this session; stop it first"
        row = self._run_row(sid)
        if row is not None and row["status"] in ("running", "stopping"):
            return "a workscheme run is active in this session; stop it first"
        parent = self.parent_session(sid)
        if parent is not None and self.session_busy(parent):
            return "this session belongs to a running workscheme; stop it first"
        return None

    def refuse_worktree_cleanup(self, sid, *, principal=None):
        with self._lock:
            if sid in self._active_runs:
                return "a workscheme run is active in this session; stop it first"
        row = self._run_row(sid)
        if row is not None and row["status"] in ("running", "stopping"):
            return "a workscheme run is active in this session; stop it first"
        parent = self.parent_session(sid)
        if parent is not None and self.session_busy(parent):
            if (
                principal is not None
                and principal.actor.kind == "workscheme"
                and principal.actor.id == parent
            ):
                with self._lock:
                    handle = self._active_runs.get(parent)
                    allowed_live = (
                        not self._shutting_down
                        and parent not in self._stopping_runs
                        and handle is not None
                        and not handle.finished
                        and not handle.closing
                        and not handle.pending_cleanup
                        and handle.cancel_reason is None
                    )
                if allowed_live:
                    parent_row = self._run_row(parent)
                    if parent_row is not None and parent_row["status"] == "running":
                        return None
            return "this session belongs to a running workscheme; stop it first"
        return None

    def question(self, sid, key, fields):
        """Return the step's answer or the single question visible to the user."""
        runtime = self.runtime
        with runtime.tree_stop_gate.shared(), self._questions_lock:
            self.require_active_unclosing(sid)
            records = runtime.read_records(sid)
            if (reply := questions.response(records, key)) is not None:
                return reply, None
            # Simultaneous questions queue at this one conversation boundary.
            parked = timeline.parked_ask(records, current_turn=True)
            if parked is None:
                parked = self.append_parent_entry(sid, questions.prompt(key, fields))
            existing = runtime.store.open_ask(sid)
            if existing is None:
                runtime.store.park(sid, parked, sid)
            return None, parked.entry

    def answer_message(self, message, extra, principal, digest):
        sid = message.session
        with self._lock:
            if sid not in self._known_runs:
                return None
        runtime = self.runtime
        actor = principal.actor if principal else (
            attribution.validate_actor(message.actor) if message.actor
            else attribution.actor_from_source(message.source)
        )
        if set(extra or ()) - {"reply_kind", "sender_session"} or any(value is not None for value in (
            message.mode, message.network, message.model, message.thinking_effort,
            message.worktree, message.fork_session_id, message.fork_seq, message.workspace,
        )):
            raise Refused("A workscheme question takes a text answer or a choice.")
        if not message.text.strip():
            raise Refused("An answer needs text.")
        ack = {"session": sid, "handled_as": "reply"}
        with runtime.tree_stop_gate.shared(), self._questions_lock:
            records = runtime.read_records(sid)
            for record in reversed(records):
                entry = record.entry
                if (
                    entries.has(entry, "answer") and entry.get("inbox") == message.id
                    and attribution.entry_owner_key(entry) == caller_scope(Principal(actor=actor))
                ):
                    if entry.get("request_digest") != digest:
                        raise Refused("This message id was used with different content.")
                    return {**ack, "admitted": False}
            if message.expected_seq is not None:
                if type(message.expected_seq) is not int or message.expected_seq < 0:
                    raise Refused("expected_seq must be a nonnegative integer.")
                if mismatch := runtime.check_expected_seq(sid, message.expected_seq):
                    return mismatch
            parked = timeline.parked_ask(records, current_turn=True)
            current = runtime.store.open_ask(sid)
            if not parked or not current or parked.entry.id != current["id"]:
                raise Refused("This workscheme has no open question.")
            self.require_active_unclosing(sid)
            ask = parked.entry
            reply = message if message.reply_to else replace(message, reply_to=ask.id)
            runtime.check_reply(sid, reply, None, principal=principal)
            if attribution.requires_user(ask):
                if not message.reply_to or message.choice not in ask.get("choices"):
                    raise Refused("Answer the project's trust card with an explicit choice.")
                if message.choice == "trust":
                    self._trust_snapshot(ReplayLog(records).started_entry, actor)
            self.append_parent_entry(sid, questions.answer(ask, reply, actor, digest))
            runtime.store.close_ask(ask.id, message.id, True, message.source)
            return {**ack, "admitted": True}

    def _trust_snapshot(self, start, actor):
        item = discovery.DiscoveredWorkscheme.read(
            start.get("name"), start.get("scope"), start.get("path"), start.get("source").encode(),
        )
        projects = self._projects_service()
        workspace = start.get("workspace")
        if item.sha256 != start.get("sha256") or (
            projects.project_id_for("", workspace=workspace) != start.get("project_id")
        ):
            raise Refused("This workscheme's launch identity changed.")
        try:
            trust.trust_project_workscheme(
                item, projects_service=projects, workspace=workspace, principal=Principal(actor=actor),
                requires_user_code=messages.REQUIRES_USER,
            )
        except trust.WorkschemeTrustError as exc:
            raise Refused(str(exc), code=exc.code) from None

    def refuse_admit(self, sid=None, *, info=None, workspace=None):
        if sid is None:
            return None
        with self._lock:
            if not self._stopping_runs and not self._active_runs and sid not in self._known_runs:
                return None
            is_known_run = sid in self._known_runs or sid in self._active_runs
            has_stopping = bool(self._stopping_runs)
        if is_known_run and self._run_row(sid) is not None:
            return (
                "Workscheme messages answer the current question on the run timeline."
            )
        if not has_stopping:
            return None
        ancestor = self._ancestor_workscheme_run(sid)
        if ancestor is not None:
            with self._lock:
                handle = self._active_runs.get(ancestor)
                ancestor_closing = (
                    ancestor in self._stopping_runs
                    or (
                        handle is not None
                        and (
                            handle.closing
                            or handle.pending_cleanup
                            or handle.cancel_reason == "stopped"
                        )
                    )
                )
            if ancestor_closing:
                return "An ancestor workscheme run is stopping; child turns cannot start."
            anc_row = self._run_row(ancestor)
            if anc_row is not None and anc_row["status"] == "stopping":
                return "An ancestor workscheme run is stopping; child turns cannot start."
        return None

    def refuse_fork(self, sid, *, info=None):
        if self._run_row(sid) is not None or self.session_busy(sid):
            return "Cannot fork a workscheme run session."
        return None

    def session_deleted(self, sid):
        self.runtime.store.write(
            lambda db: db.execute(
                "DELETE FROM workscheme_children WHERE child_session = ?", (sid,),
            )
        )

    def annotate(self, rows):
        if not rows:
            return
        sids = [row["id"] for row in rows]
        by_sid = self._run_rows_for(sids)
        children_map = self._children_map_for(list(by_sid)) if by_sid else {}
        for row in rows:
            run_row = by_sid.get(row["id"])
            row["workscheme"] = _format_run_summary(
                run_row, children_map.get(row["id"], ()),
            )

    def session_read_fields(self, sid):
        run_row = self._run_row(sid)
        if run_row is None:
            return {"workscheme": None}
        return {"workscheme": _format_run_summary(run_row, self._children_of(sid))}

    def stale_sessions(self):
        """Check run ownership, log clock precision and launch order.

        Only reopen inconsistent projections. Rebuild takes the actual times
        from the journal under the session lock, including for completed runs.
        """
        rows = self.runtime.store.query(
            "WITH clocks(session, instant) AS ("
            "SELECT session, started_at FROM workscheme_runs "
            "UNION ALL SELECT session, ended_at FROM workscheme_runs "
            "UNION ALL SELECT session, created_at FROM workscheme_children) "
            "SELECT session FROM clocks WHERE instant != round(instant * 1000000) / 1000000.0 "
            "UNION ALL SELECT c.session FROM workscheme_children c "
            "JOIN sessions s ON s.id = c.child_session WHERE c.created_at > s.created_at "
            "UNION ALL SELECT a.session FROM asks a "
            "JOIN workscheme_runs r ON r.session = a.session WHERE a.turn != r.session"
        )
        return (row["session"] for row in rows)

    def rebuild(self, db, sid, records):
        """Reconstruct `workscheme_runs` and `workscheme_children` rows from `sid`'s own log."""
        inherited = 0
        if records and entries.has(records[0].entry, "header"):
            inherited = attribution.copied_through(records[0])
            forked_from = records[0].entry.get("forked_from")
            if isinstance(forked_from, Mapping) and forked_from:
                # Defense in depth: a forked session never owns a workscheme run.
                db.execute("DELETE FROM workscheme_runs WHERE session = ?", (sid,))
                db.execute("DELETE FROM workscheme_children WHERE session = ?", (sid,))
                return

        started_rec = None
        stopping_rec = None
        ended_rec = None
        children = {}
        for rec in records:
            if rec.seq <= inherited:
                continue
            entry = rec.entry
            if entry.type == WORKSCHEME_STARTED_TYPE and started_rec is None:
                started_rec = rec
            elif entry.type == WORKSCHEME_STOPPING_TYPE:
                stopping_rec = rec
            elif entry.type == WORKSCHEME_ENDED_TYPE:
                ended_rec = rec
            elif entry.type in (WORKSCHEME_STEP_STARTED_TYPE, WORKSCHEME_STEP_COMPLETED_TYPE):
                child_sid = entry.get("child_session_id")
                step_key = entry.get("step_key") or ""
                if isinstance(child_sid, str) and child_sid and child_sid not in children:
                    children[child_sid] = (
                        step_key,
                        _iso_to_timestamp(rec.time, self.clock()),
                    )

        if started_rec is None:
            db.execute("DELETE FROM workscheme_runs WHERE session = ?", (sid,))
            db.execute("DELETE FROM workscheme_children WHERE session = ?", (sid,))
            return

        se = started_rec.entry
        started_at = _iso_to_timestamp(started_rec.time, self.clock())
        args_val = entries.thaw(se.get("args"))
        ceiling_val = entries.thaw(se.get("ceiling"))
        comm_val = entries.thaw(se.get("commissioned_by"))
        owner_key = se.get("owner_key") or ""
        request_id = se.get("request_id")
        request_digest = se.get("request_digest")

        # A run owns all its questions, including closed ones. There is no
        # enclosing chat input from which the kernel can infer their turn.
        db.execute("UPDATE asks SET turn = session WHERE session = ?", (sid,))
        if ended_rec is not None:
            ee = ended_rec.entry
            outcome = ee.get("outcome") or "failed"
            status = outcome
            result_val = entries.thaw(ee.get("result"))
            result_json = (
                json.dumps(result_val, ensure_ascii=False)
                if result_val is not None
                else None
            )
            error_text = ee.get("error")
            elapsed_seconds = float(ee.get("elapsed_seconds") or 0.0)
            ended_at = _iso_to_timestamp(ended_rec.time, started_at)
            session_state = "failed" if outcome == "failed" else "idle"
        else:
            outcome = None
            has_committed_stop = (
                stopping_rec is not None
                or db.execute(
                    "SELECT 1 FROM inbox WHERE session = ? AND kind = 'stop' LIMIT 1",
                    (sid,),
                ).fetchone()
                is not None
            )
            status = "stopping" if has_committed_stop else "running"
            result_json = None
            error_text = None
            elapsed_seconds = None
            ended_at = None
            session_state = "running"

        db.execute(
            "INSERT OR REPLACE INTO workscheme_runs "
            "(session, name, scope, path, sha256, workspace, args_json, ceiling_json, "
            "commissioned_by_json, project_id, owner_key, request_id, request_digest, "
            "status, outcome, result_json, error, elapsed_seconds, started_at, ended_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                sid,
                se.get("name") or "",
                se.get("scope") or "user",
                se.get("path") or "",
                se.get("sha256") or "",
                se.get("workspace"),
                json.dumps(args_val if isinstance(args_val, dict) else {}, ensure_ascii=False),
                json.dumps(ceiling_val, ensure_ascii=False) if ceiling_val is not None else None,
                json.dumps(comm_val, ensure_ascii=False) if comm_val is not None else None,
                se.get("project_id"),
                owner_key,
                request_id,
                request_digest,
                status,
                outcome,
                result_json,
                error_text,
                elapsed_seconds,
                started_at,
                ended_at,
            ),
        )
        db.execute("DELETE FROM workscheme_children WHERE session = ?", (sid,))
        for child_sid, (step_key, created_at) in children.items():
            # Only link children that actually exist as owned sessions (skip ceiling-refused attempts).
            exists = db.execute(
                "SELECT 1 FROM sessions WHERE id = ? AND parent = ?",
                (child_sid, sid),
            ).fetchone()
            if exists is None:
                continue
            db.execute(
                "INSERT OR IGNORE INTO workscheme_children "
                "(session, child_session, step_key, created_at) "
                "VALUES (?, ?, ?, ?)",
                (sid, child_sid, step_key, created_at),
            )
        if ended_rec is not None:
            with self._lock:
                self._known_runs.add(sid)
                self._stopping_runs.discard(sid)
            db.execute(
                "UPDATE sessions SET state = ?, end_seq = MAX(end_seq, ?) WHERE id = ?",
                (session_state, ended_rec.seq, sid),
            )
        else:
            with self._lock:
                self._known_runs.add(sid)
                if status == "stopping":
                    self._stopping_runs.add(sid)
            parked = timeline.parked_ask(records, current_turn=True)
            if parked and status == "running":
                db.execute(
                    "UPDATE asks SET status='open',closed_at=NULL WHERE session=? AND id=?",
                    (sid, parked.entry.id),
                )
                session_state = "waiting"
            db.execute("UPDATE sessions SET state=? WHERE id=?", (session_state, sid))

    # ---- Protocol message handlers ----

    def _describe(self, item, workspace):
        decision = trust.evaluate_trust(
            item, projects_service=self._projects_service(), workspace=workspace,
        )
        return {
            "name": item.name, "scope": item.scope, "path": item.path,
            "description": item.description, "args_schema": item.args_schema,
            "shadows": list(item.shadows), "sha256": item.sha256, "trusted": decision.trusted,
            "trust_reason": decision.reason, "project_id": decision.project_id,
        }

    @staticmethod
    def api():
        """Describe only the public canvas methods, directly from the host in this build."""
        def signatures(prefix, cls, names):
            lines = []
            for name in names.split():
                method = inspect.signature(getattr(cls, name))
                arguments = list(method.parameters.values())[1:]
                lines.append(f"{prefix}.{name}{method.replace(parameters=arguments)}")
            return "\n".join(lines)

        return PROMPTS.text(
            "api",
            work_methods=signatures("work", host.Work, "agent agent_access board send wait parallel step ask restart"),
            agent_methods=signatures("a", host.Agent, "run send answer stop"),
            board_methods=signatures("updates", host.Board, "post read wait"),
        )

    def catalog(self, request, principal=None, *, sandbox=None):
        action, name, script = (request.get(field) for field in ("action", "name", "script"))
        workspace, scope = request.get("workspace"), request.get("scope")
        if action == "api":
            if any(value is not None for value in (name, script, scope)):
                raise Refused("The host API is independent of name, source and scope.")
            return {"ok": True, "api": self.api()}
        root = self._user_workschemes_root()
        control = self.runtime.paths.control
        try:
            if action == "save":
                if principal and principal.max_mode == "readOnly":
                    raise Refused("Saving a workscheme requires write access.")
                item = discovery.save_workscheme(
                    name, script, root, scope=scope or "user", workspace=workspace,
                    control=control, sandbox=sandbox,
                )
                return {"ok": True, "workscheme": self._describe(item, workspace)}
            if script is not None:
                raise Refused("Source applies to save.")
            with discovery.open_validated_workspace(workspace) as (fd, real):
                options = {"workspace_fd": fd, "workspace_path": real, "scope": scope, "control": control}
                folder = str(real) if real is not None else None
                if action == "list":
                    found = discovery.discover_workschemes(root, name=name, **options)
                    return {"ok": True, "workschemes": [self._describe(item, folder) for item in found]}
                if action == "read":
                    item = discovery.resolve_workscheme(name, root, **options)
                    return {"ok": True, "workscheme": {
                        **self._describe(item, folder), "source": item.source_bytes.decode("utf-8"),
                    }}
        except (ValueError, OSError) as exc:
            raise Refused(str(exc)) from None
        raise Refused("Choose api, list, read or save.")

    def design(self, request, principal):
        """Commission an ordinary, resumable agent restricted to the catalog."""
        text = request.get("text")
        if not isinstance(text, str) or not text.strip():
            raise Refused("Describe the workscheme you want to build.")
        name, scope = request.get("name"), request.get("scope")
        if name is None and scope is None:
            starting_point = PROMPTS.text("new_design")
        else:
            if scope not in ("project", "user", "builtin"):
                raise Refused("Choose the starting workscheme's scope.")
            try:
                discovery.validate_workscheme_name(name)
            except ValueError as error:
                raise Refused(str(error)) from None
            starting_point = PROMPTS.text("variation", name=name, scope=scope)
        destination = request.get("save_scope", "user")
        if destination not in ("user", "project"):
            raise Refused("Choose the global library or this project as the destination.")
        params = {k: request[k] for k in (
            "workspace", "mode", "network", "model", "effort", "text", "source",
        ) if k in request}
        params.setdefault("mode", "workspace")
        params.update(
            title="Design · " + (name or " ".join(text.split())[:56]),
            workscheme_destination=destination,
            frame=PROMPTS.text("workshop", starting_point=starting_point, destination=destination),
            tools=["workschemes"], skills=[],
        )
        sid = self.runtime.services["agents"].launch(
            caller_scope(principal), params, principal, request["id"],
        )
        return {"ok": True, "session": sid}

    def _find_existing_request(self, owner_key, req_id):
        if not req_id:
            return None
        rows = self.runtime.store.query(
            "SELECT * FROM workscheme_runs WHERE owner_key = ? AND request_id = ? LIMIT 1",
            owner_key,
            req_id,
        )
        return rows[0] if rows else None

    def launch(self, request, principal, *, parent=None, bounds=None):
        """Reserve a caller's launch before looking up mutable files or project grants."""
        name, source, scope = (request.get(field) for field in ("name", "script", "scope"))
        if (name is None) == (source is None):
            raise Refused("Choose exactly one workscheme name or inline source.")
        if source is not None and scope is not None:
            raise Refused("Only a named workscheme has a scope.")
        if source is not None and (not isinstance(source, str) or not source.strip()):
            raise Refused("Inline source must be nonempty UTF-8 text.")
        if not isinstance(request.get("args", {}), dict):
            raise Refused("Workscheme args must be a JSON object.")
        try:
            workspace = discovery.normalize_workspace_key(request.get("workspace"))
            args = validate_json_value(request.get("args", {}), label="args")
        except (TypeError, ValueError) as exc:
            raise Refused(str(exc)) from None
        owner = agent_scope.agent(parent) if parent else caller_scope(principal)
        key = request["id"]
        launch = dict(name=name, script=source, scope=scope, workspace=workspace, args=args)
        if "expected_sha256" in request:
            launch["expected_sha256"] = request["expected_sha256"]
        digest = request_hash(launch, principal=principal)
        flight = owner, key
        while True:
            with self._inflight_lock:
                existing = self._inflight_requests.get(flight)
                if existing is None:
                    self._inflight_requests[flight] = threading.Event()
                    break
            existing.wait()
        try:
            if previous := self._find_existing_request(owner, key):
                if previous["request_digest"] != digest:
                    raise Refused("This launch id was used for a different workscheme request.")
                return previous["session"]
            try:
                with discovery.open_validated_workspace(workspace) as (fd, real):
                    workspace = str(real) if real is not None else None
                    if workspace:
                        agent_scope.resolve_place("inherit", workspace)
                    if name is not None:
                        item = discovery.resolve_workscheme(
                            name, self._user_workschemes_root(), scope=scope,
                            workspace_fd=fd, workspace_path=real, control=self.runtime.paths.control,
                        )
                    else:
                        item = discovery.DiscoveredWorkscheme.read(
                            "inline", "inline", "<inline>", source.encode("utf-8"),
                        )
                    discovery.validate_program(item.source_bytes)
            except (ValueError, OSError) as exc:
                raise Refused(str(exc)) from None
            if "expected_sha256" in request and request["expected_sha256"] != item.sha256:
                raise Refused("This workscheme changed. Refresh the catalog and review the new version.")
            if item.args_schema and (error := schema_problem(args, item.args_schema, "args")):
                raise Refused(error)
            decision = trust.evaluate_trust(
                item, projects_service=self._projects_service(), workspace=workspace,
            )
            try:
                trust.check_shadow(item, decision)
            except trust.WorkschemeTrustError as exc:
                raise Refused(str(exc)) from None
            sid, _ = self._start_new_run(
                discovered=item, workspace=workspace, args=args, project_id=decision.project_id,
                principal=principal, source=request.get("source") or "workscheme",
                owner_key=owner, request_id=key, request_digest=digest,
                approval_needed=not decision.trusted, parent=parent, bounds=bounds,
            )
            return sid
        finally:
            with self._inflight_lock:
                self._inflight_requests.pop(flight).set()

    def prepare_deferred_wait(self, name, request, principal):
        seconds = observations.duration(request.get("wait_seconds", 50))
        sid = self.launch(request, principal)
        return self.runtime.services["agents"].wait_for(
            caller_scope(principal), [sid], seconds, "all_settled", single=True,
        )

    def run_workscheme_message(self, request, principal=None):
        return self.runtime.services["agents"].resolve(
            self.prepare_deferred_wait("workscheme/run", request, principal),
        )

    def _start_new_run(self, **fields):
        with self.runtime.admitting_change():
            return self._publish_run(**fields)

    def _publish_run(
        self,
        *,
        discovered,
        workspace,
        args,
        project_id,
        principal,
        source,
        owner_key,
        request_id,
        request_digest,
        approval_needed=False,
        parent=None,
        bounds=None,
    ):
        runtime = self.runtime
        started = datetime.fromtimestamp(self.clock()).astimezone()
        now = started.timestamp()
        actor = (
            principal.actor
            if principal is not None
            else attribution.actor_from_source(source)
        )
        actor_dict = actor.to_dict()
        ceiling = {"max_mode": "workspace", "max_network": "on", **(bounds or {})}
        if principal is not None:
            if principal.max_mode is not None:
                ceiling["max_mode"] = principal.max_mode
            if principal.max_network is not None:
                ceiling["max_network"] = principal.max_network
            if principal.relayed:
                ceiling["relayed"] = True

        parent_mode = "readOnly" if ceiling.get("max_mode") == "readOnly" else "workspace"
        parent_network = ceiling.get("max_network") or "on"
        parent_model = runtime.model or "workscheme"
        pins = {"agent": {"owner": owner_key, "contacts": []}}
        for field in ("budget_weighted_tokens", "timeout_seconds"):
            if field in ceiling:
                pins[field] = ceiling[field]
        if ceiling.get("max_mode") or ceiling.get("max_network"):
            pins["ceiling"] = {
                k: v for k, v in (
                    ("mode", ceiling.get("max_mode")),
                    ("network", ceiling.get("max_network")),
                )
                if v is not None
            }
        session_row = {
            "title": f"Orchestration · {discovered.name}",
            "source": source,
            "model": parent_model,
            "mode": parent_mode,
            "network": parent_network,
            "parent": parent,
            "started_by": "zero" if parent else "user",
            "commissioned_by": actor_dict,
            "created_at": now,
            **({"pins": pins} if pins else {}),
        }

        run_id = None
        handle = None
        started_rec = None
        with runtime.tree_stop_gate.shared(), runtime.membership_guard():
            if parent and runtime.is_stopping_tree(parent):
                raise Refused("The commissioning agent is stopping.")
            if workspace:
                # Pin the same verified checkout for the session and every replay of its host.
                runtime.check_refuse_admit(workspace=workspace)
                if inherited := ceiling.get("managed_worktree"):
                    pins.update(managed_worktree=inherited, managed_worktree_shared=True)
                elif shared := runtime.services["worktrees"].shared_workspace(workspace):
                    pins.update(shared.pins_patch)
                    ceiling["managed_worktree"] = pins["managed_worktree"]
            for tries in range(1, ID_TRIES + 1):
                candidate = new_id()
                candidate_handle = _RunHandle(run_id=candidate, started_at=now)
                # Preserve any active handle on ID collision and check store before writing log.
                with self._lock:
                    if self._shutting_down:
                        raise Refused(
                            "the server is shutting down; send it again once it's back"
                        )
                    if candidate in self._active_runs:
                        if tries == ID_TRIES:
                            raise RuntimeError("Could not allocate a unique workscheme run id.")
                        continue
                    self._active_runs[candidate] = candidate_handle

                log_path = runtime.paths.sessions / f"{candidate}.jsonl"
                if runtime.store.session(candidate) is not None or log_path.exists():
                    with self._lock:
                        if self._active_runs.get(candidate) is candidate_handle:
                            self._active_runs.pop(candidate, None)
                    if tries == ID_TRIES:
                        raise RuntimeError("Could not allocate a unique workscheme run id.")
                    continue

                dedicated = None
                try:
                    if not workspace:
                        dedicated = agent_scope.dedicated_workspace(runtime.paths.home, candidate)
                        ceiling["agent_workspace"] = str(dedicated)
                        pins["agent_workspace"] = str(dedicated)
                    folder = workspace or str(dedicated)
                    session_row["workspace"] = folder
                    started_entry = make_workscheme_started_entry(
                        recorded_at=started.isoformat(),
                        name=discovered.name,
                        approval_needed=approval_needed,
                        scope=discovered.scope,
                        path=discovered.path,
                        sha256=discovered.sha256,
                        workspace=folder,
                        source=discovered.source_bytes.decode("utf-8"),
                        args=args,
                        ceiling=ceiling or None,
                        commissioned_by=actor_dict,
                        request_id=request_id,
                        owner_key=owner_key,
                        request_digest=request_digest,
                        project_id=project_id,
                    )
                    staged_records = runtime.stage_session_log(
                        candidate,
                        header_kwargs={
                            "model": session_row["model"],
                            "mode": session_row["mode"],
                            "settings": {
                                "model": session_row["model"],
                                "mode": session_row["mode"],
                                "network": session_row["network"],
                                "workspace": session_row["workspace"],
                            },
                            "row": session_row,
                        },
                        extra_entries=(started_entry,),
                    )
                    started_rec = staged_records[-1]
                except BaseException:
                    log_path.unlink(missing_ok=True)
                    if dedicated:
                        with suppress(OSError):
                            dedicated.rmdir()
                    with self._lock:
                        if self._active_runs.get(candidate) is candidate_handle:
                            self._active_runs.pop(candidate, None)
                    raise

                started_seq = started_rec.seq

                def write_run_row(db, sid, _seq=started_seq):
                    db.execute(
                        "UPDATE sessions SET state = 'running', log_seq = MAX(log_seq, ?) "
                        "WHERE id = ?",
                        (_seq, sid),
                    )
                    db.execute(
                        "INSERT INTO workscheme_runs "
                        "(session, name, scope, path, sha256, workspace, args_json, "
                        "ceiling_json, commissioned_by_json, project_id, owner_key, "
                        "request_id, request_digest, status, outcome, result_json, "
                        "error, elapsed_seconds, started_at, ended_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'running', "
                        "NULL, NULL, NULL, NULL, ?, NULL)",
                        (
                            sid,
                            discovered.name,
                            discovered.scope,
                            discovered.path,
                            discovered.sha256,
                            folder,
                            json.dumps(args, ensure_ascii=False),
                            json.dumps(ceiling, ensure_ascii=False) if ceiling else None,
                            json.dumps(actor_dict, ensure_ascii=False),
                            project_id,
                            owner_key,
                            request_id,
                            request_digest,
                            now,
                        ),
                    )

                try:
                    runtime.store.add_session(candidate, session_row, write_run_row)
                except sqlite3.IntegrityError:
                    log_path.unlink(missing_ok=True)
                    if dedicated:
                        with suppress(OSError):
                            dedicated.rmdir()
                    with self._lock:
                        if self._active_runs.get(candidate) is candidate_handle:
                            self._active_runs.pop(candidate, None)
                    if tries == ID_TRIES:
                        raise
                    continue
                except BaseException:
                    log_path.unlink(missing_ok=True)
                    if dedicated:
                        with suppress(OSError):
                            dedicated.rmdir()
                    with self._lock:
                        if self._active_runs.get(candidate) is candidate_handle:
                            self._active_runs.pop(candidate, None)
                    raise
                run_id = candidate
                handle = candidate_handle
                with self._lock:
                    self._known_runs.add(run_id)
                break

        replay = ReplayLog((started_rec,))
        self._schedule_run_task(
            handle,
            name=discovered.name,
            scope=discovered.scope,
            path=discovered.path,
            sha256=discovered.sha256,
            workspace=folder,
            args=args,
            ceiling=ceiling,
            relayed=bool(principal.relayed) if principal is not None else False,
            source_bytes=discovered.source_bytes,
            replay=replay,
            started_at=now,
        )
        return run_id, handle
