"""Commission, steer and observe agents on the existing session writer and selector."""

from contextlib import suppress
from functools import partial
import json
from pathlib import Path
import threading
import time

from core import replies
from server import agent_scope, observations
from server.idempotency import caller_scope, request_hash
from server.runtime import Message
from server.services import Refused, Service
from server.session_actions import new_id
from components.agents.receipts import page_size, receipt


SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_launches (
    owner TEXT NOT NULL,
    request_id TEXT NOT NULL,
    digest TEXT NOT NULL,
    session TEXT NOT NULL UNIQUE REFERENCES sessions(id) ON DELETE CASCADE,
    PRIMARY KEY(owner, request_id)
);
CREATE TABLE IF NOT EXISTS agent_cursors (
    agent_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    observer TEXT NOT NULL,
    seq INTEGER NOT NULL,
    PRIMARY KEY(agent_id,observer)
);
"""

START_FIELDS = (
    "title", "frame", "mode", "network", "model", "effort", "tools", "skills",
    "budget_weighted_tokens", "subagents", "ask_policy",
)
SEND_FIELDS = ("mode", "network", "model", "effort")


def validate_text(request):
    if not isinstance(request.get("text"), str) or not request["text"].strip():
        raise Refused("An agent message needs nonempty text.")


def context_of(request):
    if "fork_from" in request or "fork_seq" in request:
        return {name: request.get(name) for name in ("fork_from", "fork_seq")}
    return request.get("context", "fresh")


def scoped_target(store, scope, request):
    sid = request.get("agent_id")
    if not isinstance(sid, str) or not sid:
        raise Refused("An agent_id is required.")
    agent_scope.require(store, scope, [sid])
    return sid


class Agents(Service):
    name = "agents"
    schema = SCHEMA
    tables = ("agent_launches",)
    principal_messages = (
        "agent/start", "agent/send", "agent/wait", "agent/read", "agent/list", "agent/stop",
    )
    deferred_wait_messages = ("agent/start", "agent/send", "agent/wait")

    def __init__(self):
        self._launch_lock = threading.Lock()
        self._starting = {}

    def messages(self):
        return {
            "agent/read": self.read,
            "agent/list": self.list_agents,
            "agent/stop": self.stop,
            **{name: partial(self.observe, name) for name in self.deferred_wait_messages},
        }

    def rebuild(self, db, sid, records):
        if not records:
            return
        row = records[0].entry.get("row")
        identity = agent_scope.read_pins(row).get("agent", {})
        if identity.get("request_id"):
            db.execute(
                "INSERT OR IGNORE INTO agent_launches VALUES (?,?,?,?)",
                (identity["owner"], identity["request_id"], identity["request_digest"], sid),
            )

    def launch(self, scope, params, principal, key, *, parent=None, ceiling=None, allowed_roots=None,
               writers=(), guard=None, preallocated_sid=None, agent_workspace=None):
        """Bind the launch key, its first turn, boards and lifecycle in the same commit."""
        digest = request_hash(params, principal=principal)
        flight = scope, key
        while True:
            with self._launch_lock:
                running = self._starting.get(flight)
                if running is None:
                    self._starting[flight] = threading.Event()
                    break
            running.wait()
        try:
            previous = self.runtime.store.query(
                "SELECT session,digest FROM agent_launches WHERE owner=? AND request_id=?",
                scope, key,
            )
            if previous:
                if previous[0]["digest"] != digest:
                    raise Refused("This launch id was used with different arguments.")
                sid = previous[0]["session"]
                if params.get("text") is None and not self.runtime.read_header(sid):
                    self.record_empty_agent(sid)
                return sid
            return self._start(
                scope, params, principal, key, digest, parent, ceiling, allowed_roots, writers, guard,
                preallocated_sid, agent_workspace,
            )
        finally:
            with self._launch_lock:
                self._starting.pop(flight).set()

    def _start(self, scope, params, principal, key, digest, parent, ceiling, allowed_roots,
               writers, guard, preallocated_sid, agent_workspace):
        runtime = self.runtime
        identity = agent_scope.commission(runtime.store, scope, params.get("contacts"))
        identity.update(request_id=key, request_digest=digest)
        if destination := params.get("workscheme_destination"):
            identity["workscheme_destination"] = destination
        boards = agent_scope.ids(params.get("boards"), "boards")
        fork, fork_seq = agent_scope.fork_source(runtime.store, scope, context_of(params))
        text = params.get("text")
        if text is not None:
            validate_text(params)
        if (schema := params.get("reply_schema")) is not None:
            if text is None:
                raise Refused("A reply_schema needs a first message.")
            try:
                replies.validate_schema(schema)
            except ValueError as exc:
                raise Refused(str(exc)) from None
        account = params.get("require_registration_id")
        if account is not None:
            if not isinstance(account, str) or not account.strip():
                raise Refused("An account selection requires a registration id.")
            inherited = runtime.runs_with(fork) if fork else {}
            model = params.get("model") or inherited.get("model") or runtime.model
            effort = params.get("effort") or inherited.get("thinking_effort") or runtime.config().get("thinking_effort")
            runtime.services["models"].require_certified_registration(model, effort, account)
        workspace = params.get("workspace")
        place = params.get("place", "inherit")
        if workspace is None and fork:
            workspace = runtime.store.session(fork)["workspace"]
        if workspace is not None and not isinstance(workspace, str):
            raise Refused("workspace must name a directory.")
        options = {name: params[name] for name in START_FIELDS if params.get(name) is not None}
        if "title" in options and (
            not isinstance(options["title"], str) or not options["title"].strip()
        ):
            raise Refused("An agent title must be nonempty text.")
        options.setdefault("mode", "workspace")
        options.setdefault("network", "on")
        options.setdefault("title", text or "Agent")
        options.setdefault("subagents", True)
        sid = preallocated_sid or new_id()
        dedicated = None
        if not workspace and place == "inherit" and allowed_roots is None:
            dedicated = agent_scope.dedicated_workspace(runtime.paths.home, sid)
            workspace = str(dedicated)
        source = params.get("source") or "mcp"

        def commit(db, created):
            if parent and runtime.is_stopping_tree(parent, db=db):
                raise Refused("This agent tree is stopping.")
            db.execute("INSERT INTO agent_launches VALUES (?,?,?,?)", (scope, key, digest, created))
            if boards:
                runtime.services["boards"].join(db, scope, created, boards)
            if text is not None:
                payload = {"text": text, "actor": principal.actor.to_dict(), "handled_as": "started"}
                if schema is not None:
                    payload["reply_schema"] = schema
                if account is not None:
                    payload["require_registration_id"] = account
                db.execute(
                    "INSERT INTO inbox (id,owner_key,session,kind,source,payload,status,created_at) "
                    "VALUES (?,?,?,'user',?,?,'queued',?)",
                    (f"launch:{created}", scope, created, source, json.dumps(payload), time.time()),
                )

        try:
            root, worktree = agent_scope.resolve_place(place, workspace, allowed_roots=allowed_roots)
            pins = {"agent": identity}
            if dedicated or agent_workspace:
                pins["agent_workspace"] = str(dedicated or agent_workspace)
            if ceiling:
                pins["ceiling"] = {"workspace": root, **ceiling}
            request = {
                **options, "source": source, "workspace": root,
                "fork_session_id": fork, "fork_seq": fork_seq,
                "id": f"launch:{sid}", "worktree": worktree,
                "timeout_seconds": params.get("turn_timeout_seconds"),
            }
            if ceiling and ceiling.get("writable_paths") is not None:
                request["writable_paths"] = ceiling["writable_paths"]
            created = runtime.start_session(
                request, principal=principal, preallocated_sid=sid,
                extra_row_fields={"parent": parent, "started_by": "zero" if parent else "user"},
                extra_pins_patch=pins, extra_row_writers=(commit, *writers), pre_commit_guard=guard,
            )
        except BaseException:
            if dedicated and runtime.store.session(sid) is None:
                with suppress(OSError):
                    dedicated.rmdir()
            raise
        if text is not None:
            runtime.wake(created)
        else:
            self.record_empty_agent(created)
        return created

    def record_empty_agent(self, sid):
        """An agent awaiting its first message also needs a durable identity."""
        runtime = self.runtime
        row = runtime.store.session(sid)
        header = runtime.header_row_for(sid, row)
        lock = runtime.session_lock(sid)
        lock.acquire()
        try:
            with runtime.state(sid).lock:
                log = runtime.log(sid, lock)
                if log.first_record() is None:
                    record = log.append(
                        "session", model=row["model"], mode=row["mode"], row=header,
                        settings={key: row[key] for key in ("model", "mode", "network", "workspace")},
                    )
                    runtime.store.update_session(sid, log_seq=record.seq)
        finally:
            lock.release()

    def send(self, scope, params, principal, key, *, queue=False):
        sid = scoped_target(self.runtime.store, scope, params)
        validate_text(params)
        changed = any(params.get(name) is not None for name in SEND_FIELDS)
        extra = {key: params[key] for key in ("reply_schema", "require_registration_id")
                 if params.get(key) is not None}
        ack = self.runtime.admit(Message(
            f"message:{scope}:{key}", params["text"], session=sid, source=params.get("source") or "mcp",
            reply_to=params.get("ask_id"), choice=params.get("choice"),
            when_busy="queue" if changed or queue else "steer",
            mode=params.get("mode"), network=params.get("network"), model=params.get("model"),
            thinking_effort=params.get("effort"), expected_seq=params.get("expected_seq"),
        ), extra=extra, principal=principal)
        if ack.get("status") == "seq_advanced":
            raise Refused(f"Agent changed. Current seq is {ack['current_seq']}.", code="seq_advanced")
        return sid

    def turn_receipt(self, scope, sid, turn):
        agent_scope.require(self.runtime.store, scope, [sid])
        row = self.runtime.store.inbox_row(turn, owner_key=scope)
        if row and row["status"] == "done" and json.loads(row["payload"]).get("withdrawn"):
            state = receipt(self.runtime, sid, scope)
            return {**state, "state": "stopped", "ask": None, "detail": "withdrawn",
                    "reply": {"answer": None, "data": None}}
        return receipt(self.runtime, sid, scope, turn=turn)

    def snapshot(self, scope, sid):
        agent_scope.require(self.runtime.store, scope, [sid])
        return receipt(self.runtime, sid, scope)

    def read(self, request, principal):
        scope = caller_scope(principal)
        sid = scoped_target(self.runtime.store, scope, request)
        advance = request.get("advance_cursor", True)
        if type(advance) is not bool:
            raise Refused("advance_cursor must be a boolean.")
        return {"ok": True, "receipt": receipt(
            self.runtime, sid, scope, advance_cursor=advance,
            since_seq=request.get("since_seq", 0), limit=page_size(request, 100),
        )}

    def list_agents(self, request, principal):
        runtime = self.runtime
        limit = page_size(request, 50)
        visible = agent_scope.visible(runtime.store, caller_scope(principal))
        workspace = request.get("workspace")
        state = request.get("state")
        agents = []
        for row in runtime.store.sessions():
            sid = row["id"]
            if row["archived"] or sid not in visible or "agent" not in agent_scope.read_pins(row):
                continue
            if workspace and Path(row["workspace"]).resolve() != Path(workspace).resolve():
                continue
            current = receipt(runtime, sid)
            if not state or state == current["state"]:
                agents.append({"title": row["title"], **{key: current[key] for key in (
                    "agent_id", "kind", "state", "workspace", "seq",
                )}})
            if len(agents) == limit:
                break
        return {"ok": True, "agents": agents}

    def stop(self, request, principal):
        return {"ok": True, "receipt": self.stop_agent(
            caller_scope(principal), request, principal, request["id"],
        )}

    def stop_agent(self, scope, request, principal, key):
        runtime = self.runtime
        sid = scoped_target(runtime.store, scope, request)
        owner = agent_scope.read_pins(runtime.store.session(sid)).get("agent", {}).get("owner")
        if scope and scope != owner:
            raise Refused("Only the starter or user can stop this agent.")
        close = request.get("close", False)
        force = request.get("discard_changes", False)
        if type(close) is not bool or type(force) is not bool or (force and not close):
            raise Refused("close and discard_changes are flags. Discarding requires close.")
        runtime.stop_turn(
            sid, f"stop:{scope}:{key}", request.get("source") or "mcp",
            principal=principal, stop_root_ask=True,
        )
        if close:
            pins = runtime.effective_pins(sid)
            owner = agent_scope.read_pins(runtime.store.session(sid))
            if pins.get("worktree") and not pins["worktree"]["cleaned"] and not owner.get("managed_worktree_shared"):
                runtime.services["worktrees"].cleanup_worktree_message(
                    {"session": sid, "force": force, "keep_branch": False if force else None},
                    principal=principal,
                )
            runtime.archive(sid)
        return receipt(runtime, sid, scope)

    def prepare_deferred_wait(self, name, request, principal):
        scope = caller_scope(principal)
        timeout = observations.duration(request.get("wait_seconds", 50))
        params = {k: v for k, v in request.items() if k not in (
            "message", "id", "token", "protocol", "wait_seconds", "relayed", "actor",
        )}
        if name == "agent/start":
            validate_text(params)
            targets = [self.launch(scope, params, principal, request["id"])]
        elif name == "agent/send":
            targets = [self.send(scope, params, principal, request["id"])]
        else:
            targets = agent_scope.ids(request.get("agent_ids"), "agent_ids")
            if not targets:
                raise Refused("agent_ids needs at least one agent.")
            agent_scope.require(self.runtime.store, scope, targets)
        return self.wait_for(
            scope, targets, timeout, request.get("until", "any_settled"), single=name != "agent/wait",
        )

    def wait_for(self, scope, targets, timeout, until, *, single=False):
        if until not in observations.UNTIL:
            raise Refused(f"until must be one of {', '.join(observations.UNTIL)}.")
        initial = observations.snapshot(self.runtime, targets)
        cursors = observations.cursors(initial)

        def finish(timed_out=False):
            values = [receipt(self.runtime, sid, scope) for sid in targets]
            return {"ok": True, "receipt": values[0]} if single else {
                "ok": True, "receipts": values, "timed_out": timed_out,
            }

        def evaluate():
            try:
                current = observations.snapshot(self.runtime, targets)
                if observations.ready(current, until, cursors):
                    return finish(), None
            except Refused as exc:
                return None, {"ok": False, "error": str(exc)}
            return None, None

        ready = observations.ready(initial, until, cursors)
        if ready or timeout == 0:
            return "reply", finish(not ready)
        return "park", tuple(targets), timeout, evaluate, partial(finish, True)

    def observe(self, name, request, principal):
        """Synchronous in-process callers use the same predicate and commit notifications."""
        return self.resolve(self.prepare_deferred_wait(name, request, principal))

    def resolve(self, observation):
        if observation[0] == "reply":
            return observation[1]
        _, targets, timeout, evaluate, expired = observation
        deadline = time.monotonic() + timeout
        changed = threading.Event()
        token = self.runtime.watcher_hub.add_wait_listener(
            lambda sids: changed.set() if not set(targets).isdisjoint(sids) else None,
        )
        try:
            while True:
                changed.clear()
                reply, error = evaluate()
                if reply or error:
                    return reply or error
                if not changed.wait(max(0, deadline - time.monotonic())):
                    return expired()
        finally:
            self.runtime.watcher_hub.remove_wait_listener(token)
