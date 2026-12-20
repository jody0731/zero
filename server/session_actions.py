"""Session handling: the list and what the user does to a session.

The runtime (runtime.py) runs turns; this is the rest of what a client asks
of a session: the list (with its open ask's question, its news and what the
services add, server/services.py), its history, `set` (what its next turn runs
with, logged then as a switch note), its title, archive, seen and last (which
session a bare `zero` opens), delete, to the trash, and the conversation's
tree: a rewind to before one of the user's messages, and a fork into a new
session. A service of the runtime's own class, over its store, locks and logs.
"""

import copy
import json
import math
import secrets
import sqlite3
import threading
import time
import traceback
from contextlib import ExitStack, contextmanager, nullcontext
from datetime import datetime
from functools import partial
from pathlib import Path

import paths as zero_paths
import settings
import operating_system
import confinement as pin_rules
from core import attribution, entries, replay, timeline, tools
from core.loop import Session
from core.prompts import PROMPTS
from protocol.messages import MODE_RANK, NETWORK_RANK
from server import agent_scope, observations, replies, trash
from server.services import Refused
from sessions.lock import Busy
from sessions.entries import fork_header
from sessions.log import DamagedLog, write_copy

TITLE_LENGTH = 60
# How many new ids a new session tries when one is taken
ID_TRIES = 5
# What a session's row holds of what it runs with; the rest is in its log
COLUMNS = timeline.CORE_SWITCHABLE
MODEL_AND_EFFORT_SETTINGS = frozenset(("model", *timeline.EFFORT_SETTINGS))
EFFORT_RESETS = "effort_resets"
SWITCH_ACTOR = "_actor"
SWITCH_ACTORS = "_actors"
SWITCH_FROM = "_from"


def _retune_basis(row):
    """Values used for permission and model checks outside the session lock."""
    return tuple(row.get(key) for key in (*COLUMNS, "confinement", "switch", "pins"))


def pending_switch(row):
    """Read a session's queued settings and reset notices from its row."""
    values = timeline.renamed(json.loads(row["switch"] or "{}"))
    switch = {name: value for name, value in values.items()
              if name in timeline.SWITCHABLE or name == "confinement"}
    resets = {name: reset for name, reset in values.get(EFFORT_RESETS, {}).items()
              if name in timeline.EFFORT_SETTINGS}
    if resets:
        switch[EFFORT_RESETS] = resets
    raw_actors = values.get(SWITCH_ACTORS)
    if isinstance(raw_actors, dict):
        actors = {
            name: actor for name, actor in raw_actors.items()
            if name in switch and isinstance(actor, dict)
        }
        if actors:
            switch[SWITCH_ACTORS] = actors
    else:
        raw_actor = values.get(SWITCH_ACTOR)
        if isinstance(raw_actor, dict):
            actors = {
                name: raw_actor for name in switch
                if name in timeline.SWITCHABLE or name == "confinement"
            }
            if actors:
                switch[SWITCH_ACTORS] = actors
    raw_from = values.get(SWITCH_FROM)
    if isinstance(raw_from, dict):
        previous = {
            name: val for name, val in raw_from.items()
            if name in switch
        }
        if previous:
            switch[SWITCH_FROM] = previous
    return switch


def queue_switch(pending, edits, resets, *, actor=None, previous=None):
    """Queue the selected settings and any automatic resets to show at the turn."""
    # Re-insert edited and reset keys in chronological edit order.
    switch = {}
    for key, value in pending.items():
        if (key not in (EFFORT_RESETS, SWITCH_ACTOR, SWITCH_ACTORS, SWITCH_FROM)
                and key not in edits and key not in resets):
            switch[key] = value
    for key, value in edits.items():
        switch[key] = value
    for key in resets:
        switch[key] = "default"
    earlier = pending.get(EFFORT_RESETS, {})
    notices = {name: reset for name, reset in earlier.items() if name not in edits}
    notices.update(resets)
    if notices:
        switch[EFFORT_RESETS] = notices
    raw_actors = pending.get(SWITCH_ACTORS)
    if isinstance(raw_actors, dict):
        actors = dict(raw_actors)
    elif isinstance(pending.get(SWITCH_ACTOR), dict):
        actors = {
            name: pending[SWITCH_ACTOR] for name in pending
            if name in timeline.SWITCHABLE or name == "confinement"
        }
    else:
        actors = {}
    for key in (*edits, *resets):
        actors.pop(key, None)
        if isinstance(actor, dict):
            actors[key] = actor
    actors = {name: value for name, value in actors.items() if name in switch}
    if actors:
        switch[SWITCH_ACTORS] = actors
    raw_from = pending.get(SWITCH_FROM)
    from_values = dict(raw_from) if isinstance(raw_from, dict) else {}
    if isinstance(previous, dict):
        for key, value in previous.items():
            if key not in from_values:
                from_values[key] = value
    from_values = {name: value for name, value in from_values.items() if name in switch}
    if from_values:
        switch[SWITCH_FROM] = from_values
    return switch


def effort_reset_text(reset):
    return PROMPTS.text("effort_reset", effort=reset["effort"], model=reset["model"])


def check_switchable(name, value):
    """Validate and normalize a switchable setting value, or raise Refused."""
    setting = settings.BY_NAME.get(name)
    if setting is None or not setting.switchable:
        raise Refused(f"cannot switch {name!r}")
    if setting.empty_means_none:
        if value is None:
            return None
        if not isinstance(value, str):
            raise Refused(f"{name} must be a string")
        stripped = value.strip()
        if not stripped:
            return None
        value = stripped
    problem = settings.check(setting, value)
    if problem:
        raise Refused(problem)
    return setting.default if value is None and setting.none_means_default else value


def new_id():
    """Sortable by creation time and short enough to type; 8 random hex
    digits, so sessions made in the same second don't collide (4 did at 200
    sessions made at once, 7.5.1); one that does is made again (its
    callers)."""
    return f"{datetime.now():%Y%m%d-%H%M%S}-{secrets.token_hex(4)}"


def title(text):
    lines = text.strip().splitlines()
    if not lines:
        return ""
    line = lines[0]
    return line if len(line) <= TITLE_LENGTH else line[: TITLE_LENGTH - 1] + "…"


def confined_settings(model, thinking_effort, mode, workspace, confinement, *, network="off"):
    """Validate the explicit pins a confined session takes into a turn."""
    if not all(isinstance(value, str) and value.strip() == value and value
               for value in (model, thinking_effort, mode, workspace, confinement)):
        raise Refused("A confined session needs a model, effort, mode and workspace.")
    expected_mode = {"read-only": "readOnly", "workspace-only": "workspace"}.get(confinement)
    if mode != expected_mode:
        raise Refused("The session's mode does not match its offline confinement.")
    if network != "off":
        raise Refused("A confined session requires network off.")
    root = Path(workspace)
    if not root.is_absolute() or not root.is_dir() or root.resolve() != root:
        raise Refused("A confined session needs an existing, resolved workspace.")
    if confinement == "workspace-only" and root == root.parent:
        raise Refused("Workspace-only writes need a workspace below the filesystem root.")
    effort = check_switchable("thinking_effort", thinking_effort)
    return {"model": model, "mode": mode, "network": network, "workspace": workspace,
            "thinking_effort": effort, "confinement": confinement}


def check_execution(principal, *, mode=None, network=None, context="this request"):
    """Check host availability on starts, queued edits, continuations and sends."""
    if problem := operating_system.probe().sandbox.unavailable(mode, network):
        raise Refused(problem, code="confinement_unavailable")
    return _check_principal_ceiling(principal, mode=mode, network=network, context=context)


def _check_principal_ceiling(principal, *, mode=None, network=None, context="this request"):
    """Return a refusal string if `(mode, network)` exceeds `principal`'s ceiling."""
    if principal is None:
        return None
    if principal.max_mode is not None and mode is not None:
        if mode in MODE_RANK and MODE_RANK[mode] > MODE_RANK[principal.max_mode]:
            return (
                f"mode {mode!r} exceeds caller ceiling ({principal.max_mode!r}) "
                f"for {context}."
            )
    if principal.max_network is not None and network is not None:
        if network in NETWORK_RANK and NETWORK_RANK[network] > NETWORK_RANK[principal.max_network]:
            return (
                f"network {network!r} exceeds caller ceiling ({principal.max_network!r}) "
                f"for {context}."
            )
    return None


def execution_options(principal):
    """The exact mode and network pairs a caller can request on this host."""
    host = operating_system.probe().sandbox
    options = {}
    for mode in host.modes:
        networks = [
            network for network in host.networks
            if not host.unavailable(mode, network) and not _check_principal_ceiling(
                principal, mode=mode, network=network, context="delegation",
            )
        ]
        if networks:
            options[mode] = networks
    return options


def _parse_pins(raw):
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except ValueError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _check_session_ceiling(pins_raw, fields):
    pins = _parse_pins(pins_raw)
    ceiling = pins.get("ceiling")
    if not isinstance(ceiling, dict) or not ceiling:
        return None
    if "mode" in fields and ceiling.get("mode") in MODE_RANK:
        target = fields["mode"]
        if target in MODE_RANK and MODE_RANK[target] > MODE_RANK[ceiling["mode"]]:
            return (
                f"Cannot widen mode to {target!r}: this session's ceiling is "
                f"{ceiling['mode']!r}."
            )
    if "network" in fields and ceiling.get("network") in NETWORK_RANK:
        target = fields["network"]
        if target in NETWORK_RANK and NETWORK_RANK[target] > NETWORK_RANK[ceiling["network"]]:
            return (
                f"Cannot widen network to {target!r}: this session's ceiling is "
                f"{ceiling['network']!r}."
            )
    if "confinement" in fields and ceiling.get("confinement") == "read-only":
        if fields["confinement"] != "read-only":
            return "Cannot widen confinement beyond read-only."
    if "workspace" in fields and ceiling.get("workspace"):
        allowed = Path(ceiling["workspace"]).resolve()
        requested = Path(fields["workspace"]).resolve()
        if requested != allowed and not requested.is_relative_to(allowed):
            return f"Cannot widen workspace outside this session's ceiling ({allowed})."
    return None


def _extract_initial_pins(
    request, *, mode, confinement, workspace, extra_forbidden=(), allowed_worktree=None,
):
    """Validate optional confinement/budget pin fields on session/start or send."""
    try:
        return pin_rules.extract_initial_pins(
            request,
            mode=mode,
            confinement=confinement,
            workspace=workspace,
            extra_forbidden=extra_forbidden,
            allowed_worktree=allowed_worktree,
        )
    except ValueError as exc:
        raise Refused(str(exc)) from None


ASK_POLICIES = ("park_for_user", "return_to_caller")


def resolve_effort_alias(request):
    """Resolve `effort` alias alongside `thinking_effort`, refusing conflicting values."""
    has_thinking = "thinking_effort" in request
    has_effort = "effort" in request
    if not has_thinking and not has_effort:
        return False, None
    thinking_val = request.get("thinking_effort")
    effort_val = request.get("effort")
    if has_thinking and has_effort:
        t_norm = "default" if thinking_val is None else thinking_val
        e_norm = "default" if effort_val is None else effort_val
        if t_norm != e_norm:
            raise Refused("Conflicting effort and thinking_effort values.")
    val = thinking_val if has_thinking else effort_val
    return True, ("default" if val is None else val)


def validate_policy_pins(
    request, *, workspace, runtime, existing_pins=None,
):
    """Validate optional `ask_policy`, `skills`, `budget_weighted_tokens`, `timeout_seconds`."""
    updates = {}
    existing = existing_pins if isinstance(existing_pins, dict) else {}
    ceiling = existing.get("ceiling") if isinstance(existing.get("ceiling"), dict) else {}

    if "frame" in request:
        if not isinstance(request["frame"], str):
            raise Refused("frame must be a string.")
        updates["frame"] = request["frame"]

    if "tools" in request and request["tools"] is not None:
        names = request["tools"]
        if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
            raise Refused("tools must be a list of tool names.")
        unknown = [name for name in names if tools.entry_of(name) is None]
        if unknown:
            raise Refused(f"Unknown tools: {', '.join(unknown)}.")
        updates["tools"] = list(dict.fromkeys(names))

    if "ask_policy" in request:
        val = request["ask_policy"]
        if val is None:
            updates["ask_policy"] = "park_for_user"
        elif not isinstance(val, str) or val not in ASK_POLICIES:
            raise Refused(f"ask_policy must be one of {', '.join(ASK_POLICIES)}.")
        else:
            updates["ask_policy"] = val

    if "budget_weighted_tokens" in request:
        val = request["budget_weighted_tokens"]
        if val is None:
            if ceiling.get("budget_weighted_tokens") is not None:
                raise Refused("Cannot clear budget_weighted_tokens below the session ceiling.")
            updates["budget_weighted_tokens"] = None
        elif isinstance(val, bool) or not isinstance(val, int) or val <= 0:
            raise Refused("budget_weighted_tokens must be a positive integer or null.")
        else:
            cap = ceiling.get("budget_weighted_tokens")
            if cap is not None and val > cap:
                raise Refused(
                    f"budget_weighted_tokens ({val}) exceeds session ceiling ({cap})."
                )
            updates["budget_weighted_tokens"] = val

    if "timeout_seconds" in request:
        val = request["timeout_seconds"]
        if val is None:
            if ceiling.get("timeout_seconds") is not None:
                raise Refused("Cannot clear timeout_seconds below the session ceiling.")
            updates["timeout_seconds"] = None
        elif isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val) or val <= 0:
            raise Refused("timeout_seconds must be a finite positive number or null.")
        else:
            fval = float(val)
            cap = ceiling.get("timeout_seconds")
            if cap is not None and fval > cap:
                raise Refused(
                    f"timeout_seconds ({fval}) exceeds session ceiling ({cap})."
                )
            updates["timeout_seconds"] = fval

    if "skills" in request:
        val = request["skills"]
        if val is None:
            updates["skills"] = []
        else:
            updates["skills"] = runtime.validate_skills(workspace, val)

    return updates


def _merge_policy_pins(base_pins, updates):
    merged = dict(base_pins) if isinstance(base_pins, dict) else {}
    for key, val in updates.items():
        if key in ("budget_weighted_tokens", "timeout_seconds") and val is None:
            merged.pop(key, None)
        else:
            merged[key] = val
    return merged


def _combine_row_writers(primary, writers):
    if not writers:
        return primary

    def combined(db, sid):
        if primary is not None:
            primary(db, sid)
        for writer in writers:
            writer(db, sid)

    return combined


def matches_project_filter(row, project_id):
    """Whether a session row satisfies a `session/list` `project_id` filter."""
    if project_id is None:
        return True
    if project_id == "unassigned":
        return row.get("project_id") is None
    return row.get("project_id") == project_id


def matches_state_filter(row, state):
    """Whether a session row satisfies a `session/list` `state` filter."""
    if state is None:
        return True
    if state in ("waiting_for_approval", "waiting"):
        return row.get("state") == "waiting" or row.get("ask") is not None
    return row.get("state") == state


def _extract_turn_reply(end_entry):
    """Build `{answer, why, next}` from a settled `turn_end` entry, or None."""
    if end_entry is None:
        return None
    raw_reply = entries.thaw(end_entry.get("reply"))
    answer = end_entry.get("answer")
    outcome = end_entry.get("outcome")
    has_reply = isinstance(raw_reply, dict)
    has_answer = isinstance(answer, str) and (bool(answer) or outcome == "answered")
    if not has_reply and not has_answer:
        return None
    if has_reply and "data" in raw_reply:
        return {"answer": answer, "data": raw_reply["data"]}
    next_raw = raw_reply.get("next") if has_reply and isinstance(raw_reply.get("next"), dict) else {}
    return {
        "answer": (
            raw_reply["answer"]
            if has_reply and isinstance(raw_reply.get("answer"), str)
            else (answer if isinstance(answer, str) else "")
        ),
        "why": (
            raw_reply["why"]
            if has_reply and isinstance(raw_reply.get("why"), str)
            else ""
        ),
        "next": {
            "user": next_raw["user"] if isinstance(next_raw.get("user"), str) else "",
            "zero": next_raw["zero"] if isinstance(next_raw.get("zero"), str) else "",
        },
    }


def _status_from_turn_end(end_entry, row_state):
    outcome = end_entry.get("outcome")
    if outcome in ("answered", "completed"):
        return "answered"
    if outcome == "blocked_on_approval":
        return "blocked_on_approval"
    if outcome in ("stopped", "interrupted", "cancelled"):
        return "stopped"
    if outcome or end_entry.get("error"):
        return "failed"
    return "failed" if row_state == "failed" else "idle"


class SessionActions:
    def initial_network(self, network, *, unattended=False):
        if network is not None:
            return check_switchable("network", network)
        return "on" if unattended else self.network

    def _prepare_project_binding(self, request):
        """Validate optional `project_id`, returning `(default_workspace, rows_beside)`."""
        if "project_id" not in request:
            return None, None
        project_id = request["project_id"]
        projects = self.services.get("projects")
        if project_id is not None:
            if not isinstance(project_id, str):
                raise Refused("project_id must be a string or null.")
            if projects is None:
                raise Refused("Projects service is unavailable.")
            project = projects.require_project(project_id)
            default_workspace = project.root
        else:
            default_workspace = None
        if projects is None:
            return default_workspace, None
        return default_workspace, (
            lambda db, sid, _pid=project_id: projects.set_explicit_in_tx(db, sid, _pid)
        )

    def extract_initial_pins(
        self, request, *, mode, confinement, workspace, allowed_worktree=None,
    ):
        """Validate initial confinement/budget pins using ZERO's protected roots."""
        return _extract_initial_pins(
            request,
            mode=mode,
            confinement=confinement,
            workspace=workspace,
            extra_forbidden=self.forbidden_writable_roots(mode, confinement),
            allowed_worktree=allowed_worktree,
        )

    def start_session(
        self,
        request,
        *,
        principal=None,
        commit_reply=None,
        preallocated_sid=None,
        extra_row_fields=None,
        extra_pins_patch=None,
        extra_row_writers=(),
        pre_commit_guard=None,
    ):
        if request.get("confinement") is not None:
            return self.start_confined(
                request,
                principal=principal,
                commit_reply=commit_reply,
                preallocated_sid=preallocated_sid,
                extra_row_fields=extra_row_fields,
                extra_pins_patch=extra_pins_patch,
                extra_row_writers=extra_row_writers,
                pre_commit_guard=pre_commit_guard,
            )
        fork_sid = request.get("fork_session_id")
        fork_seq = request.get("fork_seq")
        if fork_seq is not None and fork_sid is None:
            raise Refused("fork_seq requires fork_session_id.")
        if fork_sid is not None and not isinstance(fork_sid, str):
            raise Refused("fork_session_id must be a session id string.")
        if fork_seq is not None and (type(fork_seq) is not int or fork_seq < 1):
            raise Refused("fork_seq must be a positive integer.")

        fork_data = None
        parent_info = None
        parent_pins = {}
        if fork_sid is not None:
            fork_data = self._prepare_fork_copy(
                fork_sid, fork_seq=fork_seq, default_to_settled=True,
            )
            parent_info = fork_data[0]
            parent_pins = _parse_pins(parent_info.get("pins"))

        default_workspace, rows_beside = self._prepare_project_binding(request)
        mode = (
            self.initial_mode(request.get("mode"))
            if request.get("mode") is not None or parent_info is None
            else parent_info["mode"]
        )
        network = (
            self.initial_network(request.get("network"))
            if request.get("network") is not None or parent_info is None
            else parent_info["network"]
        )
        if problem := check_execution(
            principal, mode=mode, network=network, context="session/start",
        ):
            raise Refused(problem)
        model = request.get("model")
        if model is None:
            model = parent_info["model"] if parent_info else self.model
        workspace = (
            request.get("workspace")
            or default_workspace
            or (parent_info["workspace"] if parent_info else None)
            or zero_paths.default_workspace()
        )
        name = request.get("title") or (parent_info["title"] if parent_info else None)
        source = request.get("source")
        if not isinstance(name, str) or not name.strip() or not isinstance(source, str):
            raise Refused("A new session needs a title and source.")
        if not isinstance(model, str) or not model.strip():
            raise Refused("A new session needs a model. Set a default or supply one for this session.")
        if not isinstance(workspace, str) or not (root := Path(workspace)).is_absolute() or not root.is_dir():
            raise Refused("A new session needs an existing, absolute workspace.")
        actor = (
            principal.actor.to_dict()
            if principal is not None
            else attribution.actor_from_source(source).to_dict()
        )
        initial_switch = {}
        has_effort, effort_val = resolve_effort_alias(request)
        if has_effort:
            initial_switch["thinking_effort"] = check_switchable("thinking_effort", effort_val)
        for sw_name in timeline.SWITCHABLE:
            if sw_name in (*COLUMNS, "thinking_effort") or sw_name not in request:
                continue
            sw_val = request[sw_name]
            setting = settings.BY_NAME.get(sw_name)
            if sw_val is None and (setting is None or setting.unset_means is None):
                continue
            initial_switch[sw_name] = check_switchable(sw_name, sw_val)

        resolved_workspace = str(root.resolve())
        policy_updates = validate_policy_pins(
            request,
            workspace=resolved_workspace,
            runtime=self,
            existing_pins=parent_pins if parent_info is not None else None,
        )
        if request.get("model") is not None or has_effort or parent_pins.get("model_pin"):
            effective_effort = initial_switch.get("thinking_effort")
            if effective_effort is None and parent_info is not None and request.get("model") is None:
                effective_effort = self.runs_with(fork_sid).get("thinking_effort")
            self.validate_model_selection(model, effective_effort)
            policy_updates["model_pin"] = model
            if has_effort or parent_pins.get("effort_pin"):
                policy_updates["effort_pin"] = effective_effort or "default"

        (
            resolved_workspace,
            ws_pins,
            ws_writers,
            ws_after_commits,
            ws_rollbacks,
            reuse_session,
        ) = self.prepare_workspace(resolved_workspace, request, principal=principal)
        if reuse_session is not None:
            return reuse_session
        committed_box = [False]
        try:
            managed = ws_pins.get("managed_worktree")
            is_new_worktree = (
                managed is not None and not ws_pins.get("managed_worktree_shared")
            )
            allowed_wt = managed.get("path") if isinstance(managed, dict) else None
            if is_new_worktree and extra_pins_patch:
                request = agent_scope.translate_bounds(request, root.resolve(), resolved_workspace)
                extra_pins_patch = agent_scope.translate_bounds(extra_pins_patch, root.resolve(), resolved_workspace)
            pins = self.extract_initial_pins(
                request,
                mode=mode,
                confinement=None,
                workspace=resolved_workspace,
                allowed_worktree=allowed_wt,
            )
            base_pins = agent_scope.inherited_pins(
                parent_pins, parent_info, resolved_workspace, new_worktree=is_new_worktree,
            )
            pins = pin_rules.merge_pins(base_pins or None, pins)
            pins = pin_rules.merge_pins(pins, ws_pins)
            if extra_pins_patch:
                pins = pin_rules.merge_pins(pins, extra_pins_patch)
            if policy_updates:
                pins = _merge_policy_pins(pins, policy_updates)
            if parent_info is not None or extra_pins_patch:
                if ceiling_problem := _check_session_ceiling(
                    pins, {"mode": mode, "network": network, "workspace": resolved_workspace},
                ):
                    raise Refused(ceiling_problem)
                try:
                    pins = pin_rules.enforce_pin_ceilings(
                        pins,
                        extra_forbidden=self.forbidden_writable_roots(mode),
                        allowed_worktree=allowed_wt,
                    )
                except ValueError as exc:
                    raise Refused(str(exc)) from None
            if initial_switch:
                existing_sw = pins.get("switches") if isinstance(pins, dict) else None
                merged_sw = {
                    **(existing_sw if isinstance(existing_sw, dict) else {}),
                    **initial_switch,
                }
                pins = {**(pins or {}), "switches": merged_sw}
            reply_writer = (
                (lambda db, new_sid: commit_reply(db, {"ok": True, "session": new_sid}))
                if commit_reply is not None else None
            )
            combined_writers = _combine_row_writers(rows_beside, ws_writers)
            if extra_row_writers:
                combined_writers = _combine_row_writers(combined_writers, extra_row_writers)
            if reply_writer is not None:
                combined_writers = _combine_row_writers(combined_writers, (reply_writer,))
            if fork_data is not None:
                parent_info, records, copied, went_on, _, _ = fork_data
                row = {
                    "title": title(name),
                    "source": source,
                    "model": model,
                    "mode": mode,
                    "network": network,
                    "workspace": resolved_workspace,
                    "started_by": "user",
                    "commissioned_by": actor,
                    **(dict(extra_row_fields) if extra_row_fields else {}),
                    **({"pins": pins} if pins else {}),
                    **({"_owns_new_worktree": True} if is_new_worktree else {}),
                }
                sid = self.copy_session(
                    fork_sid,
                    parent_info,
                    records,
                    copied,
                    went_on,
                    row,
                    rows_beside=combined_writers, preallocated_sid=preallocated_sid,
                    pre_commit_guard=pre_commit_guard,
                    extra_switches=initial_switch or None,
                    on_commit=lambda: self._mark_committed_flag(committed_box),
                )
            else:
                row = {
                    "title": title(name), "source": source, "model": model, "mode": mode,
                    "network": network,
                    "workspace": resolved_workspace,
                    "commissioned_by": actor,
                    **(dict(extra_row_fields) if extra_row_fields else {}),
                    **({"pins": pins} if pins else {}),
                    **({"_owns_new_worktree": True} if is_new_worktree else {}),
                }
                if initial_switch:
                    row["switch"] = json.dumps(initial_switch)
                sid = self._add_session(
                    row,
                    rows_beside=combined_writers,
                    preallocated_sid=preallocated_sid,
                    pre_commit_guard=pre_commit_guard,
                )
                committed_box[0] = True
            for after_commit in ws_after_commits:
                after_commit(sid, row)
            return sid
        except BaseException:
            if not committed_box[0]:
                for undo in reversed(ws_rollbacks):
                    undo()
            raise

    @staticmethod
    def _mark_committed_flag(box):
        box[0] = True

    def start_confined(
        self,
        request,
        *,
        principal=None,
        commit_reply=None,
        preallocated_sid=None,
        extra_row_fields=None,
        extra_pins_patch=None,
        extra_row_writers=(),
        pre_commit_guard=None,
    ):
        fork_sid = request.get("fork_session_id")
        fork_seq = request.get("fork_seq")
        if fork_seq is not None and fork_sid is None:
            raise Refused("fork_seq requires fork_session_id.")
        if fork_sid is not None and not isinstance(fork_sid, str):
            raise Refused("fork_session_id must be a session id string.")
        if fork_seq is not None and (type(fork_seq) is not int or fork_seq < 1):
            raise Refused("fork_seq must be a positive integer.")
        fork_data = None
        parent_info = None
        parent_pins = {}
        if fork_sid is not None:
            fork_data = self._prepare_fork_copy(
                fork_sid, fork_seq=fork_seq, default_to_settled=True,
            )
            parent_info = fork_data[0]
            parent_pins = _parse_pins(parent_info.get("pins"))
        default_workspace, rows_beside = self._prepare_project_binding(request)
        mode = request.get("mode")
        if mode is None and parent_info is not None:
            mode = parent_info["mode"]
        has_effort, resolved_effort = resolve_effort_alias(request)
        raw_effort = resolved_effort if has_effort else request.get("thinking_effort")
        if raw_effort is None and parent_info is not None:
            raw_effort = self.runs_with(fork_sid).get("thinking_effort")
        pins = confined_settings(
            request.get("model") or (parent_info["model"] if parent_info is not None else None),
            raw_effort,
            mode,
            request.get("workspace")
            or default_workspace
            or (parent_info["workspace"] if parent_info is not None else None),
            request.get("confinement"),
            network=request.get(
                "network",
                parent_info["network"] if parent_info is not None else "off",
            ),
        )
        if problem := check_execution(
            principal, mode=pins["mode"], network=pins["network"], context="session/start",
        ):
            raise Refused(problem)
        name = request.get("title") or (parent_info["title"] if parent_info is not None else None)
        source = request.get("source")
        if not isinstance(name, str) or not name.strip() or not isinstance(source, str):
            raise Refused("A new session needs a title and source.")
        sandbox = self.services.get("sandbox")
        if sandbox is None:
            raise Refused("Offline task confinement is unavailable.")
        if problem := sandbox.confinement_error():
            raise Refused(f"Offline task confinement is unavailable. {problem}")
        actor = (
            principal.actor.to_dict()
            if principal is not None
            else attribution.actor_from_source(source).to_dict()
        )
        effort = pins.pop("thinking_effort")
        initial_switch = {"thinking_effort": effort}
        for sw_name in timeline.SWITCHABLE:
            if sw_name in (*COLUMNS, "thinking_effort") or sw_name not in request:
                continue
            sw_val = request[sw_name]
            setting = settings.BY_NAME.get(sw_name)
            if sw_val is None and (setting is None or setting.unset_means is None):
                continue
            initial_switch[sw_name] = check_switchable(sw_name, sw_val)
        policy_updates = validate_policy_pins(
            request,
            workspace=pins["workspace"],
            runtime=self,
            existing_pins=parent_pins if parent_info is not None else None,
        )
        self.validate_model_selection(pins["model"], effort)
        policy_updates["model_pin"] = pins["model"]
        if effort is not None:
            policy_updates["effort_pin"] = effort
        (
            resolved_workspace,
            ws_pins,
            ws_writers,
            ws_after_commits,
            ws_rollbacks,
            reuse_session,
        ) = self.prepare_workspace(pins["workspace"], request, principal=principal)
        if reuse_session is not None:
            return reuse_session
        committed_box = [False]
        try:
            pins["workspace"] = resolved_workspace
            managed = ws_pins.get("managed_worktree")
            is_new_worktree = (
                managed is not None and not ws_pins.get("managed_worktree_shared")
            )
            allowed_wt = managed.get("path") if isinstance(managed, dict) else None
            extra_pins = self.extract_initial_pins(
                request,
                mode=pins["mode"],
                confinement=pins["confinement"],
                workspace=pins["workspace"],
                allowed_worktree=allowed_wt,
            )
            base_pins = agent_scope.inherited_pins(
                parent_pins, parent_info, resolved_workspace, new_worktree=is_new_worktree,
            )
            extra_pins = pin_rules.merge_pins(base_pins or None, extra_pins)
            extra_pins = pin_rules.merge_pins(extra_pins, ws_pins)
            if policy_updates:
                extra_pins = _merge_policy_pins(extra_pins, policy_updates)
            if extra_pins_patch:
                extra_pins = pin_rules.merge_pins(extra_pins, extra_pins_patch)
            if parent_info is not None:
                if ceiling_problem := _check_session_ceiling(
                    extra_pins,
                    {
                        "mode": pins["mode"],
                        "network": pins["network"],
                        "workspace": pins["workspace"],
                    },
                ):
                    raise Refused(ceiling_problem)
                try:
                    extra_pins = pin_rules.enforce_pin_ceilings(
                        extra_pins,
                        extra_forbidden=self.forbidden_writable_roots(pins["mode"], pins["confinement"]),
                        allowed_worktree=allowed_wt,
                    )
                except ValueError as exc:
                    raise Refused(str(exc)) from None
            existing_sw = extra_pins.get("switches") if isinstance(extra_pins, dict) else None
            merged_sw = {
                **(existing_sw if isinstance(existing_sw, dict) else {}),
                **initial_switch,
            }
            extra_pins = {**(extra_pins or {}), "switches": merged_sw}
            reply_writer = (
                (lambda db, new_sid: commit_reply(db, {"ok": True, "session": new_sid}))
                if commit_reply is not None else None
            )
            combined_writers = _combine_row_writers(rows_beside, ws_writers)
            if extra_row_writers:
                combined_writers = _combine_row_writers(combined_writers, extra_row_writers)
            if reply_writer is not None:
                combined_writers = _combine_row_writers(combined_writers, (reply_writer,))
            if fork_data is not None:
                parent_info, records, copied, went_on, _, _ = fork_data
                row = {
                    **pins, "title": title(name), "source": source,
                    "started_by": "user",
                    "commissioned_by": actor,
                    **({"pins": extra_pins} if extra_pins else {}),
                    **({"_owns_new_worktree": True} if is_new_worktree else {}),
                }
                sid = self.copy_session(
                    fork_sid,
                    parent_info,
                    records,
                    copied,
                    went_on,
                    row,
                    rows_beside=combined_writers, preallocated_sid=preallocated_sid,
                    pre_commit_guard=pre_commit_guard,
                    extra_switches=initial_switch or None,
                    on_commit=lambda: self._mark_committed_flag(committed_box),
                )
            else:
                row = {
                    **pins, "title": title(name), "source": source,
                    "commissioned_by": actor,
                    **({"pins": extra_pins} if extra_pins else {}),
                    **({"_owns_new_worktree": True} if is_new_worktree else {}),
                    "switch": json.dumps(initial_switch),
                    **(dict(extra_row_fields) if extra_row_fields else {}),
                }
                sid = self._add_session(
                    row,
                    rows_beside=combined_writers,
                    preallocated_sid=preallocated_sid,
                    pre_commit_guard=pre_commit_guard,
                )
                committed_box[0] = True
            for after_commit in ws_after_commits:
                after_commit(sid, row)
            return sid
        except BaseException:
            if not committed_box[0]:
                for undo in reversed(ws_rollbacks):
                    undo()
            raise

    def _add_session(
        self, row, rows_beside=None, *, preallocated_sid=None, pre_commit_guard=None,
    ):
        guard = pre_commit_guard() if pre_commit_guard is not None else nullcontext()
        with guard, self.membership_guard():
            self.check_refuse_admit(None, workspace=row.get("workspace"))
            if preallocated_sid is not None:
                self.store.add_session(preallocated_sid, row, rows_beside)
                return preallocated_sid
            for tries in range(1, ID_TRIES + 1):
                sid = new_id()
                try:
                    self.store.add_session(sid, row, rows_beside)
                except sqlite3.IntegrityError:
                    if tries == ID_TRIES:
                        raise
                else:
                    return sid

    def history(self, sid, after=0, limit=None, before=None):
        """The session's records after a seq (and before one, to page back),
        the newest `limit` of them, and how many came before those (earlier_count)."""
        if self.store.session(sid) is None:
            raise Refused(f"no session {sid!r}")
        records = self.read_branch(sid)
        records = [
            r for r in replay.transcript(records)
            if not entries.has(r.entry, "private_continuation")
            and r.seq > after and (before is None or r.seq < before)
        ]
        earlier_count = 0
        if limit is not None and len(records) > limit:
            earlier_count = len(records) - limit
            records = records[earlier_count:]
        return records, earlier_count

    def with_origins(self, sid, records):
        return attribution.attributed_records(records, sid, self.read_header)

    def record_sessions(self, sid, records):
        if not records:
            return ()
        return attribution.record_sessions(
            records, sid, self.read_header, header=self.read_header(sid),
        )

    def context_meter(self, sid, *, log=None):
        """The session's context meter, or None before its first call."""
        log = log or self.read_log(sid)
        return log.context_meter(self.meter_line())

    def logged_switches(self, sid, log=None):
        return (log or self.read_log(sid)).running_with()

    def _writable_paths_for_change(self, row, fields, request):
        """Check new pins and retained pins in the resulting sandbox before committing."""
        explicit = "writable_paths" in request
        if not explicit and not fields.keys() & {"mode", "workspace", "confinement"}:
            return None
        pins = _parse_pins(row.get("pins"))
        raw = request.get("writable_paths", pins.get("writable_paths"))
        ceiling = (pins.get("ceiling") or {}).get("writable_paths")
        if raw is None:
            if explicit and ceiling is not None:
                raise Refused("Cannot clear writable_paths below the session ceiling.")
            return None
        target = {**row, **pending_switch(row), **fields}
        mode, confinement = target["mode"], target.get("confinement")
        managed = pins.get("managed_worktree")
        roots = {
            "extra_forbidden": self.forbidden_writable_roots(mode, confinement),
            "allowed_worktree": managed.get("path") if isinstance(managed, dict) else None,
        }
        try:
            if not explicit:
                # A narrower workspace or read-only turn can leave ordinary pins
                # dormant. Instance paths cannot enter a confined sandbox at all.
                pin_rules.normalize_writable_paths(raw, **roots)
                return None
            normalized = pin_rules.bound_initial_writable_paths(
                raw, mode=mode, confinement=confinement, workspace=target["workspace"], **roots,
            )
            if ceiling is not None:
                pin_rules.intersect_writable_paths(ceiling, normalized, **roots)
            return list(normalized)
        except ValueError as exc:
            raise Refused(str(exc)) from None

    def set_session(self, sid, mode=None, model=None, workspace=None, confinement=None,
                    network=None, expected_seq=None, principal=None,
                    before_commit=None, commit_reply=None, **overrides):
        """Change what a session runs with. Its next turn takes it; a
        turn running or waiting for an answer keeps its own. Returns what
        was set, effective_pins, and whether a turn now holds the old values."""
        original = self.store.session(sid)
        if original is None:
            raise Refused(f"no session {sid!r}")
        pin_keys = (
            "ask_policy", "budget_weighted_tokens",
            "timeout_seconds", "skills", "writable_paths",
        )
        pin_request = {k: overrides.pop(k) for k in pin_keys if k in overrides}
        if "effort" in overrides:
            effort_alias = overrides.pop("effort")
            if "thinking_effort" in overrides:
                t_norm = "default" if overrides["thinking_effort"] is None else overrides["thinking_effort"]
                e_norm = "default" if effort_alias is None else effort_alias
                if t_norm != e_norm:
                    raise Refused("Conflicting effort and thinking_effort values.")
            else:
                overrides["thinking_effort"] = "default" if effort_alias is None else effort_alias

        has_confinement = original.get("confinement") is not None
        edits_pins = any(value is not None for value in (model, mode, workspace, confinement))
        edits_pins = edits_pins or "thinking_effort" in overrides
        if confinement is not None and not has_confinement:
            raise Refused("Start a new confined session for offline work.")
        if has_confinement and edits_pins:
            confined_settings(model, overrides.get("thinking_effort"), mode, workspace,
                               confinement, network="off" if network is None else network)
        if has_confinement and network not in (None, "off"):
            raise Refused("A confined session requires network off.")
        fields = {}
        if confinement is not None:
            fields["confinement"] = confinement
        if mode is not None:
            fields["mode"] = self.check_mode(mode)
        if network is not None:
            fields["network"] = check_switchable("network", network)
        if model is not None:
            if not model.strip():
                raise Refused("a model needs a name")
            fields["model"] = model.strip()
        if workspace is not None:
            path = Path(workspace)
            if not path.is_absolute():
                raise Refused(f"a workspace is an absolute folder, not {workspace!r}")
            if not path.is_dir():
                raise Refused(f"no folder {workspace}")
            fields["workspace"] = str(path.resolve())
        for name, value in overrides.items():
            setting = settings.BY_NAME.get(name)
            if value is None and name not in timeline.EFFORT_SETTINGS and (
                setting is None or setting.unset_means is None
            ):
                continue
            fields[name] = check_switchable(name, value)
        if not fields and not pin_request:
            names = ", ".join((*timeline.SWITCHABLE, *pin_keys))
            raise Refused(f"nothing to set: give one of {names}")
        if ceiling_problem := _check_session_ceiling(original.get("pins"), fields):
            raise Refused(ceiling_problem)

        writable_update = "writable_paths" in pin_request

        # Non-column switchable settings are carried by switch and the log
        columns = {k: v for k, v in fields.items() if k in (*COLUMNS, "confinement")}
        state = self.state(sid)
        needs_effort_check = bool(fields.keys() & MODEL_AND_EFFORT_SETTINGS)
        resets, warnings = {}, []
        committed_effective_pins = None
        membership = self.membership_guard() if "workspace" in fields else nullcontext()
        with membership:
            while True:
                revision = state.switch_revision
                row = self.store.session(sid)
                if row is None:
                    raise Refused(f"no session {sid!r}")
                target_ws = fields.get("workspace", row["workspace"])
                policy_updates = validate_policy_pins(
                    pin_request, workspace=target_ws, runtime=self, existing_pins=_parse_pins(row.get("pins")),
                )
                normalized_writable = self._writable_paths_for_change(row, fields, pin_request)
                if needs_effort_check:
                    before = {**self.config(), **self.logged_switches(sid),
                              "model": row["model"], **pending_switch(row)}
                    resets, warnings = self.check_model_edits(before, fields)
                    if "model" in fields or "thinking_effort" in fields:
                        policy_updates["model_pin"] = fields.get("model", before["model"])
                    if "thinking_effort" in fields:
                        policy_updates["effort_pin"] = fields["thinking_effort"] or "default"
                with state.lock:
                    current = self.store.session(sid)
                    if current is None:
                        raise Refused(f"no session {sid!r}")
                    if expected_seq is not None:
                        if mismatch := self.check_expected_seq(sid, expected_seq):
                            return mismatch
                    if ceiling_problem := _check_session_ceiling(current.get("pins"), fields):
                        raise Refused(ceiling_problem)
                    pending_for_ceiling = pending_switch(current)
                    eff_mode = fields.get("mode", pending_for_ceiling.get("mode", current["mode"]))
                    eff_network = fields.get(
                        "network", pending_for_ceiling.get("network", current["network"]),
                    )
                    if principal_problem := check_execution(
                        principal, mode=eff_mode, network=eff_network, context="session/set",
                    ):
                        raise Refused(principal_problem)
                    if "workspace" in fields:
                        self.check_refuse_workspace_change(
                            sid,
                            fields["workspace"],
                            current_workspace=current.get("workspace"),
                            info=current,
                        )
                    if confinement is not None and (current["state"] in ("running", "waiting")
                                                   or state.runner is not None
                                                   or self.store.has_queued(sid)):
                        raise Refused("A confined session must be idle before changing its pins.")
                    if state.switch_revision != revision or _retune_basis(current) != _retune_basis(row):
                        continue
                    switch_actor = (
                        principal.actor.to_dict() if principal is not None else None
                    )
                    pending_now = pending_switch(current)
                    pre_turn_from = None
                    if fields and not current.get("log_seq") and not current.get("forked_from"):
                        base_values = {
                            **self.config(),
                            **{col: current.get(col) for col in (*COLUMNS, "confinement")},
                            **{
                                k: v for k, v in pending_now.items()
                                if k not in (EFFORT_RESETS, SWITCH_ACTOR, SWITCH_ACTORS, SWITCH_FROM)
                            },
                        }
                        pre_turn_from = {
                            key: base_values.get(key) for key in (*fields, *resets)
                        }
                    switch = (
                        queue_switch(
                            pending_now, fields, resets,
                            actor=switch_actor, previous=pre_turn_from,
                        )
                        if fields
                        else pending_now
                    )
                    update_fields = dict(columns)
                    existing_pins = _parse_pins(current.get("pins"))
                    new_pins = dict(existing_pins)
                    pins_changed = False
                    non_column = {
                        name: switch[name]
                        for name in (*fields, *resets)
                        if name not in COLUMNS and name in switch
                    }
                    if non_column:
                        existing_switches = new_pins.get("switches")
                        new_pins["switches"] = {
                            **(existing_switches if isinstance(existing_switches, dict) else {}),
                            **non_column,
                        }
                        pins_changed = True
                    if policy_updates:
                        new_pins = _merge_policy_pins(new_pins, policy_updates)
                        pins_changed = True
                    if writable_update:
                        if normalized_writable is None:
                            new_pins.pop("writable_paths", None)
                        else:
                            new_pins["writable_paths"] = normalized_writable
                        pins_changed = True
                    if pins_changed:
                        update_fields["pins"] = json.dumps(new_pins)
                        state.pins_dirty = True
                        state.pins_revision += 1
                    committed_row = {
                        **current,
                        **update_fields,
                        **({"switch": json.dumps(switch)} if fields else {}),
                    }
                    changed = {name: switch[name] for name in (*fields, *resets)}
                    for key, val in policy_updates.items():
                        if key not in {"model_pin", "effort_pin"}:
                            changed[key] = val
                    if writable_update:
                        changed["writable_paths"] = normalized_writable
                    committed_effective_pins = self._effective_pins_from_row(sid, committed_row)
                    result = {
                        "set": changed,
                        "next_turn": current["state"] in ("running", "waiting"),
                        "effective_pins": committed_effective_pins,
                    }
                    feedback = [effort_reset_text(reset) for reset in resets.values()]
                    feedback.extend(warnings)
                    if feedback:
                        result["feedback"] = feedback
                    if before_commit is not None and commit_reply is None:
                        before_commit()
                    reply_writer = (
                        (lambda db, _res=result: commit_reply(db, {"ok": True, **_res}))
                        if commit_reply is not None else None
                    )
                    if fields:
                        self.store.update_session(
                            sid, extra_write=reply_writer, **update_fields,
                            switch=json.dumps(switch),
                        )
                    else:
                        self.store.update_session(
                            sid, extra_write=reply_writer, **update_fields,
                        )
                    state.switch_revision += 1
                    state.switch_revisions.update(dict.fromkeys(changed, state.switch_revision))
                    break
        return result

    def commit_agent_route(self, sid, session, previous, changes, record):
        state = self.state(sid)
        with state.lock:
            row = self.store.session(sid)
            if (not row or row["model"] != previous or state.harness is not session
                    or pending_switch(row).keys() & {"model", "thinking_effort"}):
                raise Refused("The session route changed while this request was running.")
            pins = _parse_pins(row.get("pins"))
            if "model" in changes and pins.get("model_pin"):
                raise Refused("The model is pinned.")
            if "thinking_effort" in changes and pins.get("effort_pin"):
                raise Refused("The effort is pinned.")
            record()
            if "model" in changes:
                self.store.update_session(sid, model=changes["model"])
            state.switch_revision += 1
            state.switch_revisions.update(dict.fromkeys(changes, state.switch_revision))

    def check_model_edits(self, before, fields):
        """Validate explicit choices while allowing an inherited effort to reset on a route switch."""
        if "model" in fields or "thinking_effort" in fields:
            self.validate_model_selection(fields.get("model", before["model"]), fields.get("thinking_effort"))
        return self.effort_changes(before, fields)

    def effort_changes(self, before, edits):
        """Reset an incompatible inherited effort when switching models."""
        models = self.services.get("models")
        resets, warnings = {}, []
        if models is None:
            return resets, warnings
        after = {**before, **edits}
        model = after.get("model")
        effort = after.get("thinking_effort")
        explicit = "thinking_effort" in edits
        if (not model or effort in (None, "default")
                or explicit
                or model == before.get("model")):
            return resets, warnings
        supported = models.effort_support(model, effort, tools=True)
        if supported is False:
            resets["thinking_effort"] = {
                "effort": effort, "model": model, "entry_id": secrets.token_hex(16),
            }
        return resets, warnings

    def live_settings(self):
        """ZERO's settings, each read as it stands at its use (its default
        where the config lacks it)."""
        return settings.LiveSettings(self.config)

    def setting(self, name):
        """One of ZERO's settings as it stands now."""
        return self.live_settings()[name]

    def _runs_with_from_row(self, sid, row):
        """What `sid`'s next turn runs with from a committed row snapshot."""
        queued = pending_switch(row)
        queued.pop(EFFORT_RESETS, None)
        queued.pop(SWITCH_ACTOR, None)
        queued.pop(SWITCH_ACTORS, None)
        queued.pop(SWITCH_FROM, None)
        values = {
            **self.config(),
            **self.logged_switches(sid),
            **{name: row[name] for name in COLUMNS},
            **queued,
        }
        return {name: values.get(name) for name in timeline.SWITCHABLE}

    def _effective_pins_from_row(self, sid, row):
        """Build `effective_pins` from a committed session row snapshot."""
        rw = self._runs_with_from_row(sid, row)
        pins = _parse_pins(row.get("pins"))
        worktree_summary = None
        wt_svc = self.services.get("worktrees")
        wt_row = wt_svc._row(sid) if wt_svc is not None else None
        if wt_row is None and isinstance(managed := pins.get("managed_worktree"), dict):
            wt_path = managed.get("path")
            if wt_svc is not None and isinstance(wt_path, str):
                wt_row = wt_svc._row_by_path(wt_path)
            if wt_row is None:
                worktree_summary = {
                    "path": managed.get("path"),
                    "branch": managed.get("branch"),
                    "base_sha": managed.get("base_sha"),
                    "repo_root": managed.get("repo_root"),
                    "cleaned": False,
                    "cleaned_at": None,
                    "branch_kept": None,
                    "commits_ahead": None,
                }
        if wt_row is not None:
            worktree_summary = {
                "path": wt_row["path"],
                "branch": wt_row["branch"],
                "base_sha": wt_row["base_sha"],
                "repo_root": wt_row["repo_root"],
                "cleaned": wt_row["cleaned_at"] is not None,
                "cleaned_at": wt_row["cleaned_at"],
                "branch_kept": (
                    None if wt_row["branch_kept"] is None else bool(wt_row["branch_kept"])
                ),
                "commits_ahead": wt_row["commits_ahead"],
            }
        return {
            **rw,
            "confinement": row.get("confinement"),
            "effort": rw.get("thinking_effort", "default"),
            "model_pin": pins.get("model_pin"),
            "effort_pin": pins.get("effort_pin"),
            "worktree": worktree_summary,
            "writable_paths": pins.get("writable_paths"),
            "skills": list(pins.get("skills") or []),
            "ask_policy": pins.get("ask_policy") or "park_for_user",
            "budget_weighted_tokens": pins.get("budget_weighted_tokens"),
            "timeout_seconds": pins.get("timeout_seconds"),
        }

    def effective_pins(self, sid):
        """Return actual effective session pins and runtime settings (zero silent downgrades)."""
        row = self.store.session(sid)
        if row is None:
            raise Refused(f"no session {sid!r}")
        return self._effective_pins_from_row(sid, row)

    def prepare_continuation_updates(self, sid, raw_fields, pin_request, *, principal=None):
        """Prepare a queued change and a pre-commit validation of its current route."""
        original = self.store.session(sid)
        if original is None:
            raise Refused(f"no session {sid!r}")
        raw_fields = dict(raw_fields or {})
        pin_request = dict(pin_request or {})
        has_confinement = original.get("confinement") is not None
        edits_pins = any(
            raw_fields.get(k) is not None for k in ("model", "mode", "thinking_effort")
        )
        if has_confinement and edits_pins:
            confined_settings(
                raw_fields.get("model", original["model"]),
                raw_fields.get("thinking_effort", self.runs_with(sid).get("thinking_effort")),
                raw_fields.get("mode", original["mode"]),
                original["workspace"],
                original.get("confinement"),
                network=raw_fields.get("network", original["network"]),
            )
        if has_confinement and raw_fields.get("network") not in (None, "off"):
            raise Refused("A confined session requires network off.")

        fields = {}
        if raw_fields.get("mode") is not None:
            fields["mode"] = self.check_mode(raw_fields["mode"])
        if raw_fields.get("network") is not None:
            fields["network"] = check_switchable("network", raw_fields["network"])
        if raw_fields.get("model") is not None:
            if not isinstance(raw_fields["model"], str) or not raw_fields["model"].strip():
                raise Refused("a model needs a name")
            fields["model"] = raw_fields["model"].strip()
        for name, value in raw_fields.items():
            if name in ("mode", "network", "model"):
                continue
            setting = settings.BY_NAME.get(name)
            if value is None and name not in timeline.EFFORT_SETTINGS and (
                setting is None or setting.unset_means is None
            ):
                continue
            fields[name] = check_switchable(name, value)

        if ceiling_problem := _check_session_ceiling(original.get("pins"), fields):
            raise Refused(ceiling_problem)

        orig_pins = _parse_pins(original.get("pins"))
        target_ws = pending_switch(original).get("workspace") or original["workspace"]
        policy_updates = validate_policy_pins(
            pin_request, workspace=target_ws, runtime=self, existing_pins=orig_pins,
        )
        writable_update = "writable_paths" in pin_request
        normalized_writable = self._writable_paths_for_change(original, fields, pin_request)

        override_spec = {
            "fields": fields,
            "policy_updates": policy_updates,
            "writable_update": writable_update,
            "writable_paths": normalized_writable,
            "actor": principal.actor.to_dict() if principal is not None else None,
        }

        def validate_selection():
            self.validate_continuation_for_turn(sid, override_spec)

        return override_spec, validate_selection

    def validate_continuation_for_turn(self, sid, override_spec):
        """Validate a queued inbox row's `continuation_overrides` outside `state.lock`
        right before that turn begins. Bind the result to the row checked."""
        row = self.store.session(sid)
        if row is None:
            raise Refused(f"no session {sid!r}")
        fields = dict(override_spec.get("fields") or {})
        if ceiling_problem := _check_session_ceiling(row.get("pins"), fields):
            raise Refused(ceiling_problem)
        before = {
            **self.config(),
            **self.logged_switches(sid),
            "model": row["model"],
            **pending_switch(row),
        }
        request = {"writable_paths": override_spec["writable_paths"]} if override_spec.get("writable_update") else {}
        self._writable_paths_for_change(row, fields, request)
        if not fields.keys() & {"model", "thinking_effort"} and _parse_pins(row.get("pins")).get("model_pin"):
            self.validate_model_selection(before["model"], before.get("thinking_effort"))
        resets, _ = self.check_model_edits(before, fields)
        return _retune_basis(row), resets

    def apply_continuation_overrides(self, sid, override_spec, *, validated, state):
        """Apply one turn's validated `continuation_overrides` atomically under `state.lock`
        when that specific inbox row begins executing."""
        current = self.store.session(sid)
        if current is None:
            raise Refused(f"no session {sid!r}")
        fields = dict(override_spec.get("fields") or {})
        policy_updates = dict(override_spec.get("policy_updates") or {})
        writable_update = bool(override_spec.get("writable_update"))
        normalized_writable = override_spec.get("writable_paths")
        switch_actor = override_spec.get("actor")
        basis, resets = validated
        if basis != _retune_basis(current):
            raise Refused("Session settings changed during continuation validation. Retry the turn.")

        if ceiling_problem := _check_session_ceiling(current.get("pins"), fields):
            raise Refused(ceiling_problem)
        columns = {k: v for k, v in fields.items() if k in COLUMNS}
        pending_now = pending_switch(current)
        pre_turn_from = None
        if fields and not current.get("log_seq") and not current.get("forked_from"):
            base_values = {
                **self.config(),
                **{col: current.get(col) for col in (*COLUMNS, "confinement")},
                **{
                    k: v for k, v in pending_now.items()
                    if k not in (EFFORT_RESETS, SWITCH_ACTOR, SWITCH_ACTORS, SWITCH_FROM)
                },
            }
            pre_turn_from = {
                key: base_values.get(key) for key in (*fields, *resets)
            }
        switch = (
            queue_switch(
                pending_now, fields, resets,
                actor=switch_actor, previous=pre_turn_from,
            )
            if fields
            else pending_now
        )
        update_fields = dict(columns)
        if "model" in fields or "thinking_effort" in fields:
            policy_updates["model_pin"] = fields.get("model", current["model"])
        if "thinking_effort" in fields:
            policy_updates["effort_pin"] = fields["thinking_effort"] or "default"
        existing_pins = _parse_pins(current.get("pins"))
        new_pins = dict(existing_pins)
        pins_changed = False
        non_column = {
            name: switch[name]
            for name in (*fields, *resets)
            if name not in COLUMNS and name in switch
        }
        if non_column:
            existing_switches = new_pins.get("switches")
            new_pins["switches"] = {
                **(existing_switches if isinstance(existing_switches, dict) else {}),
                **non_column,
            }
            pins_changed = True
        if policy_updates:
            new_pins = _merge_policy_pins(new_pins, policy_updates)
            pins_changed = True
        if writable_update:
            if normalized_writable is None:
                new_pins.pop("writable_paths", None)
            else:
                new_pins["writable_paths"] = normalized_writable
            pins_changed = True
        if pins_changed:
            update_fields["pins"] = json.dumps(new_pins)
        if fields:
            update_fields["switch"] = json.dumps(switch)
        if update_fields:
            self.store.update_session(sid, **update_fields)
            if pins_changed:
                state.pins_dirty = True
                state.pins_revision += 1
            state.switch_revision += 1
            changed_keys = tuple({*fields, *resets, *policy_updates})
            if changed_keys:
                state.switch_revisions.update(
                    dict.fromkeys(changed_keys, state.switch_revision)
                )

    def latest_turn_receipts(self, sid):
        """Return `{usage, pending_ask}` from the latest settled `turn_end` on `sid`'s branch."""
        records = self.read_branch(sid)
        end = next(
            (r for r in reversed(records) if entries.has(r.entry, "turn_end")),
            None,
        )
        if end is None:
            return {"usage": None, "pending_ask": None}
        turn_usage = entries.thaw(end.entry.get("usage"))
        pending_ask = (
            entries.thaw(end.entry.get("pending_ask"))
            if end.entry.get("outcome") == "blocked_on_approval"
            else None
        )
        return {"usage": turn_usage, "pending_ask": pending_ask}

    def _read_consistent_wait_state(self, sid):
        """Read memory state, SQLite metadata, and branch log consistently without
        holding `state.lock` across SQLite or disk I/O.

        Returns `(consistent, row, runner_active, has_queued, ask_row, records, log_error)`.
        Never returns a torn snapshot; when still changing after bounded retries,
        returns `(False, ...)`.
        """
        for _ in range(12):
            state = self.states.get(sid)
            if state is not None:
                with state.lock:
                    runner_before = state.runner
                    seq_before = state.last_record_seq
                    blocked_before = state.blocked
            else:
                runner_before = None
                seq_before = None
                blocked_before = False

            row = self.store.session(sid)
            if row is None:
                return True, None, False, False, None, None, None
            rev_before = int(row.get("summary_revision") or 0)
            has_queued = self.store.has_queued(sid)
            ask_row = self.store.open_ask(sid)
            log_error = None
            try:
                records = self.read_branch(sid)
            except (DamagedLog, *timeline.UNOPENABLE_LOG_ERRORS) as exc:
                records = None
                log_error = exc

            state_after = self.states.get(sid)
            if state_after is not None:
                with state_after.lock:
                    runner_after = state_after.runner
                    seq_after = state_after.last_record_seq
                    blocked_after = state_after.blocked
            else:
                runner_after = None
                seq_after = None
                blocked_after = False
            row_after = self.store.session(sid)
            if row_after is None:
                return True, None, False, False, None, None, None
            rev_after = int(row_after.get("summary_revision") or 0)

            if (
                runner_before is runner_after
                and seq_before == seq_after
                and blocked_before == blocked_after
                and rev_before == rev_after
            ):
                return (
                    True,
                    row_after,
                    runner_after is not None,
                    has_queued,
                    ask_row,
                    records,
                    log_error,
                )
        return False, None, False, False, None, None, None

    @staticmethod
    def _derive_session_status_and_reply(
        row, records, open_ask, *, runner_active, has_queued,
        has_user_input_after_last_end=False, service_busy=False,
    ):
        """Derive `(status, reply_obj, last_end)` consistently from durable records + live state."""
        last_end = next(
            (
                r for r in reversed(records)
                if entries.has(r.entry, "turn_end") or entries.has(r.entry, "history_end")
            ),
            None,
        )
        has_unfinished = bool(timeline.unfinished_turn(records))
        is_busy = runner_active or has_queued or service_busy
        if open_ask is not None:
            return "waiting_for_approval", None, last_end
        if has_unfinished or service_busy:
            return "running", None, last_end
        if has_user_input_after_last_end:
            return ("running" if is_busy else "idle"), None, last_end
        # If the latest turn already wrote `turn_end` with no newer turn input or
        # queued inbox item, report its settled terminal status even during the
        # runner thread's microsecond teardown tail.
        if last_end is not None and not has_queued:
            return (
                _status_from_turn_end(last_end.entry, row["state"]),
                _extract_turn_reply(last_end.entry),
                last_end,
            )
        if is_busy:
            return "running", None, last_end
        if last_end is not None:
            return (
                _status_from_turn_end(last_end.entry, row["state"]),
                _extract_turn_reply(last_end.entry),
                last_end,
            )
        if row["state"] == "failed":
            return "failed", None, last_end
        return "idle", None, last_end

    def read_session_snapshot(self, sid, after=0, limit=50, before=None):
        """Consistent single-snapshot read for `session/read`: returns paginated
        records alongside `tail_seq`, live `status`, latest `reply`, `usage`,
        `pending_ask`, and `git_state_error`."""
        snapshot, _, records, _ = self.session_snapshot(sid)
        filtered = [
            r for r in replay.transcript(records)
            if not entries.has(r.entry, "private_continuation")
            and r.seq > after and (before is None or r.seq < before)
        ]
        earlier_count = 0
        if limit is not None and len(filtered) > limit:
            earlier_count = len(filtered) - limit
            filtered = filtered[earlier_count:]
        shown = [
            wire for rec, origin in self.record_sessions(sid, filtered)
            if (wire := replies.record(rec, session=origin)) is not None
        ]

        return {**snapshot, "records": shown, "earlier_count": earlier_count}

    def session_snapshot(self, sid, *, turn=None):
        """One view of the active timeline for both session pages and agent receipts."""
        consistent = False
        row = None
        runner_active = False
        has_queued = False
        ask_row = None
        records = ()
        log_error = None
        for attempt in range(4):
            consistent, row, runner_active, has_queued, ask_row, records, log_error = (
                self._read_consistent_wait_state(sid)
            )
            if consistent:
                break
            if attempt < 3:
                time.sleep(0.002)
        if not consistent:
            row = self.store.session(sid)
            if row is None:
                raise Refused(f"no session {sid!r}")
            state = self.states.get(sid)
            runner_active = state is not None and state.runner is not None
            has_queued = self.store.has_queued(sid)
            ask_row = self.store.open_ask(sid)
            records = self.read_branch(sid)
            log_error = None
        if row is None:
            raise Refused(f"no session {sid!r}")
        if log_error is not None:
            raise Refused(str(log_error)) from None

        # Reconcile open_ask against the read branch so an already-closed ask can
        # never appear as waiting_for_approval alongside a terminal answer/turn_end.
        if turn is not None and ask_row is not None and ask_row["turn"] != turn:
            ask_row = None
        if ask_row is not None:
            parked = timeline.parked_ask(
                records if ask_row.get("turn") == sid else timeline.unfinished_turn(records),
                current_turn=True,
            )
            if parked is None or parked.entry.id != ask_row["id"]:
                ask_row = None

        tail_seq = records[-1].seq if records else 0
        open_ask = None if ask_row is None else replies.ask_row(ask_row)
        service_busy = any(service.session_busy(sid) for service in self.services.values())
        status, reply_obj, last_end = self._derive_session_status_and_reply(
            row, records, open_ask,
            runner_active=runner_active, has_queued=has_queued,
            service_busy=service_busy,
        )
        if turn is not None:
            # A queued run owns its own completion, even after the next run has begun.
            matched = next((record for record in reversed(records)
                            if entries.has(record.entry, "turn_end") and record.entry.get("inbox") == turn), None)
            if matched is not None:
                last_end = matched
                status = _status_from_turn_end(matched.entry, row["state"])
                reply_obj = _extract_turn_reply(matched.entry)
                tail_seq = matched.seq
                records = [record for record in records if record.seq <= tail_seq]
            elif not open_ask:
                status, reply_obj, last_end = "running", None, None
        turn_usage = (
            entries.thaw(last_end.entry.get("usage"))
            if last_end is not None and status != "running"
            else None
        )
        if status == "waiting_for_approval" and open_ask is not None:
            pending_ask = dict(open_ask)
            ask_entry = next(
                (
                    r.entry for r in reversed(records)
                    if entries.has(r.entry, "ask") and r.entry.id == open_ask.get("id")
                ),
                None,
            )
            if ask_entry is not None:
                pending_ask["requires_user"] = attribution.requires_user(ask_entry)
        elif (
            status == "blocked_on_approval"
            and last_end is not None
            and last_end.entry.get("outcome") == "blocked_on_approval"
        ):
            pending_ask = entries.thaw(last_end.entry.get("pending_ask"))
        else:
            pending_ask = None

        git_state_error = (
            last_end.entry.get("git_state_error")
            if last_end is not None and status != "running"
            else None
        )
        return {
            "tail_seq": tail_seq,
            "status": status,
            "reply": reply_obj,
            "usage": turn_usage,
            "pending_ask": pending_ask,
            "git_state_error": git_state_error,
        }, row, records, last_end

    def wait_session_snapshot(self, sid, after_seq=None, wait_for="turn_settled"):
        """Evaluate whether `sid` satisfies `(after_seq, wait_for)` and build its wait snapshot.

        Returns `(is_ready, snapshot_or_None)`. Never holds `state.lock` across SQLite, disk,
        or git I/O, and never emits a torn snapshot.
        """
        cursor = 0 if after_seq is None else int(after_seq)
        consistent, row, runner_active, has_queued, ask_row, records, log_error = (
            self._read_consistent_wait_state(sid)
        )
        if not consistent:
            # Re-notify so WaitRegistry re-evaluates cleanly once the concurrent
            # transition finishes instead of returning a torn snapshot.
            self.watcher_hub._notify_waiters((sid,))
            return False, None
        if row is None:
            return True, {
                "session_id": sid,
                "status": "deleted",
                "seq": cursor,
                "last_actor": None,
                "reply": None,
                "pending_ask": None,
                "git_state": None,
                "git_state_error": None,
                "usage": None,
                "events": [],
            }
        if log_error is not None:
            return True, {
                "session_id": sid,
                "status": "failed",
                "seq": cursor,
                "last_actor": replies.session_row(row).get("commissioned_by"),
                "reply": None,
                "pending_ask": None,
                "git_state": None,
                "git_state_error": None,
                "usage": None,
                "events": [],
            }

        service_busy = any(service.session_busy(sid) for service in self.services.values())
        is_busy = runner_active or has_queued or service_busy
        open_ask = None if ask_row is None else replies.ask_row(ask_row)
        latest_seq = records[-1].seq if records else 0
        new_records = [r for r in records if r.seq > cursor]
        has_new_user_input = any(
            attribution.is_turn_input(r.entry)
            and attribution.is_user_actor(attribution.actor_of(r.entry))
            for r in new_records
        )
        has_unfinished = bool(timeline.unfinished_turn(records))

        if wait_for == "any_event":
            # Check raw branch tail so private durable records also advance seq and wake.
            is_ready = latest_seq > cursor
        else:
            has_new_turn_end = any(
                entries.has(r.entry, "turn_end") or entries.has(r.entry, "history_end")
                for r in new_records
            )
            has_new_ask = any(entries.has(r.entry, "ask") for r in new_records)
            # Wait for the runner to finish `let_go()` after writing `turn_end`
            # or parking an ask so follow-up commands (e.g. cleanup_worktree) never
            # race with the runner's teardown tail.
            settled_new_turn_end = has_new_turn_end and (not is_busy or has_unfinished)
            settled_open_ask = (
                open_ask is not None
                and not is_busy
                and (cursor == 0 or has_new_ask)
            )
            has_existing_terminal = (
                cursor == 0
                and not is_busy
                and not has_unfinished
                and (
                    any(
                        entries.has(r.entry, "turn_end") or entries.has(r.entry, "history_end")
                        for r in records
                    )
                    or open_ask is not None
                    or row["state"] == "failed"
                )
            )
            is_ready = (
                settled_new_turn_end
                or settled_open_ask
                or has_new_user_input
                or has_existing_terminal
            )

        if not is_ready:
            return False, None

        visible_after = [
            r for r in replay.transcript(records)
            if not entries.has(r.entry, "private_continuation") and r.seq > cursor
        ]
        wire_events = [
            wire for rec, origin in self.record_sessions(sid, visible_after)
            if (wire := replies.record(rec, session=origin)) is not None
        ]

        last_end_seq = next(
            (r.seq for r in reversed(records) if entries.has(r.entry, "turn_end")),
            0,
        )
        has_user_input_after_last_end = any(
            attribution.is_turn_input(r.entry)
            and attribution.is_user_actor(attribution.actor_of(r.entry))
            and r.seq > last_end_seq
            for r in new_records
        )
        status, reply_obj, last_end = self._derive_session_status_and_reply(
            row,
            records,
            open_ask,
            runner_active=runner_active,
            has_queued=has_queued,
            has_user_input_after_last_end=has_user_input_after_last_end,
            service_busy=service_busy,
        )

        last_actor = None
        for rec in reversed(records):
            actor = attribution.actor_of(rec.entry)
            if actor is not None:
                last_actor = actor.to_dict()
                break
        if last_actor is None:
            last_actor = replies.session_row(row).get("commissioned_by")

        turn_usage = (
            entries.thaw(last_end.entry.get("usage"))
            if last_end is not None and status != "running"
            else None
        )
        if open_ask is not None:
            pending_ask = dict(open_ask)
            ask_entry = next(
                (
                    r.entry for r in reversed(records)
                    if entries.has(r.entry, "ask") and r.entry.id == open_ask.get("id")
                ),
                None,
            )
            if ask_entry is not None:
                pending_ask["requires_user"] = attribution.requires_user(ask_entry)
        elif (
            last_end is not None
            and status == "blocked_on_approval"
            and last_end.entry.get("outcome") == "blocked_on_approval"
        ):
            pending_ask = entries.thaw(last_end.entry.get("pending_ask"))
        else:
            pending_ask = None

        git_state_error = (
            last_end.entry.get("git_state_error")
            if last_end is not None and status != "running"
            else None
        )
        git_state = (
            entries.thaw(last_end.entry.get("git_state"))
            if last_end is not None and status != "running"
            else None
        )
        # Preserve a recorded turn_end git_state_error without overwriting it
        # with a later live worktree probe.
        if git_state is None and git_state_error is None and status != "running":
            wt_svc = self.services.get("worktrees")
            if wt_svc is not None:
                extra = wt_svc.session_read_fields(sid)
                if extra:
                    git_state = extra.get("git_state")
                    git_state_error = extra.get("git_state_error")

        return True, {
            "session_id": sid,
            "status": status,
            "seq": latest_seq,
            "last_actor": last_actor,
            "reply": reply_obj,
            "pending_ask": pending_ask,
            "git_state": git_state,
            "git_state_error": git_state_error,
            "usage": turn_usage,
            "events": wire_events,
        }

    def evaluate_wait_sessions(self, entries_list, wait_for="turn_settled"):
        """Return ready session snapshots for `(session_id, after_seq)` pairs."""
        ready = []
        for sid, after_seq in entries_list:
            is_ready, snapshot = self.wait_session_snapshot(
                sid, after_seq=after_seq, wait_for=wait_for,
            )
            if is_ready and snapshot is not None:
                ready.append(snapshot)
        return ready

    def runs_with(self, sid):
        """What the session's next turn runs with: its core columns, its
        logged switchable settings, and any pending switch."""
        row = self.store.session(sid)
        if row is None:
            raise Refused(f"no session {sid!r}")
        config = self.config()
        now = {
            name: config.get(name, settings.DEFAULTS.get(name))
            for name in timeline.SWITCHABLE
            if name not in COLUMNS
        }
        logged = self.logged_switches(sid)
        now.update(logged)
        now.update(pending_switch(row))
        now.update({name: row[name] for name in COLUMNS})
        for name in timeline.SWITCHABLE:
            setting = settings.BY_NAME.get(name)
            if (now.get(name) is None and setting is not None
                    and setting.none_means_default):
                now[name] = setting.default
        pins = {name: now[name] for name in timeline.SWITCHABLE}
        if row.get("confinement") is not None:
            pins["confinement"] = row["confinement"]
        return pins

    def pending_switches(self, sid, row=None):
        """What a running or waiting turn holds from before a `set`: those
        values change when its next turn starts."""
        row = row or self.store.session(sid)
        if not row or not row["switch"]:
            return []
        if row["state"] not in ("running", "waiting"):
            return []
        switch = pending_switch(row)
        return [name for name in timeline.SWITCHABLE if name in switch]

    def sessions(self, archived=None, workspace=None, project_id=None, state=None, limit=None):
        """The session list, each with its open ask's question, whether it has
        news the user hasn't seen, and what the services add (the jobs: its
        running ones). `archived`: None for all, or only those archived (True)
        or not (False); `workspace`: only the sessions in exactly that
        folder; `project_id`: only that project's (or 'unassigned'); `state`:
        only sessions matching that lifecycle state; `limit`: max rows."""
        return self.sessions_snapshot(
            archived, workspace, project_id=project_id, state=state, limit=limit,
        )[1]

    def copy_row(self, row):
        copied = dict(row)
        for key, value in copied.items():
            if not isinstance(value, (dict, list)):
                continue
            if key == "pending" and type(value) is list:
                copied[key] = list(value)
            elif key == "commissioned_by" and type(value) is dict:
                copied[key] = dict(value)
            else:
                copied[key] = copy.deepcopy(value)
        return copied

    def sessions_snapshot(self, archived=None, workspace=None, min_version=None,
                          project_id=None, state=None, limit=None):
        """Return `(version, sorted_rows)` from the incrementally refreshed
        session-list cache, filtered by `(archived, workspace, project_id, state, limit)`."""
        self.ensure_list_cache(min_version)
        with self.list_cache_lock:
            version = self.list_cache_version
            rows = [
                self.copy_row(row) for row in self.list_cache_rows.values()
                if (archived is None or row["archived"] == archived)
                and (workspace is None or row["workspace"] == workspace)
                and matches_project_filter(row, project_id)
                and matches_state_filter(row, state)
            ]
        rows.sort(key=lambda row: row["sort_order"], reverse=True)
        if limit is not None:
            rows = rows[:limit]
        return version, rows

    def session_rows_for(self, sids, min_version=None):
        """Return `{sid: row_or_None}` for the named sessions from the
        incrementally refreshed cache."""
        self.ensure_list_cache(min_version)
        with self.list_cache_lock:
            return {
                sid: (
                    self.copy_row(row)
                    if (row := self.list_cache_rows.get(sid)) is not None
                    else None
                )
                for sid in sids
            }

    def ensure_list_cache(self, min_version=None):
        """Refresh only the sessions changed since `list_cache_version` (or do
        a full build on cold start or ring-buffer overflow) until the cache
        reaches at least `min_version` (default: current `list_version`)."""
        want = self.list_version if min_version is None else min_version
        with self.list_cache_lock:
            cached_ver = self.list_cache_version
            if cached_ver is not None and cached_ver >= want:
                return cached_ver
        with self.list_build_lock:
            while True:
                with self.list_cache_lock:
                    cached_ver = self.list_cache_version
                    if cached_ver is not None and cached_ver >= want:
                        return cached_ver
                if cached_ver is None:
                    target = self.list_version
                    built = self._build_rows_map(None)
                    with self.list_cache_lock:
                        self.list_cache_rows = built
                        self.list_cache_version = target
                        if target >= want:
                            return target
                else:
                    target, touched = self.watcher_hub.list_changes_since(cached_ver)
                    if touched is None:
                        built = self._build_rows_map(None)
                        with self.list_cache_lock:
                            self.list_cache_rows = built
                            self.list_cache_version = target
                            if target >= want:
                                return target
                    elif not touched:
                        with self.list_cache_lock:
                            self.list_cache_version = max(cached_ver, target)
                            if self.list_cache_version >= want:
                                return self.list_cache_version
                    else:
                        updated = self._build_rows_map(touched)
                        with self.list_cache_lock:
                            for sid in touched:
                                if sid in updated:
                                    self.list_cache_rows[sid] = updated[sid]
                                else:
                                    self.list_cache_rows.pop(sid, None)
                            self.list_cache_version = target
                            if target >= want:
                                return target

    def _build_rows_map(self, sids=None):
        if sids is None:
            stored = self.store.sessions()
            asks = {a["session"]: a for a in self.store.open_asks()}
        else:
            stored = self.store.sessions_by_ids(sids)
            asks = {a["session"]: a for a in self.store.open_asks_for(sids)}
        rows = [
            replies.session_row(
                row, asks.get(row["id"]), self.pending_switches(row["id"], row),
            )
            for row in stored
        ]
        if rows:
            for service in self.services.values():
                service.annotate(rows)
        return {row["id"]: row for row in rows}

    def mark_seen(self, sid, seq):
        """The user has seen the session up to `seq`: it is the one they last
        worked in (OpenCode's `viewed`)."""
        if self.store.session(sid) is None:
            raise Refused(f"no session {sid!r}")
        self.store.mark_seen(sid, seq)

    def last(self):
        return self.store.last_seen()

    def rename(self, sid, text):
        if self.store.session(sid) is None:
            raise Refused(f"no session {sid!r}")
        with self.state(sid).lock:
            if self.store.session(sid) is None:
                raise Refused(f"no session {sid!r}")
            if not text.strip():
                raise Refused("a title can't be empty")
            self.store.update_session(sid, title=title(text))

    def archive(self, sid, archived=True, *, branch=False):
        """A single conversation can be hidden while running. Archiving a branch
        checks the whole tree at the same commit boundary, keeping its logs and checkouts.
        """
        if type(branch) is not bool:
            raise Refused("branch must be a boolean.")

        def change(db):
            if not self.store.session(sid):
                raise Refused(f"no session {sid!r}")
            targets = agent_scope.branch(db, sid) if branch else [sid]
            if branch and archived:
                jobs = self.services.get("jobs")
                for member, seen in observations.snapshot(self, targets).items():
                    if (not seen.settled or seen.ask or seen.queued
                            or self.is_stopping_tree(member, db=db)
                            or (jobs and jobs.settled(member)["jobs"])):
                        raise Refused(f"{member} still has active work or a pending question.")
            db.executemany("UPDATE sessions SET archived=? WHERE id=?",
                           [(int(archived), member) for member in targets])
            return len(targets)

        return self.store.write(change)

    def rewind_points(self, sid):
        """The user's own messages on the conversation's current branch that
        start a turn, newest first: where a rewind or a fork begins. A
        session ZERO started has none in what it copied from its parent: a
        rewind there would leave its task behind."""
        if self.store.session(sid) is None:
            raise Refused(f"no session {sid!r}")
        records = self.read_branch(sid)
        after = self.copied_to(sid)
        found = []
        for r in reversed(timeline.rewind_points(records)):
            if r.seq <= after:
                continue
            text = entries.text(r.entry)
            label = text if text.strip() else (self.message_label(r.entry) or text)
            item = {"seq": r.seq, "time": r.time, "text": label}
            if restored := self.message_restore(r.entry):
                item.update(restored)
            found.append(item)
        return found

    def copied_to(self, sid):
        """The last record a session ZERO started copied from its parent (a
        subagent's fork), else 0: its rewind points start after it."""
        if self.store.session(sid).get("started_by") != "zero":
            return 0
        head = self.read_header(sid)
        return attribution.copied_through(head)

    def refuse_copied(self, sid, seq):
        """Refused for a record a subagent copied from its parent."""
        if seq <= self.copied_to(sid):
            raise Refused(f"record {seq} is in what this session copied from "
                          "the session that started it; its rewind points "
                          "start after its task")

    def carried_switch(self, sid, before, after):
        """What the part of branch `before` that branch `after` lacks had
        changed of what the session runs with (mode, model, workspace,
        thinking effort), as it stands now (its row), and a switch still to
        come: a switch for the next turn, so a rewind or a fork goes on as
        the user left it, and tells the model so."""
        row = self.store.session(sid)
        pending = pending_switch(row)
        old, new = timeline.running_with(before), timeline.running_with(after)
        now = {**old, **{name: row[name] for name in COLUMNS}}
        changed = {name: now[name] for name in timeline.SWITCHABLE
                   if name in now and old.get(name) != new.get(name)}
        return {**changed, **pending}

    @contextmanager
    def held(self, sid, busy, states=()):
        """The session held as its runner, as a compaction holds it, so no
        turn starts while slow work on it (a harness built, files moved to
        the trash) runs outside the runtime's lock, and the services are
        asked outside it too (design rule 12). Refused with `busy` while a
        turn of it runs or waits to start, or its row is in `states`; a
        message admitted meanwhile starts its turn after."""
        if self.store.session(sid) is None:
            raise Refused(f"no session {sid!r}")
        state = self.state(sid)
        with state.lock:
            row = self.store.session(sid)
            if row is None:
                raise Refused(f"no session {sid!r}")
            if (state.runner is not None or self.store.has_queued(sid)
                    or row["state"] in states):
                raise Refused(busy)
            self.hold_runner(state, threading.current_thread())
        try:
            yield row
        finally:
            with state.lock:
                self.let_go(state, leaving=False)
            self.session_released(sid)
            if self.started:
                self.dispatch(sid)

    def branch_for_edit(self, sid, log):
        state = self.states.get(sid)
        if state is not None and state.blocked:
            raise Refused("This session's log is blocked.")
        try:
            records = log.records()
            if not records or not entries.has(records[0].entry, "header"):
                raise Refused("this session has no log to edit")
            if log.has_torn_tail():
                raise DamagedLog(f"torn session log at {log.path}")
            return log.branch()
        except (DamagedLog, *timeline.UNOPENABLE_LOG_ERRORS) as error:
            raise Refused(str(error)) from None

    def rewind(self, sid, seq):
        """Go back to before the user's message `seq` on the current branch
        (core/loop.py's Session.rewind): what came after is left behind,
        kept in the log, and the files and memory stay as they are. Refused
        while anything of the session runs or waits to. Returns the rewind's
        record and the message's text, for the user's input."""
        busy = ("a turn is running or waiting in this session; rewind once "
                "it ends")
        with self.held(sid, busy, states=("running", "waiting")):
            for service in self.services.values():
                why = service.refuse_rewind(sid)
                if why:
                    raise Refused(why)
            lock = self.session_lock(sid)
            log = self.log(sid, lock)
            self.branch_for_edit(sid, log)
            try:
                lock.acquire()
            except Busy as error:
                raise Refused(str(error)) from None
            try:
                before = self.branch_for_edit(sid, log)
                self.refuse_copied(sid, seq)
                try:
                    session = self.harness(sid, log)
                except Exception:
                    # A rewind calls no model: a session whose own can't be
                    # built now (its server gone, no key) rewinds with no
                    # hooks, its note without their lines; a harness kept
                    # from before is built again from the log at its next use
                    self.state(sid).clear_harness()
                    session = Session(None, [], "", log, {})
                try:
                    self.state(sid).checked_log_stamp = None
                    record, left = session.rewind(seq)
                except ValueError as error:
                    raise Refused(str(error)) from None
                switch = self.carried_switch(sid, before, log.branch())
                self.store.update_session(
                    sid, switch=json.dumps(switch) if switch else None
                )
            finally:
                lock.release()
        restored = self.message_restore(left[0].entry)
        return {"rewind": record, "text": entries.text(left[0].entry), **restored}

    def _prepare_fork_copy(self, sid, *, seq=None, fork_seq=None, default_to_settled=False):
        """Validate fork point (`seq` exclusive OR `fork_seq` inclusive) and return copied prefix."""
        if seq is not None and fork_seq is not None:
            raise Refused("Specify either seq (exclusive) or fork_seq (inclusive), not both.")
        info = self.store.session(sid)
        if info is None:
            raise Refused(f"no session {sid!r}")
        self.check_refuse_fork(sid, info=info)
        records = self.branch_for_edit(sid, self.read_log(sid))
        if fork_seq is not None:
            if type(fork_seq) is not int or fork_seq < 1:
                raise Refused("fork_seq must be a positive integer.")
            match_idx = next((i for i, r in enumerate(records) if r.seq == fork_seq), None)
            if match_idx is None:
                raise Refused(
                    f"Record seq {fork_seq} is not on the current branch of session {sid}."
                )
            under_way = timeline.unfinished_turn(records)
            if under_way and fork_seq >= under_way[0].seq:
                raise Refused(
                    "Cannot fork inside an unfinished turn; choose a settled record "
                    "or wait for the turn to end."
                )
            copied = records[: match_idx + 1]
            if timeline.unfinished_turn(copied):
                raise Refused(
                    "Cannot fork inside an unfinished turn; choose a settled record "
                    "(such as turn_end)."
                )
            left = records[match_idx + 1:]
            went_on = (
                {
                    "effects": "".join(
                        service.fork_effects(sid, left) for service in self.services.values()
                    )
                }
                if left
                else None
            )
            return info, records, copied, went_on, "", {}
        if seq is None:
            state = self.states.get(sid)
            under_way = timeline.unfinished_turn(records)
            active = (
                (state is not None and state.runner is not None)
                or info["state"] in ("running", "waiting")
                or bool(under_way)
            )
            if active:
                if default_to_settled:
                    settled = (
                        records[: records.index(under_way[0])]
                        if under_way
                        else records
                    )
                    if any(entries.has(r.entry, "turn_end") for r in settled):
                        left = records[len(settled):]
                        went_on = (
                            {
                                "effects": "".join(
                                    service.fork_effects(sid, left)
                                    for service in self.services.values()
                                )
                            }
                            if left
                            else None
                        )
                        return info, records, settled, went_on, "", {}
                raise Refused("its last turn hasn't ended; fork from one of the "
                              "user's messages, or once it ends")
            return info, records, records, None, "", {}
        self.refuse_copied(sid, seq)
        try:
            _, left = timeline.left_behind_by(records, seq)
        except ValueError as error:
            raise Refused(str(error)) from None
        copied = records[: records.index(left[0])]
        text = entries.text(left[0].entry)
        restored = self.message_restore(left[0].entry)
        went_on = {"effects": "".join(
            service.fork_effects(sid, left) for service in self.services.values()
        )}
        return info, records, copied, went_on, text, restored

    def fork(self, sid, seq=None, source="user", *, fork_seq=None, principal=None,
             commit_reply=None):
        """A new session from this one's conversation: exclusive up to before `seq`,
        inclusive through `fork_seq`, or all settled records when both are None."""
        info, records, copied, went_on, text, restored = self._prepare_fork_copy(
            sid, seq=seq, fork_seq=fork_seq,
        )
        if problem := check_execution(
            principal, mode=info["mode"], network=info["network"], context="session/fork",
        ):
            raise Refused(problem)
        row_fields = {"title": info["title"], "source": source, "started_by": "user"}
        if principal is not None:
            row_fields["commissioned_by"] = principal.actor.to_dict()

        def _commit_fork_reply(db, child_id):
            if commit_reply is None:
                return
            raw_row = db.execute("SELECT * FROM sessions WHERE id = ?", (child_id,)).fetchone()
            if raw_row is None:
                return
            row_dict = replies.session_row(dict(raw_row))
            for service in self.services.values():
                service.annotate([row_dict])
            commit_reply(db, {"ok": True, "session": row_dict, "text": text, **restored})

        new = self.copy_session(
            sid, info, records, copied, went_on, row_fields,
            after_fork_rows=_commit_fork_reply if commit_reply is not None else None,
        )
        row = replies.session_row(self.store.session(new))
        for service in self.services.values():
            service.annotate([row])
        return {"session": row, "text": text, **restored}

    def fork_finished(self, sid, title, source, rows_beside=None, *,
                      mode=None, network=None, model=None, workspace=None,
                      thinking_effort=..., pins=None, confinement=...,
                      switches=None, parent_row=None,
                      extra_header_fields=None, fork_seq=None, lifecycle_parent=None, preallocated_sid=None):
        """A new session from this one's finished turns: its current branch
        up to the start of the turn under way (all of it, when none is), as
        `fork` copies; ZERO's, a subagent's fork made mid-turn (DSH's "the
        parent's completed conversation turns"). `rows_beside(db, id, parent=...)`:
        rows its maker writes in the same transaction as its own (a subagent's).
        Returns the new session's id."""
        info = parent_row if parent_row is not None else self.store.session(sid)
        if info is None:
            raise Refused(f"no session {sid!r}")
        went_on = None
        if fork_seq is not None:
            info, records, copied, went_on, _, _ = self._prepare_fork_copy(
                sid, fork_seq=fork_seq, default_to_settled=True,
            )
        else:
            records = self.branch_for_edit(sid, self.read_log(sid))
            under_way = timeline.unfinished_turn(records)
            copied = records[: len(records) - len(under_way)]
            if not copied:
                raise Refused("This session has no finished context to fork.")
        if rows_beside is not None:
            rows_beside = partial(rows_beside, parent=info)
        parent = timeline.running_with(records)
        effective_mode = self.check_mode(mode or parent["mode"])
        effective_network = network or parent["network"]
        effective_confinement = (
            info.get("confinement") if confinement is ... else confinement
        )
        if effective_confinement == "workspace-only" and effective_mode == "readOnly":
            effective_confinement = "read-only"
        row = {
            "title": title, "source": source, "started_by": "zero",
            "mode": effective_mode, "network": effective_network,
            "confinement": effective_confinement,
        }
        if model is not None:
            row["model"] = model
        if workspace is not None:
            row["workspace"] = workspace
        if pins is not None:
            row["pins"] = pins
        extra_switches = dict(switches or {})
        if thinking_effort is not ...:
            extra_switches["thinking_effort"] = check_switchable(
                "thinking_effort", thinking_effort,
            )
        return self.copy_session(
            sid, info, records, copied, went_on, {**row, "parent": lifecycle_parent or sid}, rows_beside,
            extra_switches=extra_switches, preallocated_sid=preallocated_sid,
            extra_header_fields=extra_header_fields,
        )

    def build_fork_plan(
        self, sid, info, records, copied, went_on, row, *,
        extra_switches=None, extra_header_fields=None,
    ):
        """Build the child session row, header row, and fork header entry for a fork."""
        made = datetime.now().astimezone()
        switch = self.carried_switch(sid, records, copied)
        if extra_switches:
            switch.update(extra_switches)
        copied_settings = timeline.running_with(copied)
        for name in ("mode", "network", "model", "workspace"):
            if name in row:
                if row[name] == copied_settings.get(name):
                    switch.pop(name, None)
                else:
                    switch[name] = row[name]
        parent_pins = _parse_pins(info.get("pins"))
        if row.get("started_by") == "user" and "pins" not in row:
            parent_pins.pop("agent", None)
            parent_pins.pop("frame", None)
        child_pins = row.get("pins") if "pins" in row else (parent_pins or None)
        full = {
            **{name: info[name] for name in COLUMNS}, **row,
            "workspace": row.get("workspace", info["workspace"]),
            "confinement": row.get("confinement", info.get("confinement")),
            "commissioned_by": row.get("commissioned_by", info.get("commissioned_by")),
            **({"pins": child_pins} if child_pins is not None else {}),
            "switch": json.dumps(switch) if switch else None, "parent": row.get("parent", sid),
            "seen_seq": copied[-1].seq, "created_at": made.timestamp(),
        }
        earlier = copied[0].entry.get("forked_from") or {}
        cutoff = copied[-1]

        def verified_header(ancestor):
            found = self.read_verified_records(ancestor)
            return found[0] if found else None

        cutoffs = attribution.ancestor_cutoffs(
            sid, copied[0], verified_header, self.read_verified_records,
        )
        trims_copy = cutoff.seq < attribution.copied_through(copied[0])
        source_ids = (
            {r.seq: r.entry.id for r in self.read_verified_records(sid)}
            if trims_copy else {}
        )
        earlier_cutoffs = dict(earlier.get("ancestor_cutoffs") or {})
        if isinstance(earlier.get("session"), str) and type(earlier.get("seq")) is int:
            earlier_cutoffs.setdefault(earlier["session"], earlier["seq"])
        earlier_ids = dict(earlier.get("ancestor_cutoff_ids") or {})
        if isinstance(earlier.get("session"), str) and (
            point := entries.linked_to(copied[0].entry, "forked_from")
        ):
            earlier_ids.setdefault(earlier["session"], point)
        cutoff_ids = {sid: cutoff.entry.id}
        for ancestor, end in cutoffs.items():
            identity = earlier_ids.get(ancestor) if end == earlier_cutoffs.get(ancestor) else None
            if trims_copy and end > cutoff.seq and (identity is None or source_ids.get(end) == identity):
                # A cutoff in an ancestor's earlier log can survive a local reset of seqs.
                cutoffs[ancestor] = cutoff.seq
                if identity is not None:
                    identity = cutoff.entry.id
            if identity is not None:
                cutoff_ids[ancestor] = identity
        forked_from = {
            "session": sid, "seq": cutoff.seq, "title": info["title"],
            "time": made.isoformat(timespec="seconds"),
            # Every session it came from, the parent first: their saved
            # outputs, which its copied context names, stay readable
            "ancestors": [sid, *earlier.get("ancestors", [])],
            "ancestor_cutoffs": {sid: cutoff.seq, **cutoffs},
            "ancestor_cutoff_ids": cutoff_ids,
            "started_by": row["started_by"],
            **({"went_on": went_on} if went_on else {}),
        }
        full["forked_from"] = forked_from
        return full, forked_from

    def stage_fork_log(self, parent_sid, child_sid, copied, header):
        """Stage a fork's JSONL log to a temp path until SQLite commits."""
        final_path = self.paths.sessions / f"{child_sid}.jsonl"
        staged_path = self.paths.sessions / f".{child_sid}.fork.tmp"
        if final_path.exists():
            raise FileExistsError(f"{final_path} already exists")
        copied_for_child = list(copied)
        for service in self.services.values():
            copied_for_child = service.rewrite_fork_records(
                parent_sid, child_sid, copied_for_child,
            )
        parent_records = self.with_origins(parent_sid, copied_for_child)
        next(parent_records)
        write_copy(staged_path, [header, *parent_records])
        return staged_path, final_path, copied_for_child

    def copy_session(self, sid, info, records, copied, went_on, row,
                     rows_beside=None, *, extra_switches=None,
                     extra_header_fields=None, after_fork_rows=None,
                     on_commit=None, preallocated_sid=None, pre_commit_guard=None):
        """Write a fork: `copied` (the start of branch `records`) into a staged
        log promoted atomically after SQLite commits, its header naming where it
        came from and what the parent did past it (`went_on`), and its row."""
        full, forked_from = self.build_fork_plan(
            sid, info, records, copied, went_on, row,
            extra_switches=extra_switches,
            extra_header_fields=extra_header_fields,
        )
        new = None
        staged_path = None
        final_path = None
        copied_for_child = None
        guard = pre_commit_guard() if pre_commit_guard is not None else nullcontext()
        with guard, self.membership_guard():
            self.check_refuse_fork(sid, info=info)
            # Capture parent-derived header fields once so the fork log and SQLite mirror agree.
            fork_row = self.fork_header_row_for(
                sid, full, extra_fields=extra_header_fields,
            )
            header = fork_header(
                copied[0], copied[-1].entry, forked_from, fork_row,
            )
            for tries in range(1, ID_TRIES + 1):
                candidate = preallocated_sid or new_id()
                try:
                    staged_path, final_path, copied_for_child = self.stage_fork_log(
                        sid, candidate, copied, header,
                    )
                except FileExistsError:
                    if preallocated_sid:
                        raise
                    continue

                def fork_rows(db, child_id):
                    if rows_beside is not None:
                        rows_beside(db, child_id)
                    for service in self.services.values():
                        service.session_forked(
                            db, sid, child_id, copied_for_child, header_row=fork_row,
                        )
                    if after_fork_rows is not None:
                        after_fork_rows(db, child_id)

                try:
                    self.store.add_session(candidate, full, fork_rows)
                except sqlite3.IntegrityError:
                    staged_path.unlink(missing_ok=True)
                    if preallocated_sid or tries == ID_TRIES:
                        raise
                    continue
                except BaseException:
                    staged_path.unlink(missing_ok=True)
                    raise
                new = candidate
                if on_commit is not None:
                    on_commit()
                break
        if new is None:
            raise FileExistsError(f"{ID_TRIES} new session ids were all taken")
        # Promote the staged log and run after_fork I/O strictly outside membership_guard.
        zero_paths.promote_file(staged_path, final_path)
        for service in self.services.values():
            try:
                service.after_fork(new, copied_for_child)
            except OSError:
                traceback.print_exc()
        return new

    def new_child(self, sid, title, source, rows_beside=None,
                  mode=None, model=None, *, network=None, workspace=None,
                  parent_log=None, thinking_effort=..., pins=None,
                  confinement=..., switches=None, parent_row=None, preallocated_sid=None):
        """A new session under this one, its log empty: the same workspace,
        mode and model unless explicitly selected, and the thinking effort
        the parent runs with, which its first turn takes as a switch.
        `rows_beside(db, id, parent=...)`: rows its maker writes in the transaction
        as its own. An in-process parent can supply the log its turn owns.
        Returns the child's ID."""
        info = parent_row if parent_row is not None else self.store.session(sid)
        if info is None:
            raise Refused(f"no session {sid!r}")
        parent = self.logged_switches(sid, parent_log)
        permissions = parent or info
        effort = parent.get("thinking_effort")
        parent_model = parent.get("model") or info["model"]
        child_model = model or info["model"]
        if thinking_effort is not ...:
            effort = check_switchable("thinking_effort", thinking_effort)
        elif child_model != parent_model and effort not in (None, "default"):
            models = self.services.get("models")
            if models and models.effort_support(child_model, effort, tools=True) is False:
                effort = "default"
        effective_mode = self.check_mode(mode or permissions["mode"])
        effective_network = network or permissions["network"]
        effective_confinement = (
            info.get("confinement") if confinement is ... else confinement
        )
        if effective_confinement == "workspace-only" and effective_mode == "readOnly":
            effective_confinement = "read-only"
        child_switch = dict(switches or {})
        if effort is not None:
            child_switch["thinking_effort"] = effort
        child_pins = pins if pins is not None else (_parse_pins(info.get("pins")) or None)
        row = {
            "title": title, "source": source, "model": child_model,
            "mode": effective_mode,
            "network": effective_network,
            "workspace": workspace or info["workspace"],
            "switch": json.dumps(child_switch) if child_switch else None,
            "confinement": effective_confinement,
            "commissioned_by": info.get("commissioned_by"),
            **({"pins": child_pins} if child_pins is not None else {}),
            "parent": sid, "started_by": "zero", "forked_from": {},
        }
        if rows_beside is not None:
            rows_beside = partial(rows_beside, parent=info)
        with self.membership_guard():
            self.check_refuse_fork(sid, info=info)
            for tries in range(1, ID_TRIES + 1):
                new = preallocated_sid or new_id()
                try:
                    self.store.add_session(new, row, rows_beside)
                except sqlite3.IntegrityError:
                    if preallocated_sid or tries == ID_TRIES:
                        raise
                    continue
                return new

    def delete(self, sid):
        """Move the session's log and its services' files (the jobs' output) to
        the trash, then forget its rows. Refused while anything of it runs or
        waits to."""
        services = list(self.services.values())
        with ExitStack() as reserved:
            for service in services:
                reserved.enter_context(service.reserve_delete(sid))
            with self.held(sid, "a turn is running in this session; stop it first"):
                for service in services:
                    why = service.refuse_delete(sid)
                    if why:
                        raise Refused(why)
                lock = self.session_lock(sid)
                try:
                    lock.acquire()
                except Busy as error:
                    raise Refused(str(error)) from None
                try:
                    for service in services:
                        service.before_trash(sid)
                    files = [self.paths.sessions / f"{sid}.jsonl"]
                    for service in services:
                        files += service.session_files(sid)
                    self.state(sid).checked_log_stamp = None
                    where = trash.move(self.paths, files)
                    tables = [table for service in services for table in service.tables]
                    self.store.forget(sid, tables)
                finally:
                    lock.release()
        # What the server kept of it goes: its state (its watches told), its
        # scratch folder, and what each service kept (a reader of its log)
        self.forget_state(sid)
        forget = getattr(self.make_session, "forget", None)
        if forget is not None:
            forget(sid)
        for service in services:
            service.session_deleted(sid)
        (self.paths.locks / f"{sid}.lock").unlink(missing_ok=True)
        return where
