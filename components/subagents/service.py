"""Subagent lifecycles, scoped messages and durable turn receipts."""

import json
import time
import uuid
from collections import deque
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path

import confinement
from core import attribution, entries, replies, timeline
from server import agent_scope
from server.session_actions import check_execution, new_id, validate_policy_pins
from server.services import Refused, Service
from server.runtime import Message
from components.subagents import confinement as confine
from components.subagents import tool as subtools
from components.subagents.store import SCHEMA, WORKFLOW, SubagentStore
from components.usage.spend import (
    Use, forget_log, log_use_report, records_use,
)

# What message returns when a message went through
SENT = "Sent to agent"


class SessionSubagents:
    """What one session's tools and hooks get as `session_subagents`: the
    server's subagents, bound to the session."""

    def __init__(self, service, sid, session_of):
        self.service = service
        self.sid = sid
        # The session, a callable: a switch builds it again
        self.session_of = session_of
        self._depth = None

    def depth(self):
        """Its level below the session the user started; it never changes."""
        if self._depth is None:
            self._depth = self.service.depth(self.sid)
        return self._depth

    def max_depth(self):
        """How deep subagents go, from the session's limits as they stand."""
        limits = self.session_of().tool_context.get("limits")
        if limits is None:
            return self.service.max_depth()
        return limits["max_subagent_depth"]

    def enabled(self):
        """Whether subagents are enabled for this session."""
        session = self.session_of()
        explicit = session.tool_context.get("explicit_settings") or {}
        if "subagents" in explicit and explicit["subagents"] is not None:
            return bool(explicit["subagents"])
        limits = session.tool_context.get("limits")
        if limits is not None:
            return bool(limits["subagents"])
        return bool(self.service.runtime.setting("subagents"))

    def can_start(self):
        """Whether start_subagent is offered: at every level while subagents
        are enabled, so a fork's tools stay its parent's (and its cache whole);
        a call past an explicit depth cap is refused with the fact."""
        return self.enabled()

    def remaining_limits(self):
        return self.service.remaining_limits_for_child(
            self.sid, info=self.session_of().tool_context["turn_authority"],
        )

    def start(self, task, context, title, **options):
        if not self.enabled():
            return None, "Not started: subagents are disabled (subagents is false)."
        deepest = self.max_depth()
        if deepest > 0 and self.depth() >= deepest:
            levels = "level" if deepest == 1 else "levels"
            return None, (f"Not started: this session is at level "
                          f"{self.depth()}, and subagents go {deepest} "
                          f"{levels} below a session the user started.")
        return self.service.start(
            self.sid, self.session_of(), task, context, title, self.depth() + 1, **options,
        )

    def send(self, to, message, **options):
        return self.service.send(self.sid, to, message, **options)

    def tree(self):
        return self.service.tree(self.sid)

    def look(self, id):
        return self.service.look(self.sid, id)

    def stop(self, id):
        return self.service.stop(self.sid, id)

    def archive(self, id, **options):
        return self.service.archive(self.sid, id, **options)


class SubagentsService(Service):
    name = "subagents"
    schema = SCHEMA
    tables = ("subagents",)

    def __init__(self, clock=time.time):
        self.clock = clock
        self._rebuilt_subagents = False

    def attach(self, runtime):
        super().attach(runtime)
        self.store = SubagentStore(runtime.store)

    def begin(self):
        """Reconcile subagent depths from parent edges after any out-of-order rebuild."""
        if not self._rebuilt_subagents:
            return
        self._rebuilt_subagents = False
        rows = self.runtime.store.query("SELECT session, parent, depth FROM subagents")
        if not rows:
            return
        parent_by_sid = {row["session"]: row["parent"] for row in rows}
        depth_by_sid = {row["session"]: row["depth"] for row in rows}
        session_ids = {
            row["id"] for row in self.runtime.store.query("SELECT id FROM sessions")
        }
        updates = []
        for sid, recorded_depth in depth_by_sid.items():
            computed = 0
            curr = sid
            seen = set()
            while curr in parent_by_sid and curr not in seen:
                seen.add(curr)
                computed += 1
                curr = parent_by_sid[curr]
            if curr in session_ids:
                target_depth = computed
            else:
                target_depth = max(computed, recorded_depth)
            if target_depth > 0 and target_depth != recorded_depth:
                updates.append((target_depth, sid))
        if updates:
            def change(db):
                db.executemany(
                    "UPDATE subagents SET depth = ? WHERE session = ?",
                    updates,
                )

            self.runtime.store.write(change)

    def header_row_fields(self, sid, info=None):
        """Stamp durable subagent ancestry metadata into Turn 1's header `row`."""
        if info is not None and info.get("started_by") != "zero" and info.get("parent") is None:
            return {}
        row = self.store.subagent(sid)
        if row is None:
            return {}
        return {"subagent": _subagent_header_dict(row)}

    def rebuild(self, db, sid, records):
        """Rebuild the `subagents` ancestry row for `sid` from its log header."""
        if not records or not entries.has(records[0].entry, "header"):
            return
        header = records[0].entry
        header_row = header.get("row")
        row_map = header_row if isinstance(header_row, Mapping) else {}
        forked_from = header.get("forked_from")
        fork_map = forked_from if isinstance(forked_from, Mapping) else {}
        sub = row_map.get("subagent")
        sub_map = sub if isinstance(sub, Mapping) else None
        started_by = row_map.get("started_by") or fork_map.get("started_by")
        parent = None
        if sub_map is not None and isinstance(sub_map.get("parent"), str) and sub_map["parent"]:
            parent = sub_map["parent"]
        elif started_by == "zero" and row_map.get("source") in (None, "zero"):
            cand_parent = row_map.get("parent") or fork_map.get("session")
            if isinstance(cand_parent, str) and cand_parent:
                parent = cand_parent
        if not parent:
            return
        existing = db.execute(
            "SELECT session FROM subagents WHERE session = ?", (sid,),
        ).fetchone()
        if sub_map is None and existing is not None:
            # Preserve richer existing DB metadata for legacy headers lacking `"subagent"`.
            return
        header_ts = _iso_timestamp(records[0].time)
        if sub_map is not None:
            context = sub_map.get("context")
            if context not in ("fork", "fresh"):
                context = "fork" if fork_map else "fresh"
            raw_depth = sub_map.get("depth")
            depth = raw_depth if type(raw_depth) is int and raw_depth >= 1 else 1
            raw_seq = sub_map.get("started_from_seq")
            started_from_seq = raw_seq if type(raw_seq) is int else None
            raw_started_at = sub_map.get("started_at")
            started_at = (
                float(raw_started_at)
                if isinstance(raw_started_at, (int, float)) and not isinstance(raw_started_at, bool)
                else header_ts
            )
            raw_through = sub_map.get("started_through")
            started_through = raw_through if isinstance(raw_through, str) else None
        else:
            context = "fork" if fork_map else "fresh"
            depth = 1
            raw_seq = fork_map.get("seq")
            started_from_seq = raw_seq if type(raw_seq) is int else None
            started_at = header_ts
            started_through = None
        db.execute(
            "INSERT OR REPLACE INTO subagents "
            "(session, parent, context, depth, started_from_seq, "
            "started_at, started_through) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (sid, parent, context, depth, started_from_seq, started_at, started_through),
        )
        self._rebuilt_subagents = True

    def tracked_receipt_sessions(self):
        return {row["session"] for row in self.runtime.store.query("SELECT session FROM subagents")}

    def tracks_receipts(self, sid):
        return self.store.subagent(sid) is not None

    def session_built(self, sid, session):
        """Connect the session to the subagent tools and usage accounting."""
        authority = session.tool_context["turn_authority"]
        identity = agent_scope.read_pins(authority).get("agent")
        if identity:
            boards = self.runtime.services["boards"].memberships(agent_scope.agent(sid))
            session.tool_context.setdefault("environment_facts", {}).update({
                "agent_id": sid,
                "commissioned by": identity["owner"] or "user",
                "contacts": json.dumps(identity["contacts"]),
                "boards": json.dumps(boards, ensure_ascii=False),
            })
        session.tool_context["session_subagents"] = SessionSubagents(
            self, sid, lambda: session,
        )
        session.tool_context["stop_subtree_on_timeout"] = (
            lambda expected_control=None, detail=None: self.stop_subtree_for_timeout(
                sid, expected_control=expected_control, stop_detail=detail,
            )
        )
        use = session.tool_context.get("session_use")
        if use is not None:
            use.subagents = lambda: self.children_use(sid)
            if self.lifecycle_parent(session.header_fields["row"]) is not None:
                use.ancestor_budget_exceeded = lambda: self.ancestor_budget_exceeded(sid)

    def max_depth(self):
        """How deep subagents go, from the server's settings as they stand
        (config.toml read again when it changes), for a session without
        limits of its own: a change reaches every session, open ones too, at
        its next model call; 0 means unlimited depth (`subagents = false`
        disables spawning)."""
        return self.runtime.setting("max_subagent_depth")

    # The tree

    def depth(self, sid):
        extra = 0
        seen = set()
        while sid and sid not in seen:
            seen.add(sid)
            if row := self.store.subagent(sid):
                return extra + row["depth"]
            parent = self.parent_of(sid)
            if parent:
                extra += 1
            sid = parent
        return extra

    @staticmethod
    def lifecycle_parent(row):
        return row.get("parent") if row and row.get("started_by") == "zero" else None

    def parent_of(self, sid):
        """The lifecycle parent, while its own session still exists."""
        parent = self.lifecycle_parent(self.runtime.store.session(sid))
        return parent if parent and self.runtime.store.session(parent) else None

    def handoff_sessions(self):
        """Sessions made with just a task, including those made before fork ancestry was saved."""
        return {row["session"] for row in self.runtime.store.query(
            "SELECT session FROM subagents WHERE context = 'fresh'",
        )}

    def root(self, sid):
        """The session the user started at the top of this one's tree."""
        while True:
            parent = self.parent_of(sid)
            if parent is None:
                return sid
            sid = parent

    def parent_session(self, sid):
        return self.parent_of(sid)

    def descendants(self, sid):
        return [row["session"] for row in self.below(sid)]

    def below(self, sid):
        """Every subagent under the session, at any depth, via iterative BFS."""
        found = []
        visited = {sid}
        pending = deque([sid])
        while pending:
            current = pending.popleft()
            for row in self.store.children(current):
                child = row["session"]
                if child in visited:
                    continue
                if self.runtime.store.session(child) is None:
                    continue
                visited.add(child)
                found.append(row)
                pending.append(child)
        return found

    @staticmethod
    def _pins_from_row(info):
        if info is None:
            return {}
        raw = info.get("pins")
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except ValueError:
                return {}
        return confine.parse_pins(raw)

    def _session_pins(self, sid):
        return self._pins_from_row(self.runtime.store.session(sid))

    def _active_turn_limits(self, sid):
        """Return `(has_active_harness, budget_weighted_tokens, timeout_seconds, rem_fn)` for `sid`."""
        curr_state = self.runtime.states.get(sid)
        curr_harness = curr_state.harness if curr_state is not None else None
        if curr_harness is None:
            return False, None, None, None
        ctx = curr_harness.tool_context
        has_budget = "active_budget_weighted_tokens" in ctx
        has_timeout = "active_timeout_seconds" in ctx
        if not has_budget and not has_timeout:
            return False, None, None, None
        return (
            True,
            ctx.get("active_budget_weighted_tokens"),
            ctx.get("active_timeout_seconds"),
            ctx.get("remaining_timeout_seconds"),
        )

    def ancestor_budget_exceeded(self, sid):
        """Return a reason string if any ancestor of `sid` exhausted its budget."""
        curr = self.parent_of(sid)
        seen = {sid}
        while curr and curr not in seen:
            seen.add(curr)
            has_active, active_budget, _, _ = self._active_turn_limits(curr)
            if has_active:
                budget = active_budget
            else:
                budget = self._session_pins(curr).get("budget_weighted_tokens")
            if budget is not None:
                spent = self.subtree_use(curr).weighted_tokens
                if spent >= budget:
                    return (
                        f"Ancestor session {curr} reached weighted-token budget "
                        f"({round(spent):,} / {budget:,} weighted tokens)."
                    )
            curr = self.parent_of(curr)
        return None

    def remaining_limits_for_child(self, sid, *, info=None):
        """Minimum remaining (budget_weighted_tokens, timeout_seconds) across `sid` and ancestors."""
        remaining_budget = None
        remaining_timeout = None
        curr = sid
        seen = set()
        while curr and curr not in seen:
            seen.add(curr)
            curr_info = (
                info
                if curr == sid and info is not None
                else self.runtime.store.session(curr)
            )
            has_active, active_budget, active_timeout, reader = self._active_turn_limits(curr)
            if has_active:
                budget = active_budget
                timeout = active_timeout
            else:
                pins = self._pins_from_row(curr_info)
                budget = pins.get("budget_weighted_tokens")
                timeout = pins.get("timeout_seconds")
            if budget is not None:
                left_budget = int(budget - self.subtree_use(curr).weighted_tokens)
                remaining_budget = (
                    left_budget
                    if remaining_budget is None
                    else min(remaining_budget, left_budget)
                )
            if timeout is not None:
                left_timeout = None
                if callable(reader):
                    live_remaining = reader()
                    if live_remaining is not None:
                        left_timeout = float(live_remaining)
                if left_timeout is None:
                    used = 0.0
                    records = self.runtime.read_log(curr).unfinished_turn()
                    if records:
                        secs, waited = timeline.turn_times(records)
                        used = max(secs - waited, 0.0)
                    left_timeout = float(timeout) - used
                remaining_timeout = (
                    left_timeout
                    if remaining_timeout is None
                    else min(remaining_timeout, left_timeout)
                )
            if curr_info is not None and curr_info.get("parent") is None:
                break
            curr = self.parent_of(curr)
        return remaining_budget, remaining_timeout

    def stop_subtree_for_timeout(self, sid, *, expected_control=None, stop_detail=None):
        """Atomically stop descendant subagents and jobs when `sid`'s turn times out."""
        return self.runtime.stop_descendants_for_timeout(
            sid,
            expected_control=expected_control,
            stop_detail=stop_detail,
            settle_timeout_seconds=5.0,
        )

    def members(self, sid):
        """The agent, its contacts and agents explicitly commissioned by it."""
        visible = agent_scope.visible(self.runtime.store, agent_scope.agent(sid))
        return [sid, *sorted(visible - {sid})]

    def path(self, sid):
        return self.runtime.paths.sessions / f"{sid}.jsonl"

    def session_deleted(self, sid):
        """Its log's reader of what it used, let go of."""
        forget_log(self.path(sid))

    def _is_established_member(self, sid):
        info = self.runtime.store.session(sid)
        if info is None:
            return False
        if info["log_seq"] > 0 or info["state"] != "idle":
            return True
        if json.loads(info.get("forked_from") or "null"):
            return True
        return bool(self.runtime.store.query(
            "SELECT 1 FROM inbox WHERE session = ? AND status != 'queued' LIMIT 1",
            sid,
        ))

    def subtree_use_report(self, sid, *, own_records=None, until=None, closing_agent_seconds=None):
        """Verified subtree usage and whether any established member log was missing or damaged."""
        use = Use()
        incomplete = False
        if own_records is not None:
            use = records_use(own_records, closing_agent_seconds=closing_agent_seconds)
            members = tuple(self.runtime.descendant_sessions(sid))
        else:
            members = (sid, *self.runtime.descendant_sessions(sid))
        for member in members:
            try:
                part, missing, damaged = log_use_report(self.path(member), until=until)
                use = use + part
                if damaged or (missing and self._is_established_member(member)):
                    incomplete = True
            except (OSError, ValueError, TypeError, KeyError, RecursionError):
                incomplete = True
        return use, incomplete

    def subtree_use(self, sid):
        """The use of the session and every subagent under it."""
        use, _ = self.subtree_use_report(sid)
        return use

    def children_use(self, sid):
        """Charge the whole subtree of each direct delegation, including scripts."""
        children = self.runtime.store.query(
            "SELECT id, title FROM sessions WHERE parent=? AND started_by='zero' ORDER BY created_at, id",
            sid,
        )
        return [
            {"id": row["id"], "title": row["title"], "state": self.state(row["id"])[0],
             "use": self.subtree_use(row["id"])}
            for row in children
        ]

    def busy(self, sid):
        """Whether the session is at work: a turn running, a message waiting
        to start one, or a question waiting for the user."""
        row = self.runtime.store.session(sid)
        return (row["state"] in ("running", "waiting")
                or self.runtime.store.open_ask(sid) is not None
                or self.runtime.turn_busy(sid))

    def state(self, sid):
        """(its state, its last turn's outcome or None)."""
        row = self.runtime.store.session(sid)
        if ask := self.runtime.store.open_ask(sid):
            if ask.get("kind") == "observation":
                return "running", None
            return "waiting for the user's answer", None
        if row["state"] == "running" or self.runtime.turn_busy(sid):
            return "running", None
        end = last_end(self.runtime.read_branch(sid))
        outcome = end.entry.get("outcome") if end else None
        return ("failed" if row["state"] == "failed" else "idle"), outcome

    def entry(self, info, this):
        """Read the same run summary as the session list, without probing Git."""
        sid = info["id"]
        state, outcome = self.state(sid)
        return {
            "id": sid, "title": info["title"], "this": sid == this,
            "depth": self.depth(sid), "archived": bool(info["archived"]),
            "started_by": info["started_by"],
            "by_workflow": by_workflow(self.store.subagent(sid)),
            "state": state, "outcome": outcome,
            "use": self.subtree_use(sid),
        }

    def tree(self, sid):
        rows = self.runtime.session_rows_for(self.members(sid))
        tree = [self.entry(info, sid) for member, info in rows.items()
                if info and (member == sid or not info["archived"])]
        return tree

    def look(self, sid, id):
        if id not in self.members(sid):
            return f"Agent {id!r} is outside the available contacts."
        info = self.runtime.session_rows_for([id])[id]
        if not info:
            return f"Agent {id!r} no longer exists."
        found = self.entry(info, sid)
        receipt = self.runtime.services["agents"].snapshot(agent_scope.agent(sid), id, advance_cursor=False)
        for key in ("workspace", "worktree", "git_state", "git_state_error", "reply", "ask"):
            if key in receipt:
                found[key] = receipt[key]
        found["ended"] = found["outcome"] is not None
        found["answer"] = receipt["reply"]["answer"]
        return found

    # What a subagent does

    def start(self, sid, session, task, context, title, depth, *, mode=None, network=None,
              writable_paths=None, model=None, effort=None,
              budget_weighted_tokens=None, turn_timeout_seconds=None, frame="", place="inherit",
              tools=None, skills=None, boards=None, contacts=None, reply_schema=None):
        """A subagent of session `sid`: its session, its row and its task's
        notice; (its id, None), or (None, why it wasn't started)."""
        info = self.runtime.store.session(sid)
        if info is None:
            return None, f"Not started: no session {sid!r}."
        # The current row supplies lifecycle and model defaults only.
        info = {**info, **session.tool_context["turn_authority"]}
        settings_map = session.settings or {}
        parent_pins = self._pins_from_row(info)
        parent_mode = settings_map.get("mode") or info["mode"]
        parent_network = settings_map.get("network") or info["network"]
        sandbox = session.tool_context.get("sandbox")
        sandbox_workspace = getattr(sandbox, "workspace", None)
        candidate_workspace = (
            str(Path(sandbox_workspace).resolve())
            if sandbox_workspace is not None
            else (
                str(Path(settings_map["workspace"]).resolve())
                if settings_map.get("workspace")
                else None
            )
        )
        if candidate_workspace is not None:
            if not Path(candidate_workspace).is_dir():
                return (
                    None,
                    f"Not started: active workspace {candidate_workspace} is no longer available.",
                )
            active_workspace = candidate_workspace
        else:
            active_workspace = info["workspace"]
        try:
            effective_mode = confine.intersect_mode(parent_mode, mode)
            effective_network = confine.intersect_network(parent_network, network)
            # Refuse an impossible child before preparing its model, checkout or task.
            check_execution(None, mode=effective_mode, network=effective_network)
            parent_writable = parent_pins.get("writable_paths")
            parent_worktree = parent_pins.get("managed_worktree")
            allowed_worktree = (
                parent_worktree.get("path")
                if isinstance(parent_worktree, dict)
                else None
            )
            if parent_writable is None and writable_paths is None:
                effective_writable = None
            else:
                effective_writable = confine.intersect_writable_paths(
                    parent_writable,
                    writable_paths,
                    parent_workspace=active_workspace,
                    parent_mode=parent_mode,
                    effective_mode=effective_mode,
                    workspace=active_workspace,
                    extra_forbidden=self.runtime.forbidden_writable_roots(effective_mode, info.get("confinement")),
                    allowed_worktree=allowed_worktree,
                )
            parent_budget, parent_timeout = self.remaining_limits_for_child(
                sid, info=info,
            )
            effective_budget = confine.intersect_budget_weighted_tokens(
                parent_budget, budget_weighted_tokens,
            )
            effective_timeout = confine.intersect_timeout_seconds(
                parent_timeout, turn_timeout_seconds,
            )
        except (ValueError, Refused) as error:
            return None, f"Not started: {error}"
        if effective_budget is not None and effective_budget <= 0:
            return None, "Not started: parent weighted-token budget is exhausted."
        if effective_timeout is not None and effective_timeout <= 0:
            return None, "Not started: parent timeout is exhausted."
        effective_confinement = info.get("confinement")
        if effective_confinement == "workspace-only" and effective_mode == "readOnly":
            effective_confinement = "read-only"
        parent_ceiling = parent_pins.get("ceiling") or {}
        parent_ceiling_ws = parent_ceiling.get("workspace")
        if parent_ceiling_ws:
            allowed_parent = Path(parent_ceiling_ws).resolve()
            active_path = Path(active_workspace).resolve()
            if active_path == allowed_parent or active_path.is_relative_to(allowed_parent):
                ceiling_workspace = active_workspace
            else:
                ceiling_workspace = parent_ceiling_ws
        else:
            ceiling_workspace = active_workspace
        ceiling = {
            "mode": effective_mode,
            "network": effective_network,
            "workspace": ceiling_workspace,
        }
        if effective_confinement is not None:
            ceiling["confinement"] = effective_confinement
        if effective_writable is not None:
            ceiling["writable_paths"] = list(effective_writable)
        if effective_budget is not None:
            ceiling["budget_weighted_tokens"] = effective_budget
        if effective_timeout is not None:
            ceiling["timeout_seconds"] = effective_timeout
        child_pins = {"ceiling": ceiling}
        if parent_pins.get("agent_workspace"):
            child_pins["agent_workspace"] = parent_pins["agent_workspace"]
        if isinstance(parent_worktree, dict):
            child_pins["managed_worktree"] = dict(parent_worktree)
        explicit = session.tool_context.get("explicit_settings")
        if effective_writable is not None:
            child_pins["writable_paths"] = list(effective_writable)
        if effective_budget is not None:
            child_pins["budget_weighted_tokens"] = effective_budget
        if effective_timeout is not None:
            child_pins["timeout_seconds"] = effective_timeout
        if isinstance(explicit, dict) and "subagent_model" in explicit:
            configured_model = explicit["subagent_model"]
        elif isinstance(explicit, dict):
            configured_model = self.runtime.setting("subagent_model")
        else:
            configured_model = settings_map.get("subagent_model")
            if configured_model is None and "subagent_model" not in settings_map:
                configured_model = self.runtime.setting("subagent_model")
        effective_model = model if model is not None else configured_model or info["model"]
        if isinstance(explicit, dict) and "subagent_effort" in explicit:
            configured_effort = explicit["subagent_effort"]
        elif isinstance(explicit, dict):
            configured_effort = self.runtime.setting("subagent_effort")
        else:
            configured_effort = settings_map.get("subagent_effort")
            if configured_effort is None and "subagent_effort" not in settings_map:
                configured_effort = self.runtime.setting("subagent_effort")
        if effort is not None:
            effective_effort = effort
        elif configured_effort is not None:
            effective_effort = configured_effort
        else:
            effective_effort = ...
        inherited_switches = {
            key: settings_map[key]
            for key in ("subagents", "subagent_model", "subagent_effort")
            if key in settings_map and settings_map[key] != self.runtime.setting(key)
        }
        if isinstance(explicit, dict):
            child_switch_pins = {
                key: explicit[key]
                for key in ("subagents", "subagent_model", "subagent_effort")
                if key in explicit
            }
            if child_switch_pins:
                child_pins["switches"] = child_switch_pins
        owner = agent_scope.agent(sid)
        runtime = self.runtime
        reserved = None
        rollbacks = ()
        committed = False
        try:
            child_pins["agent"] = agent_scope.commission(runtime.store, owner, contacts)
            fork, fork_seq = agent_scope.fork_source(runtime.store, owner, context)
            if reply_schema is not None:
                replies.validate_schema(reply_schema)
            if model is not None or effort is not None:
                runtime.validate_model_selection(
                    effective_model, effective_effort if effective_effort is not ... else None,
                )
                child_pins["model_pin"] = effective_model
                if effort is not None:
                    child_pins["effort_pin"] = effort
            options = {"frame": frame, "tools": tools}
            if skills is not None:
                options["skills"] = skills
            child_pins.update(validate_policy_pins(options, workspace=active_workspace, runtime=runtime))
            if parent_pins.get("tools") is not None:
                permitted = parent_pins["tools"]
                child_pins["tools"] = [name for name in permitted if tools is None or name in tools]
            board_ids = agent_scope.ids(boards, "boards")
            if board_ids and "boards" not in runtime.services:
                raise Refused("Boards are unavailable.")
            child_id = None
            folder = Path(active_workspace)
            if folder == folder.parent and place == "inherit":
                child_id = new_id()
                reserved = agent_scope.dedicated_workspace(runtime.paths.home, child_id)
                active_workspace = str(reserved)
                child_pins["ceiling"]["workspace"] = active_workspace
                child_pins["agent_workspace"] = active_workspace
            roots = [active_workspace]
            if effective_mode == "readOnly" and isinstance(place, str) and Path(place).is_absolute():
                descendants = runtime.store.read(lambda db: agent_scope.branch(db, sid))
                roots.extend(item["path"] for item in runtime.services["worktrees"].owned_checkouts(descendants))
            selected, worktree = agent_scope.resolve_place(place, active_workspace, allowed_roots=roots)
            if worktree and effective_confinement:
                raise Refused("An offline agent uses the existing checkout.")
            workspace, patch, writers, after, rollbacks, _ = runtime.prepare_workspace(
                selected, {"worktree": worktree},
            )
            if worktree:
                child_pins = agent_scope.translate_bounds(child_pins, selected, workspace)
            elif not Path(selected).is_relative_to(Path(active_workspace).resolve()):
                if not patch.get("managed_worktree_shared"):
                    raise Refused("The review checkout is no longer available.")
                child_pins["ceiling"]["workspace"] = workspace
            child_pins = confinement.merge_pins(child_pins, patch)
            row = {
                "parent": sid, "context": "fork" if fork else "fresh", "depth": depth,
                "started_from_seq": session.log.last_seq,
            }
            child, why = self.create(
                title, task, row, mode=effective_mode, network=effective_network, model=effective_model,
                workspace=workspace, thinking_effort=effective_effort, confinement=effective_confinement,
                pins=child_pins, switches=inherited_switches, parent_log=session.log,
                parent_row=info, reply_schema=reply_schema, fork=fork, fork_seq=fork_seq,
                writers=writers, board_ids=board_ids, child_id=child_id,
            )
            if child:
                committed = True
                for publish in after:
                    publish(child, runtime.store.session(child))
                runtime.wake(child)
            return child, why
        except (OSError, Refused, ValueError) as error:
            return None, f"Not started: {error}"
        finally:
            if not committed:
                for undo in reversed(rollbacks):
                    undo()
                if reserved is not None:
                    reserved.rmdir()

    def create(self, title, task, row, *, mode=None, network=None, model=None,
               workspace=None, thinking_effort=..., confinement=..., pins=None,
               switches=None, parent_log=None, parent_row=None, reply_schema=None,
               fork=None, fork_seq=None, writers=(), board_ids=(), child_id=None):
        """Create a child session, and the task in one transaction,
        serialized against ancestor tree stops."""
        sid = row["parent"]
        subagent_row = (
            dict(row)
            if row.get("started_at") is not None
            else {**row, "started_at": self.clock()}
        )

        def rows_beside(db, child, *, parent):
            payload = {
                "text": subtools.PROMPTS.text("task", parent=sid, task=task), "sender_session": sid,
            }
            if reply_schema is not None:
                payload["reply_schema"] = reply_schema
            self.store.add(db, {**subagent_row, "session": child},
                           (f"subagent-task:{child}", child, subtools.ACROSS, payload))
            for writer in writers:
                writer(db, child)
            if board_ids:
                self.runtime.services["boards"].join(db, agent_scope.agent(sid), child, board_ids)

        with self.runtime.tree_stop_gate.shared():
            if self.runtime.is_stopping_tree_locked(sid):
                return None, "Not started: this session tree is stopping."
            try:
                if subagent_row["context"] == "fork":
                    child = self.runtime.fork_finished(
                        fork, title, "zero", rows_beside, fork_seq=fork_seq,
                        lifecycle_parent=sid, preallocated_sid=child_id,
                        mode=mode, network=network, model=model,
                        workspace=workspace,
                        thinking_effort=thinking_effort,
                        confinement=confinement, pins=pins, switches=switches,
                        parent_row=parent_row if sid == fork else None,
                        extra_header_fields={
                            "subagent": _subagent_header_dict(subagent_row),
                            **({"worktree_owner": True} if pins.get("managed_worktree")
                               and not pins.get("managed_worktree_shared") else {}),
                        },
                    )
                else:
                    child = self.runtime.new_child(
                        sid, title, "zero", rows_beside,
                        mode=mode, network=network, model=model,
                        workspace=workspace,
                        thinking_effort=thinking_effort,
                        confinement=confinement, pins=pins, switches=switches,
                        parent_log=parent_log,
                        parent_row=parent_row, preallocated_sid=child_id,
                    )
            except Refused as error:
                return None, f"Not started: {error}."
        return child, None

    def send(self, sid, to, message, **options):
        try:
            targets = self.deliver(sid, to, message, **options)
        except Refused as error:
            return f"Not sent: {error}"
        return f"{SENT} {', '.join(targets)}."

    def deliver(self, sid, to, message, *, ask_id=None, choice=None, idempotency_key=None,
                reply_schema=None, interrupt=False, mode=None, network=None, model=None, effort=None):
        """Validate the whole recipient set and enqueue in one transaction."""
        runtime = self.runtime
        store = runtime.store
        if not isinstance(message, str) or not message.strip():
            raise Refused("message is empty.")
        targets = agent_scope.ids([to] if isinstance(to, str) else to, "to")
        if not targets or sid in targets:
            raise Refused("A message needs other agents as recipients.")
        if choice is not None and not ask_id:
            raise Refused("A choice requires an ask_id.")
        scope = agent_scope.agent(sid)
        marker = f"message:{sid}:{idempotency_key or uuid.uuid4()}"
        overrides = {k: v for k, v in (
            ("mode", mode), ("network", network), ("model", model), ("thinking_effort", effort),
        ) if v is not None}
        if overrides or interrupt or reply_schema is not None:
            if ask_id is not None or len(targets) != 1 or self.parent_of(targets[0]) != sid:
                raise Refused("Turn options address one direct subagent on a new turn.")
            target, = targets
            if interrupt and store.inbox_row(marker) is None:
                # Validate before interrupting. Admission checks again under the destination lock.
                if reply_schema is not None:
                    try:
                        replies.validate_schema(reply_schema)
                    except ValueError as error:
                        raise Refused(str(error)) from None
                if overrides:
                    _, validate = runtime.prepare_continuation_updates(target, overrides, {})
                    if validate:
                        validate()
                runtime.check_refuse_admit(target)
                stopped = runtime.stop_turn(target, "stop:" + marker, f"session {sid}", stop_root_ask=True)
                if not stopped.get("settled", True):
                    raise Refused("The previous turn is still stopping.")
            extra = {"sender_session": sid, "interrupt": interrupt}
            if reply_schema is not None:
                extra["reply_schema"] = reply_schema
            runtime.admit(Message(
                id=marker, session=target, source=subtools.ACROSS, text=message,
                when_busy="queue", **overrides,
            ), extra=extra)
            return targets
        if ask_id is not None:
            agent_scope.require(store, scope, targets)
        else:
            allowed = agent_scope.visible(store, scope)
            if not allowed.issuperset(targets):
                # Reciprocal delivery grants no access to timelines, forks, or questions.
                allowed.update(self.runtime.services["boards"].peers(scope))
                allowed.update(row["sender"] for row in store.query(
                    "SELECT id AS sender FROM sessions s WHERE EXISTS "
                    "(SELECT 1 FROM json_each(s.pins,'$.agent.contacts') WHERE value=?) "
                    "UNION SELECT json_extract(payload,'$.sender_session') FROM inbox "
                    "WHERE session=? AND kind=? AND id GLOB 'message:*'", sid, sid, subtools.ACROSS,
                ))
            for target in targets:
                if target not in allowed:
                    raise Refused(f"Agent {target!r} is outside the available contacts.")
        with runtime.tree_stop_gate.shared():
            if any(runtime.is_stopping_tree(target) for target in [sid, *targets]):
                raise Refused("This agent tree is stopping.")
            if ask_id is not None:
                if len(targets) != 1:
                    raise Refused("An answer has one recipient.")
                target, = targets
                ask = store.open_ask(target)
                if not store.inbox_row(marker) and (
                    not ask or ask.get("kind") != "question" or ask["id"] != ask_id
                    or ask.get("requires_user")
                ):
                    raise Refused("No matching agent question.")
                runtime.admit(Message(
                    id=marker, session=target, source=subtools.ACROSS, text=message,
                    reply_to=ask_id, choice=choice,
                ), extra={"reply_kind": "question", "sender_session": sid})
            else:
                for target in targets:
                    if why := runtime.refuse_admit_reason(target):
                        raise Refused(why)
                row = self.store.subagent(sid)
                text = subtools.PROMPTS.text("incoming_message", id=sid, text=message)

                def deliver(db):
                    for index, target in enumerate(targets):
                        msg_id = marker if not index else f"{marker}:{index}"
                        payload = {"sender_session": sid, "text": text, "recipients": targets}
                        if row and row["parent"] == target:
                            payload["started_from_seq"] = row["started_from_seq"]
                        old = store.inbox_row(msg_id)
                        if old is not None:
                            saved = json.loads(old["payload"])
                            if any(saved.get(k) != payload[k] for k in ("text", "recipients")):
                                raise Refused("Message id already used with a different request.")
                            continue
                        store.queue_notice(db, msg_id, target, subtools.ACROSS, payload)
                store.write(deliver)
        if ask_id is None:
            for target in targets:
                runtime.wake(target)
        return targets

    def stop(self, sid, id):
        """Stop the running turn of a subagent below this session and its entire subtree."""
        if id == sid or id not in self.runtime.store.read(lambda db: agent_scope.branch(db, sid)):
            return f"Not stopped: {id} isn't a subagent below this session."
        found = self.runtime.stop_turn(id, f"stop:{uuid.uuid4()}", f"session {sid}", stop_root_ask=True)
        if not found["stopped"]:
            return f"{id} had no turn running."
        count = len(found.get("stopped_descendants") or ())
        if found.get("settled", True):
            if count == 0:
                return f"Stopped {id}'s turn; the subtree has settled."
            return (
                f"Stopped {id}'s turn and {count} descendant subagent(s); "
                "the subtree has settled."
            )
        return (
            f"Signalled {id} and {count} descendant subagent(s) to stop; "
            "some work is still settling."
        )

    def archive(self, sid, target, *, cleanup=False, force=False):
        def retire(db):
            if target == sid or target not in agent_scope.branch(db, sid):
                raise Refused(f"{target} is outside your descendants.")
            return self.runtime.archive(target, branch=True)

        try:
            if cleanup:
                if target == sid or target not in self.descendants(sid):
                    raise Refused("Only a descendant's own worktree can be cleaned.")
                self.runtime.services["worktrees"].cleanup_worktree_message({
                    "session": target, "force": force, "keep_branch": True,
                })
            count = self.runtime.store.write(retire)
        except Refused as error:
            return f"Not archived: {error}"
        return f"Archived {target} and {count - 1} descendants."

    def needs_turn_end_fields(self, sid, *, info=None):
        if info is not None and info.get("parent") is None:
            return False
        row = self.store.subagent(sid)
        return row is not None and not by_workflow(row)

    def prepare_turn_end_fields(self, sid, records, end_fields, *, info=None):
        if "terminal_notice" in end_fields:
            return None
        if info is not None and info.get("parent") is None:
            return None
        row = self.store.subagent(sid)
        if row is None or by_workflow(row):
            return None
        parent = row["parent"]
        if self.runtime.is_stopping_tree(parent):
            return lambda _db: {"terminal_notice": {"action": "suppress"}}
        recorded_at = end_fields.get("time")
        use, incomplete = self.subtree_use_report(
            sid,
            own_records=records,
            until=recorded_at,
            closing_agent_seconds=end_fields.get("agent_seconds") or 0.0,
        )
        use_data = {
            "seconds": use.seconds,
            "weighted_tokens": use.weighted_tokens,
            "prompt_tokens": use.prompt_tokens,
            "cached_tokens": use.cached_tokens,
            "completion_tokens": use.completion_tokens,
            "dollars": use.dollars,
        }
        fallback_title = info["title"] if info is not None and "title" in info else ""

        def finalize(db):
            row_title = db.execute(
                "SELECT title FROM sessions WHERE id = ?", (sid,),
            ).fetchone()
            title = row_title["title"] if row_title is not None else fallback_title
            return {
                "terminal_notice": {
                    "action": "send",
                    "title": title,
                    "use": use_data,
                    "incomplete": bool(incomplete),
                }
            }

        return finalize

    def prepare_receipt(
        self, sid, records, receipt, *, info=None, use_records=None, has_queued_followup=False,
    ):
        if info is not None and info.get("parent") is None:
            return None
        row = self.store.subagent(sid)
        if row is not None and not by_workflow(row):
            return self.terminal_notice(
                sid, row, records, receipt, info=info,
                use_records=use_records, has_queued_followup=has_queued_followup,
            )
        return None

    def terminal_notice(
        self, sid, row, records, end, *, info=None, use_records=None, has_queued_followup=False,
    ):
        parent = row["parent"]
        answered = end.entry.get("outcome") == "answered"
        fields = end.entry.fields or {}
        answer = timeline.terminal_answer(records, end)
        if answered and answer is None:
            return None
        has_persisted = "terminal_notice" in fields
        if has_persisted:
            persisted = timeline.validate_terminal_notice(entries.thaw(end.entry.get("terminal_notice")))
            if persisted["action"] == "suppress":
                return None
            title = persisted["title"]
            use = Use(**persisted["use"])
            incomplete = persisted["incomplete"]
        else:
            if info is None or "title" not in info:
                info = self.runtime.store.session(sid)
            if info is None:
                return None
            title = info["title"]
            own_records = use_records if use_records is not None else records
            use, incomplete = self.subtree_use_report(sid, own_records=own_records, until=end.time)
        found = {**row, "title": title}
        payload = {"sender_session": sid, "completed_session": sid,
                   "started_from_seq": row["started_from_seq"], "text": (
            subtools.answer_text(found, use, answer, incomplete=incomplete) if answered else
            subtools.report_text(found, end.entry.get("outcome"), use, end.entry.get("detail"), incomplete=incomplete)
        )}
        msg_id = f"subagent:{sid}:{end.entry.id}"
        store = self.runtime.store
        wake_targets = []

        def deliver(db):
            if self.runtime.is_stopping_tree(parent, db=db):
                return
            if db.execute("SELECT 1 FROM sessions WHERE id = ?", (parent,)).fetchone() is not None:
                store.queue_notice(db, msg_id, parent, subtools.UP, payload)
                wake_targets.append(parent)

        deliver.wake_targets = wake_targets
        deliver.already_settled = lambda st: (
            st.session(parent) is None
            or bool(st.query("SELECT 1 FROM inbox WHERE id = ? LIMIT 1", msg_id))
        )
        return deliver

    def turn_ended(self, sid, outcome, *, records=None, receipt=None, info=None, prepared=...):
        """Publish a durable turn receipt or route a parked question to its owner."""
        if info is not None and info.get("parent") is None:
            return
        if outcome != "waiting":
            if prepared is not ...:
                if prepared is not None:
                    for target in getattr(prepared, "wake_targets", ()):
                        with self.runtime.tree_stop_gate.shared():
                            if self.runtime.is_stopping_tree_locked(target):
                                continue
                        self.runtime.wake(target)
                return
            if receipt is not None:
                row = self.store.subagent(sid)
                if (row is not None and not by_workflow(row)
                        and self.runtime.store.session(row["parent"]) is not None):
                    with self.runtime.tree_stop_gate.shared():
                        if self.runtime.is_stopping_tree_locked(row["parent"]):
                            return
                    self.runtime.wake(row["parent"])
            return
        row = self.store.subagent(sid)
        if row is None or self.runtime.store.session(row["parent"]) is None:
            return

        info = self.runtime.store.session(sid)
        payload = {"sender_session": sid}
        pending = self.runtime.read_log(sid).unfinished_turn()
        parked = timeline.parked_ask(pending, current_turn=True)
        if parked is None:
            return
        ask = parked.entry
        key, to = ask.id, self.root(sid)
        if ask.get("kind") == "question":
            to = row["parent"]
            labels = entries.thaw(ask.get("choice_labels", {}))
            payload["text"] = subtools.PROMPTS.text(
                "question", ask_id=key, id=sid, question=ask.get("command"),
                choices=json.dumps(labels),
            )
        else:
            payload["text"] = subtools.PROMPTS.text("waiting",
                id=sid, title=info["title"], parent=row["parent"],
                why=ask.get("why"))
        if to == row["parent"]:
            payload["started_from_seq"] = row["started_from_seq"]
        queued = False
        with self.runtime.tree_stop_gate.shared():
            if (self.runtime.is_stopping_tree(sid)
                    or self.runtime.is_stopping_tree(to)):
                return
            if self.runtime.refuse_admit_reason(to) is not None:
                return
            self.store.notice(f"subagent:{sid}:{key}", to, subtools.UP, payload)
            queued = True
        if queued:
            self.runtime.wake(to)

    # The server's

    def settled(self, sid):
        """The subagents under the session still at work: a turn running, a
        message waiting to start one, or a question waiting for the user."""
        return {"subagents": [row["session"] for row in self.below(sid)
                              if self.busy(row["session"])]}

    def refuse_delete(self, sid):
        if self.settled(sid)["subagents"]:
            return ("a subagent under this session is at work; stop it, or "
                    "delete the session once it is at rest")
        return None


def _iso_timestamp(iso):
    if not iso:
        return 0.0
    try:
        return datetime.fromisoformat(iso).timestamp()
    except ValueError:
        return 0.0


def _subagent_header_dict(row):
    """Serializable subagent ancestry metadata stamped into log headers."""
    return {
        "parent": row["parent"],
        "context": row["context"],
        "depth": row["depth"],
        "started_from_seq": row.get("started_from_seq"),
        "started_at": row.get("started_at"),
        "started_through": row.get("started_through"),
    }


def by_workflow(row):
    """Whether a subagent's row is one a workflow started."""
    return bool(row) and row.get("started_through") == WORKFLOW


def last_end(records):
    """The session's own last turn_end, or None: a fork's copied turns are
    its parent's."""
    start = attribution.copied_through(records[0] if records else None)
    return next((r for r in reversed(records)
                 if entries.has(r.entry, "turn_end") and r.seq > start), None)
