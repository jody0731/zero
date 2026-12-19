"""Durable async workscheme replay engine (`async def run(work, args)`)."""

import asyncio
from contextlib import contextmanager, suppress
import copy
from datetime import datetime
import functools
import hashlib
import json
import math
from pathlib import Path
import re
import sys
import time
import traceback

from core import attribution, entries, timeline
from paths import own_python
from server import agent_scope, observations
from server.idempotency import caller_scope
from server.services import Principal, Refused
from server.session_actions import execution_options, new_id
from components.workschemes import questions
from components.workschemes.host import encode, fingerprint
from components.workschemes.entries import (
    WORKSCHEME_ENDED_TYPE,
    WORKSCHEME_RESTART_TYPE,
    restart_entry,
    WORKSCHEME_STARTED_TYPE,
    WORKSCHEME_STEP_COMPLETED_TYPE,
    WORKSCHEME_STEP_STARTED_TYPE,
    WORKSCHEME_STOPPING_TYPE,
    make_workscheme_step_completed_entry,
    make_workscheme_step_started_entry,
)

def is_step_key_under_prefix(key, prefix):
    return key == prefix or key.startswith(prefix + "/")


def step_request_id(run_id, step_key):
    """Deterministic caller-scoped request id bounded to protocol limits."""
    candidate = f"ws:{run_id}:{step_key}"
    if len(candidate) <= 128:
        return candidate
    digest = hashlib.sha256(step_key.encode("utf-8")).hexdigest()[:24]
    return f"ws:{run_id}:{digest}"


def validate_json_value(value, label="value"):
    """Verify `value` is strictly JSON-serializable (no NaN/Infinity/objects)."""
    try:
        encoded = json.dumps(value, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise TypeError(f"Workscheme {label} must be JSON-serializable: {exc}") from None
    return json.loads(encoded)


class ReplayLog:
    """In-memory index of durable step records reconstructed from a run's Entry log."""

    def __init__(self, records=()):
        self.started_steps = {}
        self.completed_steps = {}
        self.generation = 0
        self.restart_args = None
        self.started_entry = None
        self.stopping_entry = None
        self.ended_entry = None
        self.waited_seconds = 0.0
        self.asked_at = None
        question = None
        for rec in records:
            entry = rec.entry
            if entries.has(entry, "ask"):
                question = entry
                self.asked_at = datetime.fromisoformat(entry.created_at).timestamp()
            elif entries.has(entry, "answer") and self.asked_at is not None:
                if question.get("work_step") in self.parked_questions():
                    answered = datetime.fromisoformat(entry.created_at).timestamp()
                    self.waited_seconds += max(0, answered - self.asked_at)
                question = self.asked_at = None
            elif entry.type == WORKSCHEME_STARTED_TYPE and self.started_entry is None:
                self.started_entry = entry
            elif entry.type == WORKSCHEME_RESTART_TYPE:
                self.restart(entry)
            elif entry.type == WORKSCHEME_STEP_STARTED_TYPE:
                self.record_started(entry)
            elif entry.type == WORKSCHEME_STEP_COMPLETED_TYPE:
                if question and entries.linked_to(entry, timeline.CANCELS_ASK) == question.id:
                    question = self.asked_at = None
                key = entry.get("step_key")
                child_sid = entry.get("child_session_id")
                if isinstance(key, str):
                    self.completed_steps[key] = {
                        "kind": entry.get("kind"),
                        "result": entries.thaw(entry.get("result")),
                        "error": entry.get("error"),
                        "updates": entries.thaw(entry.get("updates")) or {},
                        "child_session_id": child_sid,
                    }
            elif entry.type == WORKSCHEME_STOPPING_TYPE:
                self.stopping_entry = entry
            elif entry.type == WORKSCHEME_ENDED_TYPE:
                self.ended_entry = entry
            # A parallel sibling can keep working after the question opens.
            # Only time after its last operation may be excluded on replay.
            if self.asked_at is not None and entry.type in (
                WORKSCHEME_STEP_STARTED_TYPE, WORKSCHEME_STEP_COMPLETED_TYPE,
            ):
                self.asked_at = datetime.fromisoformat(entry.created_at).timestamp()
        if question and question.get("work_step") not in self.parked_questions():
            self.asked_at = None

    def active_seconds(self, started_at, now):
        stop = now if self.asked_at is None else self.asked_at
        return max(0.0, stop - started_at - self.waited_seconds)

    def restart(self, entry):
        self.generation = entry.get("generation")
        self.restart_args = entries.thaw(entry.get("args"))
        self.started_steps.clear()
        self.completed_steps.clear()

    def cancelled_by_parallel(self, key):
        # A failed parallel receipt commits cancellation of its remaining
        # branches. The host replays that receipt without re-entering them.
        while "/" in key:
            key = key.rpartition("/")[0]
            receipt = self.completed_steps.get(key)
            if receipt and receipt["kind"] == "parallel" and receipt["error"]:
                return True
        return False

    def parked_questions(self):
        """A suspended tree consists solely of ask leaves and their local ancestors."""
        if not self.started_steps and self.started_entry and self.started_entry.get("approval_needed"):
            return {"trust"}
        pending = {key for key in self.started_steps.keys() - self.completed_steps.keys()
                   if not self.cancelled_by_parallel(key)}
        asks = {key for key in pending if self.started_steps[key]["kind"] == "ask"}
        ancestors = set()
        for key in asks:
            # Parallel inserts a branch index between the two recorded steps.
            parent = key.rpartition("/")[0]
            while "/" in parent:
                if not parent.rpartition("/")[2].startswith("branch"):
                    if self.started_steps.get(parent, {}).get("kind") not in LOCAL:
                        return set()
                    ancestors.add(parent)
                parent = parent.rpartition("/")[0]
            if parent != str(self.generation):
                return set()
        return asks if pending == asks | ancestors else set()

    def can_resume(self, row, question):
        if self.ended_entry or self.stopping_entry or not self.source(row["sha256"]):
            return False
        for field in ("args", "ceiling"):
            if json.loads(row[field + "_json"] or "{}") != entries.thaw(self.started_entry.get(field)):
                return False
        if question not in self.parked_questions():
            return False
        if not self.completed_steps.keys() <= self.started_steps.keys():
            return False
        for key, step in self.started_steps.items():
            kind = step["kind"]
            if kind not in LOCAL and kind not in REMOTE or not (step["meta"] or {}).get("digest"):
                return False
            if key in self.completed_steps:
                if self.completed_steps[key]["kind"] != kind:
                    return False
        return True

    def source(self, sha256):
        if self.started_entry:
            source = self.started_entry.get("source")
            if isinstance(source, str) and hashlib.sha256(source.encode()).hexdigest() == sha256:
                return source.encode()
        return None

    def record_started(self, entry):
        """Use the same durable launch identity on first execution and replay."""
        step = {
            "kind": entry.get("kind"),
            "child_session_id": entry.get("child_session_id"),
            "request_id": entry.get("request_id"),
            "meta": entries.thaw(entry.get("meta")),
            "started_at": datetime.fromisoformat(entry.created_at).timestamp(),
        }
        self.started_steps[entry.get("step_key")] = step
        return step

    def record_completed(self, step_key, *, kind, result=None, error=None, child_session_id=None, updates=None):
        self.completed_steps[step_key] = {
            "kind": kind,
            "result": copy.deepcopy(result),
            "updates": updates or {},
            "error": error,
            "child_session_id": child_session_id,
        }

    def children_under_prefix(self, prefix):
        """Return all child session ids started under step_key prefix `prefix`."""
        found = []
        seen = set()
        for key, item in self.started_steps.items():
            if is_step_key_under_prefix(key, prefix):
                cid = item.get("child_session_id")
                if isinstance(cid, str) and cid and cid not in seen:
                    seen.add(cid)
                    found.append(cid)
        return found


LOCAL = frozenset(("step", "branch", "parallel"))
REMOTE = {
    "agent_access": set(),
    "agent": {"text", "title", "frame", "place", "context", "model", "effort", "mode", "network",
              "tools", "skills", "boards", "contacts", "budget_weighted_tokens", "turn_timeout_seconds",
              "reply_schema", "wait_for_reply"},
    "run": {"agent_id", "text", "reply_schema", "mode", "network", "model", "effort"},
    "answer": {"agent_id", "text", "ask_id", "choice"},
    "send": {"to", "text"},
    "stop": {"agent_id", "close", "discard_changes"},
    "open": {"name", "members"},
    "read": {"board_id", "since_seq"},
    "post": {"board_id", "text"},
    "wait_post": {"board_id", "since_seq", "mentions", "timeout_seconds"},
    "observe": {"targets", "until", "timeout_seconds"},
    "ask": {"question", "choices"},
}


def checked_seconds(value):
    if value is not None and (
        type(value) not in (int, float) or value < 0 or not math.isfinite(value)
    ):
        raise Refused("timeout_seconds must be a finite nonnegative number.")
    return value


class Bridge:
    """All authority stays in the parent. The host supplies operation inputs only."""

    def __init__(self, service, run_id, name, workspace, ceiling, relayed, replay):
        self.service = service
        self.runtime = service.runtime
        self.run_id = run_id
        self.name = name
        self.workspace = workspace
        self.ceiling = ceiling
        self.replay = replay
        self.principal = Principal(
            actor=attribution.Actor("workscheme", run_id, name), relayed=relayed,
            max_mode=ceiling.get("max_mode", "workspace"),
            max_network=ceiling.get("max_network", "on"),
        )
        self.owner = caller_scope(self.principal)
        self.source = f"workscheme:{name}"
        self.agents = self.runtime.services["agents"]
        self.boards = self.runtime.services["boards"]
        self.pending = {}
        self.open_question = None
        self.watch = {run_id}
        self.local = set()
        self.timer = None

    def sandbox(self):
        return self.runtime.services["sandbox"].interpreter(
            self.workspace, mode=self.principal.max_mode, network=self.principal.max_network,
            writable_paths=self.ceiling.get("writable_paths"),
            managed_worktree=self.ceiling.get("managed_worktree"),
            agent_workspace=self.ceiling.get("agent_workspace"),
        )

    def checkouts(self):
        children = self.service._children_of(self.run_id)
        return self.runtime.services["worktrees"].owned_checkouts(children)

    def check_running(self):
        self.service.require_active_unclosing(self.run_id)
        if self.runtime.is_stopping_tree(self.run_id):
            raise asyncio.CancelledError("Workscheme tree is stopping.")

    @contextmanager
    def commit_guard(self):
        with self.runtime.tree_stop_gate.shared():
            self.check_running()
            yield

    def receipt(self, sid):
        return self.agents.snapshot(self.owner, sid)

    def agent_defaults(self):
        mode = "readOnly" if self.principal.max_mode == "readOnly" else "workspace"
        return {"mode": mode, "network": self.principal.max_network}

    def launch(self, key, step, fields):
        request = {**fields, "source": self.source, "workspace": self.workspace}
        wait = request.pop("wait_for_reply", True)
        if type(wait) is not bool:
            raise Refused("wait must be a boolean.")
        for name, value in self.agent_defaults().items():
            request.setdefault(name, value)
        bounds = {"mode": self.principal.max_mode, "network": self.principal.max_network}
        for field, parameter in (
            ("budget_weighted_tokens", "budget_weighted_tokens"), ("timeout_seconds", "turn_timeout_seconds"),
        ):
            if (cap := self.ceiling.get(field)) is not None:
                bounds[field] = cap
                request.setdefault(parameter, cap)
                if type(request[parameter]) not in (float, int) or request[parameter] > cap:
                    raise Refused(f"{parameter} exceeds the workscheme ceiling.")
        if (paths := self.ceiling.get("writable_paths")) is not None:
            bounds["writable_paths"] = [] if request["mode"] == "readOnly" else paths
        if self.ceiling.get("tools") is not None:
            allowed = self.ceiling["tools"]
            request["tools"] = [tool for tool in request.get("tools", allowed) if tool in allowed]
        roots = [self.workspace]
        roots.extend(checkout["path"] for checkout in self.checkouts())

        def link(db, sid):
            self.service.require_active_unclosing(self.run_id)
            db.execute(
                "INSERT OR IGNORE INTO workscheme_children VALUES (?,?,?,?)",
                (self.run_id, sid, key, step["started_at"]),
            )

        sid = self.agents.launch(
            self.owner, request, self.principal, step["request_id"],
            parent=self.run_id, ceiling=bounds, allowed_roots=roots, writers=(link,),
            guard=self.commit_guard, preallocated_sid=step["child_session_id"],
            agent_workspace=self.ceiling.get("agent_workspace"),
        )
        turn = f"launch:{sid}" if wait and fields.get("text") is not None else None
        refresh = self.runtime.services["worktrees"].worktree_summary(sid) is not None
        return self.await_turn(key, sid, turn, refresh=refresh)

    def await_turn(self, key, sid, turn, *, refresh=False):
        self.watch.add(sid)

        def check():
            if turn is None:
                return self.receipt(sid)
            return self.agents.turn_receipt(self.owner, sid, turn) or PENDING

        if refresh:
            # A newly provisioned checkout needs a fresh read-only mount even for a cold agent.
            self.pending[key] = check
            return PENDING
        return self.defer(key, check)

    def await_agents(self, key, targets, until, step, *, single=False):
        agent_scope.require(self.runtime.store, self.owner, targets)
        self.watch.update(targets)
        meta = step["meta"]

        def check():
            current = observations.snapshot(self.runtime, targets)
            if observations.ready(current, until, meta.get("cursors", {})) or expired(meta):
                if single:
                    return self.receipt(targets[0])
                return [self.receipt(sid) for sid in targets]
            return PENDING

        return self.defer(key, check)

    def defer(self, key, check):
        result = check()
        if result is PENDING:
            self.pending[key] = check
        return result

    def poll_question(self, key, fields):
        reply, self.open_question = self.service.question(self.run_id, key, fields)
        return PENDING if self.open_question is not None else reply

    def remote(self, key, operation, fields, step):
        request_id = step["request_id"]
        if operation == "agent_access":
            return {
                "defaults": self.agent_defaults(),
                "network_by_mode": execution_options(self.principal),
            }
        if operation == "agent":
            return self.launch(key, step, fields)
        if operation in ("run", "answer"):
            if operation == "answer" and not fields.get("ask_id"):
                raise Refused("An answer needs an ask_id.")
            sid = self.agents.send(
                self.owner, {**fields, "source": self.source}, self.principal, request_id, queue=True,
            )
            if operation == "run":
                return self.await_turn(key, sid, f"message:{self.owner}:{request_id}")
            return self.await_agents(key, [sid], "all_settled", step, single=True)
        if operation == "stop":
            return self.agents.stop_agent(
                self.owner, {**fields, "source": self.source}, self.principal, request_id,
            )
        if operation == "observe":
            meta = step["meta"]
            return self.await_agents(key, meta["targets"], fields["until"], step)
        if operation == "send":
            return self.runtime.services["subagents"].deliver(
                self.run_id, fields.get("to"), fields.get("text"),
                principal=self.principal, idempotency_key=request_id,
            )
        if operation == "ask":
            return self.defer(key, lambda: self.poll_question(key, fields))
        if operation == "wait_post":
            self.watch.add(fields["board_id"])

            def read_board():
                result = self.runtime.store.read(lambda db: self.boards.read(
                    db, self.owner, fields["board_id"], since_seq=fields.get("since_seq", 0),
                    mentions=fields.get("mentions"),
                ))
                return result if result["posts"] or expired(step["meta"]) else PENDING

            return self.defer(key, read_board)
        if operation == "post":
            return self.boards.command(
                self.owner, "post", board_id=fields["board_id"], message=fields["text"], key=request_id,
            )
        return self.boards.command(self.owner, operation, **fields, key=request_id)

    def start(self, key, operation, fields):
        digest = fingerprint(operation, fields)
        if step := self.replay.started_steps.get(key):
            if step["kind"] != operation or step["meta"]["digest"] != digest:
                raise RuntimeError(f"replay_diverged at {key} ({operation})")
            return step
        meta = {"digest": digest}
        if operation in ("observe", "wait_post"):
            seconds = checked_seconds(fields.get("timeout_seconds"))
            if seconds is not None:
                meta["deadline"] = time.time() + seconds
        if operation == "observe":
            targets = agent_scope.ids(fields.get("targets"), "targets") or self.service._children_of(self.run_id)
            agent_scope.require(self.runtime.store, self.owner, targets)
            if fields.get("until") not in observations.UNTIL:
                raise Refused("Invalid observation predicate.")
            meta["targets"] = targets
            meta["cursors"] = observations.cursors(observations.snapshot(self.runtime, targets))
        data = {
            "kind": operation, "request_id": step_request_id(self.run_id, key), "meta": meta,
            "child_session_id": new_id() if operation == "agent" else None,
        }
        label = fields.get("name") if operation in ("step", "open") else None
        if not isinstance(label, str):
            label = None
        entry = make_workscheme_step_started_entry(step_key=key, label=label, **data)
        self.service.append_parent_entry(self.run_id, entry)
        return self.replay.record_started(entry)

    def finish(self, key, value=None, error=None, updates=None):
        step = self.replay.started_steps[key]
        if key in self.replay.completed_steps:
            raise Refused("The step already has a receipt.")
        data = {
            "kind": step["kind"], "result": value, "error": error, "updates": updates,
            "child_session_id": step["child_session_id"],
        }
        entry = make_workscheme_step_completed_entry(step_key=key, **data)
        self.service.append_parent_entry(self.run_id, entry)
        self.replay.record_completed(key, **data)
        return {"error": error} if error else {"value": value}

    def invoke(self, key, operation, arguments):
        self.check_running()
        if not isinstance(key, str) or len(key) > 512 or not re.fullmatch(
            rf"{self.replay.generation}(?:/(?:branch)?[0-9]+)+", key,
        ):
            raise Refused("Invalid step key.")
        if not isinstance(arguments, dict):
            raise Refused("Step parameters must be an object.")
        if operation not in LOCAL and (
            operation not in REMOTE or arguments.keys() - REMOTE[operation]
        ):
            raise Refused(f"Unknown workscheme operation or parameters: {operation}.")
        step = self.start(key, operation, arguments)
        if finished := self.replay.completed_steps.get(key):
            return completed(finished)
        if operation in LOCAL:
            self.local.add(key)
            return {"perform": True}
        try:
            value = self.remote(key, operation, arguments, step)
        except (Refused, ValueError, TypeError) as exc:
            return self.finish(key, error=str(exc))
        if value is PENDING:
            return {"pending": True}
        return self.finish(key, value)

    def complete(self, key, *, value=None, error=None, updates=None):
        if key not in self.local:
            raise Refused("Only a local step can submit its own result.")
        self.local.remove(key)
        if error and self.replay.started_steps[key]["kind"] == "parallel":
            children = self.replay.children_under_prefix(key)
            if not self.service.stop_specific_children(children, self.run_id, self.principal, self.source):
                raise RuntimeError("Parallel cleanup is still pending.")
            self.pending = {k: v for k, v in self.pending.items() if not is_step_key_under_prefix(k, key)}
        return self.finish(key, value, error, updates)

    def progress(self):
        advanced = False
        for key, check in tuple(self.pending.items()):
            try:
                result = check()
            except Refused as exc:
                self.finish(key, error=str(exc))
            else:
                if result is PENDING:
                    continue
                self.finish(key, result)
            del self.pending[key]
            advanced = True
        return advanced

    async def call(self, fn, *args, **kwargs):
        return await self.service.run_tracked_sync_step(
            self.run_id, functools.partial(fn, *args, **kwargs),
        )

    @contextmanager
    def question_pause(self, waiting):
        """Only a replayable question boundary can release admission and pause time."""
        if (self.open_question is None or self.open_question.get("work_step") not in waiting
                or waiting != self.replay.parked_questions()):
            yield
            return
        with self.service.parked_question(self.run_id, self.open_question.id) as parked:
            end = self.timer.when()
            if not parked or end is None:
                yield
                return
            loop = asyncio.get_running_loop()
            remaining = end - loop.time()
            self.timer.reschedule(None)
            try:
                yield
            finally:
                self.timer.reschedule(loop.time() + remaining)

    async def parked(self, check=None):
        if not self.pending and check is None:
            raise Refused("A workscheme can only park on a registered event.")
        loop = asyncio.get_running_loop()
        wake = asyncio.Event()

        def notify(sids):
            if not self.watch.isdisjoint(sids):
                loop.call_soon_threadsafe(wake.set)

        token = self.runtime.watcher_hub.add_wait_listener(notify)
        try:
            while True:
                wake.clear()
                self.check_running()
                if check is not None:
                    if (value := await self.call(check)) is not PENDING:
                        return value
                elif await self.call(self.progress):
                    return
                self.service.release_idle_workers()
                deadline = min((
                    self.replay.started_steps[key]["meta"].get("deadline", math.inf)
                    for key in self.pending
                ), default=math.inf)
                waiting = {"trust"} if check is not None else self.pending.keys()
                with self.question_pause(waiting):
                    if math.isfinite(deadline):
                        with suppress(TimeoutError):
                            await asyncio.wait_for(wake.wait(), max(0, deadline - time.time()))
                    else:
                        await wake.wait()
        finally:
            self.runtime.watcher_hub.remove_wait_listener(token)

    def launch_packet(self, source, path, sha256, args):
        history = {}
        for key, step in self.replay.started_steps.items():
            history[key] = {"digest": step["meta"]["digest"]}
            if key in self.replay.completed_steps:
                history[key]["completed"] = completed(self.replay.completed_steps[key])
            elif step["kind"] in LOCAL:
                self.local.add(key)
                history[key]["perform"] = True
        return {
            "source": source, "path": path, "sha256": sha256, "args": args, "id": self.run_id,
            "generation": self.replay.generation, "workspace": self.workspace, "history": history,
        }

    async def run(self, source, path, sha256, args):
        if self.replay.started_entry.get("approval_needed"):
            decision = await self.parked(functools.partial(
                self.poll_question, "trust", questions.approval(self.replay.started_entry),
            ))
            if decision not in ("once", "trust"):
                raise Refused("The user declined this workscheme.")
        sandbox, environment = await self.call(self.sandbox)
        runner = Path(__file__).resolve().parents[2] / "apps" / "cli" / "main.py"
        argv = [*own_python(), "-S", "-B", str(runner), "workscheme-host"]
        while True:
            self.check_running()
            self.local.clear()
            self.pending.clear()
            if self.replay.restart_args is not None:
                args = self.replay.restart_args
            launch = self.launch_packet(source, path, sha256, args)
            sandbox.readable_checkouts = await self.call(self.checkouts)
            async with sandbox.host(argv, environment=environment) as channel:
                seq = 0
                while True:
                    raw = await channel.receive()
                    message = json.loads(raw)
                    seq += 1
                    if message.get("jsonrpc") != "2.0" or message.get("id") != seq:
                        raise Refused("Invalid host request sequence.")
                    method = message["method"]
                    params = validate_json_value(message["params"])
                    self.check_running()
                    result = None
                    if method == "launch" and seq == 1:
                        result = launch
                    elif method == "invoke":
                        result = await self.call(self.invoke, **params)
                    elif method == "complete":
                        result = await self.call(self.complete, **params)
                    elif method == "restart":
                        if not isinstance(params["args"], dict):
                            raise Refused("Restart arguments must be a JSON object.")
                        updated = restart_entry(self.replay.generation + 1, params["args"])
                        await self.call(self.service.append_parent_entry, self.run_id, updated)
                        self.replay.restart(updated)
                    elif method == "fail":
                        raise RuntimeError(params["error"])
                    elif method not in ("park", "finish"):
                        raise Refused(f"Unknown host method: {method}.")
                    await channel.send(encode({"jsonrpc": "2.0", "id": seq, "result": result}))
                    if method in ("park", "finish", "restart"):
                        break
            if method == "finish":
                return params["value"]
            if method == "park":
                await self.parked()


PENDING = object()


def expired(meta):
    return "deadline" in meta and time.time() >= meta["deadline"]


def completed(step):
    result = {"error": step["error"]} if step["error"] else {"value": step["result"]}
    if step.get("updates"):
        result["updates"] = step["updates"]
    return result


async def execute_workscheme_run(
    service,
    run_handle,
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
    """Execute or replay `async def run(work, args)` and persist durable terminal state."""
    work = Bridge(service, run_handle.run_id, name, workspace, ceiling, relayed, replay)

    async def _handle_failure(error_text):
        # Close child admission BEFORE snapshotting children so no sibling can commit after snapshot.
        service.begin_run_closing(run_handle.run_id)
        try:
            reaped = await asyncio.shield(
                service.run_tracked_sync_step(
                    run_handle.run_id,
                    functools.partial(
                        service.stop_all_children_for_failure,
                        run_handle.run_id,
                        work.principal,
                        work.source,
                    ),
                )
            )
        except asyncio.CancelledError:
            reason = service.cancel_reason_of(run_handle)
            if reason == "shutdown":
                service.detach_run_on_shutdown(run_handle)
                return
            return
        reason = service.cancel_reason_of(run_handle)
        if reason == "shutdown":
            service.detach_run_on_shutdown(run_handle)
            return
        if reason == "stopped":
            return
        if not reaped:
            # Keep parent nonterminal (`stopping`, waiters parked) until quiescence completes.
            service.mark_run_pending_cleanup(
                run_handle.run_id, outcome="failed", error=error_text,
            )
            return
        elapsed = max(0.0, time.time() - started_at)
        service.finish_run(
            run_handle,
            outcome="failed",
            result=None,
            error=error_text,
            elapsed_seconds=elapsed,
        )

    try:
        if service.cancel_reason_of(run_handle) is not None:
            raise asyncio.CancelledError("Workscheme run cancelled before start.")
        remaining = ceiling.get("timeout_seconds")
        if remaining is not None:
            remaining -= replay.active_seconds(started_at, service.clock())
        try:
            async with asyncio.timeout(remaining) as work.timer:
                raw_result = await work.run(source_bytes.decode("utf-8"), path, sha256, args)
        except TimeoutError:
            if not work.timer.expired():
                raise
            await _handle_failure(f"Workscheme exceeded its inherited timeout ({ceiling['timeout_seconds']:g} s).")
            return
        if service.is_run_pending_cleanup(run_handle):
            # Never settle `completed` after an unreaped parallel sibling cleanup failure!
            return
        if service.cancel_reason_of(run_handle) is not None:
            raise asyncio.CancelledError("Workscheme run cancelled before finish.")
        clean_result = (
            validate_json_value(raw_result, label="return value")
            if raw_result is not None
            else None
        )
        elapsed = max(0.0, time.time() - started_at)
        await asyncio.to_thread(
            service.finish_run,
            run_handle,
            outcome="completed",
            result=clean_result,
            error=None,
            elapsed_seconds=elapsed,
        )
    except asyncio.CancelledError as exc:
        reason = service.cancel_reason_of(run_handle)
        if reason == "shutdown":
            # Clean server stop: leave the run unended so the next server start replays it.
            service.detach_run_on_shutdown(run_handle)
            return
        if reason == "stopped":
            # User tree stop: `after_tree_stop` writes `workschemes/ended(outcome="stopped")`
            # strictly AFTER all children, subagents, jobs, and sync steps have been reaped.
            return
        # Internally raised CancelledError without external stop/shutdown -> settle as failed!
        error_text = f"CancelledError: {exc}" if str(exc) else "CancelledError"
        await _handle_failure(error_text)
    except Exception as exc:
        error_text = f"{type(exc).__name__}: {exc}"
        traceback.print_exc(file=sys.stderr)
        await _handle_failure(error_text)
    finally:
        run_handle.task_done_event.set()
        # Re-arm quiescence check in case the last lingering child exited before task_done_event.
        if service.is_run_pending_cleanup(run_handle):
            service.schedule_quiescence_check(run_handle.run_id)
