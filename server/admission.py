"""Inbox admission and routing to a session or its open ask."""

import copy
import hashlib
import json
import sqlite3
import threading
import time
import traceback
from contextlib import nullcontext
from dataclasses import dataclass, field
from pathlib import Path

import paths as zero_paths
import confinement as pin_rules
from core import attribution, entries, replies as reply_contract, timeline
from core.asking import NO, YES
from protocol import messages
from server import rebuild, replies
from server.idempotency import caller_scope, request_hash
from server import agent_scope
from server.services import Refused
from server.session_actions import (
    ID_TRIES,
    check_execution,
    _check_session_ceiling,
    _merge_policy_pins,
    _parse_pins,
    check_switchable,
    new_id,
    pending_switch,
    queue_switch,
    title,
    validate_policy_pins,
)
from server.store import ReplyUnavailable, UnknownSession
from sessions.entries import fork_header


def _owner_key(principal):
    """Canonical caller scope key for inbox and stop idempotency."""
    return caller_scope(principal)

WHEN_BUSY = ("steer", "queue")
# A harness note marks the request to continue.
CONTINUE = "[The user asked you to go on with the task.]"
# A harness note marks a non-user caller's request to continue.
CONTINUE_BY_ACTOR = "[{actor} asked you to continue from where the last turn stopped.]"


def continue_text(actor):
    """Factual harness note for a continue request, naming non-user actors."""
    if actor is None or attribution.is_user_actor(actor):
        return CONTINUE
    validated = attribution.validate_actor(actor)
    return CONTINUE_BY_ACTOR.format(actor=validated.label)


def _stop_fingerprint(sid, turn, decline_ask, principal, source, *, expected_seq=None):
    """Canonical fingerprint binding a stop id to its target, operation, source, and principal."""
    if principal is not None:
        principal_key = principal.owner_key
    else:
        actor = attribution.actor_from_source(source)
        principal_key = f"local:{actor.kind}:{actor.id}"
    body = json.dumps(
        {
            "sid": sid,
            "operation": "targeted" if turn is not None else "tree",
            "turn": turn,
            "decline_ask": decline_ask,
            "expected_seq": expected_seq,
            "principal": principal_key,
            "source": source,
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(body.encode()).hexdigest()[:32]


class _StopOperation:
    __slots__ = ("sid", "fingerprint", "done", "result", "error")

    def __init__(self, sid, fingerprint):
        self.sid = sid
        self.fingerprint = fingerprint
        self.done = threading.Event()
        self.result = None
        self.error = None


@dataclass
class Message:
    """A message from a client. `session` None starts a new session."""

    id: str
    text: str
    session: str | None = None
    mode: str | None = None
    model: str | None = None
    # A new session's thinking effort; None: config.toml's
    thinking_effort: str | None = None
    # Who sent it: each caller names itself (the CLI, terminal-<pid>)
    source: str = field(kw_only=True)
    # The ask this message replies to: the client marks a line typed at an
    # ask's prompt
    reply_to: str | None = None
    # One of the ask's choices, picked at the box: no consent check
    choice: str | None = None
    # A new session's workspace, an absolute folder; None means /
    workspace: str | None = None
    # While a turn runs: "steer" it, or "queue" as a follow-up after its answer
    when_busy: str = "steer"
    title: str | None = None
    network: str | None = None
    project_id: str | None = None
    project_id_explicit: bool = False
    # An in-process caller commissions a fresh session without a user present.
    unattended: bool = False
    expected_seq: int | None = None
    actor: dict | None = None
    worktree: bool | str | None = None
    fork_session_id: str | None = None
    fork_seq: int | None = None

    def request_fields(self):
        # Omitted permissions fields keep the pre-upgrade message identity.
        fields = dict(vars(self))
        if self.network is None:
            fields.pop("network")
        if not self.project_id_explicit and self.project_id is None:
            fields.pop("project_id")
            fields.pop("project_id_explicit")
        if not self.unattended:
            fields.pop("unattended")
        if self.expected_seq is None:
            fields.pop("expected_seq")
        if self.actor is None:
            fields.pop("actor")
        if self.worktree is None:
            fields.pop("worktree")
        if self.fork_session_id is None:
            fields.pop("fork_session_id")
        if self.fork_seq is None:
            fields.pop("fork_seq")
        return fields


def sent_before(row, message, digest):
    """What a message sent again gets, its id already in the inbox: the
    first's ack, nothing run again; refused when the id came with another
    message (its text, or the session it named)."""
    payload = json.loads(row["payload"])
    same = (row["kind"] == "user" and payload.get("text") == message.text
            and row["source"] == message.source
            and payload.get("reply_to") == message.reply_to
            and payload.get("choice") == message.choice
            and payload.get("request_hash") == digest
            and (message.session is None or message.session == row["session"]))
    if not same:
        raise Refused(f"message id {message.id!r} was used for another "
                      "message; a new message takes a new id")
    ack = {"admitted": False, "session": row["session"]}
    if payload.get("handled_as") is not None:
        ack["handled_as"] = payload["handled_as"]
    return ack


def picked(ask, payload):
    """The choice picked at an ask's box, if the reply is marked for that
    ask and the ask offers it; else None."""
    choice = payload.get("choice")
    entry = ask.entry
    offered = entry.get("choices") or [YES, NO]
    if payload.get("reply_to") != entry.id or choice not in offered:
        return None
    return choice


class Admission:
    def __init__(self, runtime):
        self.runtime = runtime
        self._stops_lock = threading.Lock()
        self._in_flight_stops = {}
        self._worktree_admit_lock = threading.Lock()
        self._in_flight_worktree_ids = {}

    def admit(self, message, extra=None, *, legacy_send=False, principal=None, claims=()):
        """Commit a message to the inbox, then return the ack: its session and
        its handled_as, what became of it. `extra`: payload fields."""
        runtime = self.runtime
        if not runtime.accepting:
            raise Refused("the server is shutting down; send it again once it's back")
        if message.when_busy not in WHEN_BUSY:
            raise Refused(f"when_busy is one of {WHEN_BUSY}")
        req_payload = {**message.request_fields(), "fields": extra or {}}
        digest = request_hash(req_payload, principal=principal)
        owner_key = _owner_key(principal)
        seen = runtime.store.inbox_row(message.id, owner_key=owner_key)
        if seen is not None:
            return self._sent_before(
                seen, message, digest,
            )
        if message.session is not None:
            for service in runtime.services.values():
                reply = service.answer_message(message, extra, principal, digest)
                if reply is not None:
                    return reply
        serialize_creation = message.session is None and (
            message.worktree not in (None, False)
            or message.fork_session_id is not None
        )
        if not serialize_creation:
            return self._admit_once(
                message,
                extra,
                digest=digest,
                claims=claims,
                legacy_send=legacy_send,
                principal=principal,
            )
        # Single-flight concurrent duplicate (owner_key, id) requesting a new
        # worktree or fork so a racing replay waits instead of duplicating resources.
        flight_key = message.id if not owner_key else (owner_key, message.id)
        while True:
            with self._worktree_admit_lock:
                existing = self._in_flight_worktree_ids.get(flight_key)
                if existing is None:
                    mine = threading.Event()
                    self._in_flight_worktree_ids[flight_key] = mine
                    break
            existing.wait()
            seen = runtime.store.inbox_row(
                message.id, owner_key=owner_key,
            )
            if seen is not None:
                return self._sent_before(
                    seen, message, digest,
                )
        try:
            seen = runtime.store.inbox_row(
                message.id, owner_key=owner_key,
            )
            if seen is not None:
                return self._sent_before(
                    seen, message, digest,
                )
            return self._admit_once(
                message,
                extra,
                digest=digest,
                claims=claims,
                legacy_send=legacy_send,
                principal=principal,
            )
        finally:
            with self._worktree_admit_lock:
                self._in_flight_worktree_ids.pop(flight_key, None)
            mine.set()

    def _admit_once(
        self, message, extra, *, digest, legacy_send=False, principal=None, claims=(),
    ):
        runtime = self.runtime
        owner_key = _owner_key(principal)
        if message.fork_session_id is not None and message.session is not None:
            raise Refused("Cannot specify both session and fork_session_id.")
        if message.fork_seq is not None and message.fork_session_id is None:
            raise Refused("fork_seq requires fork_session_id.")
        if message.fork_seq is not None and (
            type(message.fork_seq) is not int or message.fork_seq < 1
        ):
            raise Refused("fork_seq must be a positive integer.")
        if message.expected_seq is not None:
            if message.session is None:
                raise Refused("expected_seq requires an existing session")
            if type(message.expected_seq) is not int or message.expected_seq < 0:
                raise Refused("expected_seq must be a nonnegative integer")
            if runtime.store.session(message.session) is None:
                raise Refused(f"no session {message.session!r}")
            state = runtime.state(message.session)
            with state.lock:
                seen = runtime.store.inbox_row(
                    message.id, owner_key=owner_key,
                )
                if seen is not None:
                    return self._sent_before(
                        seen, message, digest,
                    )
                mismatch = runtime.check_expected_seq(
                    message.session, message.expected_seq,
                )
                if mismatch is not None:
                    return mismatch
        if message.session is not None and runtime.store.session(message.session) is not None:
            self.check_log(message.session)
        if principal is not None:
            actor_dict = principal.actor.to_dict()
        elif message.actor is not None:
            actor_dict = attribution.validate_actor(message.actor).to_dict()
        else:
            actor_dict = attribution.actor_from_source(message.source).to_dict()
        fork_data = None
        parent_info = None
        parent_pins = {}
        prep_extra = extra
        if message.session is None and message.fork_session_id is not None:
            fork_data = runtime._prepare_fork_copy(
                message.fork_session_id,
                fork_seq=message.fork_seq,
                default_to_settled=True,
            )
            parent_info = fork_data[0]
            parent_pins = _parse_pins(parent_info.get("pins"))
            copied_prefix = fork_data[2]
            fork_cutoff_seq = copied_prefix[-1].seq if copied_prefix else 0
            prep_extra = {**(extra or {}), "_fork_cutoff_seq": fork_cutoff_seq}
        prepared = runtime.prepare_message(message, prep_extra, principal=principal)
        has_content = any(item.has_content for item in prepared)
        if not message.text.strip() and not has_content:
            raise Refused("empty message")
        fallback_title = next(
            (item.fallback_title for item in prepared if item.fallback_title),
            None,
        )
        merged_extra = dict(extra or {})
        if merged_extra.get("reply_schema") is not None:
            if message.reply_to:
                raise Refused("A parked turn already has its reply contract.")
            try:
                reply_contract.validate_schema(merged_extra["reply_schema"])
            except ValueError as error:
                raise Refused(str(error)) from None
        for item in prepared:
            if item.payload:
                merged_extra.update(item.payload)
        claims = tuple(claims) + tuple(item.claim for item in prepared if item.claim is not None)
        after_commits = tuple(
            item.after_commit for item in prepared if item.after_commit is not None
        )
        new = None
        sid = message.session
        if message.title is not None and (sid is not None or not message.title.strip()):
            raise Refused("an initial title needs a new session and a nonblank name")
        if message.choice is not None and message.reply_to is None:
            raise Refused("a choice answers the question named in reply_to")
        if message.reply_to is not None and sid is None:
            raise Refused("a reply needs the session of its question")
        ws_rollbacks = ()
        ws_after_commits = ()
        fork_context = None
        policy_updates = {}
        cont_overrides = None
        cont_validate_selection = None
        if sid is None:
            default_workspace = None
            if message.project_id_explicit or message.project_id is not None:
                projects = runtime.services.get("projects")
                if message.project_id is not None:
                    if projects is None:
                        raise Refused("Projects service is unavailable.")
                    default_workspace = projects.require_project(message.project_id).root
                if projects is not None:
                    claims = (
                        *claims,
                        lambda db, new_sid, _payload, _pid=message.project_id: (
                            projects.set_explicit_in_tx(db, new_sid, _pid)
                        ),
                    )
            workspace = (
                message.workspace
                or default_workspace
                or (parent_info["workspace"] if parent_info is not None else None)
                or zero_paths.default_workspace()
            )
            if not Path(workspace).is_absolute():
                raise Refused(f"a workspace is an absolute folder, not {workspace!r}")
            if not Path(workspace).is_dir():
                raise Refused(f"no folder {workspace}")
            mode = (
                runtime.initial_mode(message.mode, unattended=message.unattended)
                if message.mode is not None or parent_info is None
                else parent_info["mode"]
            )
            network = (
                runtime.initial_network(message.network, unattended=message.unattended)
                if message.network is not None or parent_info is None
                else parent_info["network"]
            )
            if problem := check_execution(
                principal, mode=mode, network=network,
                context="session fork" if parent_info is not None else "new session",
            ):
                raise Refused(problem)
            model = message.model
            if model is None:
                model = parent_info["model"] if parent_info is not None else runtime.model
            if not isinstance(model, str) or not model.strip():
                raise Refused(
                    "no model is set yet: zero, the terminal, connects one "
                    "(Connect a model; later /settings, Models and keys), or "
                    "--model names one"
                )
            initial_title = (
                message.title
                or (parent_info["title"] if parent_info is not None else None)
                or message.text
            )
            if not initial_title.strip() and fallback_title:
                initial_title = fallback_title
            raw_initial_pins = merged_extra.pop("initial_pins", None)
            per_msg_skills = merged_extra.pop("skills", None)
            initial_switch = {}
            if message.thinking_effort is not None:
                # Its first turn builds it with the effort, as a switch would
                initial_switch["thinking_effort"] = check_switchable(
                    "thinking_effort", message.thinking_effort,
                )
            for sw_name, sw_value in (
                merged_extra.pop("initial_switches", None) or {}
            ).items():
                initial_switch[sw_name] = check_switchable(sw_name, sw_value)
            resolved_workspace = str(Path(workspace).resolve())
            policy_req = {}
            if isinstance(raw_initial_pins, dict):
                for key in ("ask_policy", "skills", "tools", "frame"):
                    if key in raw_initial_pins:
                        policy_req[key] = raw_initial_pins[key]
            if per_msg_skills is not None:
                policy_req["skills"] = per_msg_skills
            policy_updates = validate_policy_pins(
                policy_req,
                workspace=resolved_workspace,
                runtime=runtime,
                existing_pins=parent_pins if parent_info is not None else None,
            )
            if message.model is not None or "thinking_effort" in initial_switch or parent_pins.get("model_pin"):
                effort = initial_switch.get("thinking_effort")
                if effort is None and parent_info is not None and message.model is None:
                    effort = runtime.runs_with(message.fork_session_id).get("thinking_effort")
                runtime.validate_model_selection(model, effort)
                policy_updates["model_pin"] = model
                if "thinking_effort" in initial_switch or parent_pins.get("effort_pin"):
                    policy_updates["effort_pin"] = effort or "default"
            (
                resolved_workspace,
                ws_pins,
                ws_writers,
                ws_after_commits,
                ws_rollbacks,
                reuse_session,
            ) = runtime.prepare_workspace(
                resolved_workspace,
                {
                    "worktree": message.worktree,
                    "id": message.id,
                    "source": message.source,
                    "title": initial_title,
                    "model": model,
                    "mode": mode,
                    "network": network,
                    "text": message.text,
                    "thinking_effort": message.thinking_effort,
                    "initial_pins": raw_initial_pins,
                    "initial_switches": initial_switch,
                    "project_id": message.project_id,
                    "unattended": message.unattended,
                    "fork_session_id": message.fork_session_id,
                    "fork_seq": message.fork_seq,
                },
                principal=principal,
            )
            if reuse_session is not None:
                return {
                    "admitted": False,
                    "session": reuse_session,
                    "handled_as": "started",
                }
        else:
            if message.worktree not in (None, False):
                raise Refused("worktree applies only when starting a new session.")
            if message.project_id_explicit or message.project_id is not None:
                raise Refused(
                    "project_id applies to a new session; use session/project_set "
                    "to change an existing session's project."
                )
            raw_cont_switches = merged_extra.pop("initial_switches", None) or {}
            raw_cont_pins = merged_extra.pop("initial_pins", None) or {}
            cont_fields = dict(raw_cont_switches)
            if message.mode is not None:
                cont_fields["mode"] = message.mode
            if message.network is not None:
                cont_fields["network"] = message.network
            if message.model is not None:
                cont_fields["model"] = message.model
            if message.thinking_effort is not None:
                cont_fields["thinking_effort"] = message.thinking_effort
            if cont_fields or raw_cont_pins:
                cont_overrides, cont_validate_selection = (
                    runtime.prepare_continuation_updates(
                        sid, cont_fields, raw_cont_pins, principal=principal,
                    )
                )
            per_msg_skills = merged_extra.pop("skills", None)
            if per_msg_skills is not None:
                existing_row = runtime.store.session(sid)
                if existing_row is None:
                    raise Refused(f"no session {sid!r}")
                target_ws = (
                    pending_switch(existing_row).get("workspace")
                    or existing_row["workspace"]
                )
                validated_skills = runtime.validate_skills(target_ws, per_msg_skills)
                if validated_skills:
                    def _merge_session_skills(db, target_sid, _payload, _names=validated_skills):
                        row_now = db.execute(
                            "SELECT pins FROM sessions WHERE id = ?", (target_sid,),
                        ).fetchone()
                        if row_now is None:
                            return
                        pins_now = _parse_pins(row_now["pins"])
                        cur_skills = list(pins_now.get("skills") or ())
                        for name in _names:
                            if name not in cur_skills:
                                cur_skills.append(name)
                        pins_now["skills"] = cur_skills
                        db.execute(
                            "UPDATE sessions SET pins = ? WHERE id = ?",
                            (json.dumps(pins_now), target_sid),
                        )

                    claims = (*claims, _merge_session_skills)

        committed = False
        rolled_back = False

        def rollback_workspace():
            nonlocal rolled_back
            if not committed and not rolled_back and ws_rollbacks:
                rolled_back = True
                for undo in reversed(ws_rollbacks):
                    undo()

        try:
            if sid is None:
                if ws_writers:
                    claims = (
                        *claims,
                        *(
                            (lambda db, new_sid, _payload, _writer=writer: _writer(db, new_sid))
                            for writer in ws_writers
                        ),
                    )
                managed = ws_pins.get("managed_worktree")
                allowed_wt = managed.get("path") if isinstance(managed, dict) else None
                initial_pins = (
                    runtime.extract_initial_pins(
                        raw_initial_pins,
                        mode=mode,
                        confinement=None,
                        workspace=resolved_workspace,
                        allowed_worktree=allowed_wt,
                    )
                    if raw_initial_pins is not None
                    else None
                )
                is_new_worktree = (
                    managed is not None and not ws_pins.get("managed_worktree_shared")
                )
                base_pins = agent_scope.inherited_pins(
                    parent_pins, parent_info, resolved_workspace, new_worktree=is_new_worktree,
                )
                initial_pins = pin_rules.merge_pins(base_pins or None, initial_pins)
                initial_pins = pin_rules.merge_pins(initial_pins, ws_pins)
                if policy_updates:
                    initial_pins = _merge_policy_pins(initial_pins, policy_updates)
                if parent_info is not None:
                    if ceiling_problem := _check_session_ceiling(
                        initial_pins,
                        {"mode": mode, "network": network, "workspace": resolved_workspace},
                    ):
                        raise Refused(ceiling_problem)
                    try:
                        initial_pins = pin_rules.enforce_pin_ceilings(
                            initial_pins,
                            extra_forbidden=runtime.forbidden_writable_roots(mode),
                            allowed_worktree=allowed_wt,
                        )
                    except ValueError as exc:
                        raise Refused(str(exc)) from None
                if initial_switch:
                    existing_sw = (
                        initial_pins.get("switches")
                        if isinstance(initial_pins, dict) else None
                    )
                    merged_sw = {
                        **(existing_sw if isinstance(existing_sw, dict) else {}),
                        **initial_switch,
                    }
                    initial_pins = {
                        **(initial_pins or {}),
                        "switches": merged_sw,
                    }
                if fork_data is not None:
                    parent_info, records, copied, went_on, _, _ = fork_data
                    base_row = {
                        "title": title(initial_title) or "Attachment",
                        "source": message.source,
                        "model": model,
                        "mode": mode,
                        "network": network,
                        "workspace": resolved_workspace,
                        "started_by": "zero" if message.unattended else "user",
                        "commissioned_by": actor_dict,
                        **({"pins": initial_pins} if initial_pins else {}),
                        **({"_owns_new_worktree": True} if is_new_worktree else {}),
                    }
                    new, forked_from = runtime.build_fork_plan(
                        message.fork_session_id,
                        parent_info,
                        records,
                        copied,
                        went_on,
                        base_row,
                        extra_switches=initial_switch or None,
                    )
                    if is_new_worktree:
                        new["_owns_new_worktree"] = True
                    fork_context = (
                        message.fork_session_id, parent_info, copied, forked_from,
                    )
                else:
                    new = {
                        "title": title(initial_title) or "Attachment",
                        "source": message.source,
                        "model": model,
                        "mode": mode,
                        "network": network,
                        "workspace": resolved_workspace,
                        "started_by": "zero" if message.unattended else None,
                        "commissioned_by": actor_dict,
                        **({"pins": initial_pins} if initial_pins else {}),
                        **({"_owns_new_worktree": True} if is_new_worktree else {}),
                    }
                    if message.model:
                        config = runtime.config()
                        defaults = {**config, "model": config.get("model") or runtime.model}
                        resets, _ = runtime.effort_changes(
                            defaults, {"model": model, **initial_switch},
                        )
                        initial_switch = queue_switch({}, initial_switch, resets)
                    if initial_switch:
                        new["switch"] = json.dumps(initial_switch)
            payload = {"text": message.text, "request_hash": digest, "actor": actor_dict, **merged_extra}
            if principal is not None and (
                principal.max_mode is not None or principal.max_network is not None
            ):
                payload["ceiling"] = {
                    "max_mode": principal.max_mode,
                    "max_network": principal.max_network,
                }
            if cont_overrides is not None:
                payload["continuation_overrides"] = cont_overrides
            if message.reply_to is not None:
                payload["reply_to"] = message.reply_to
                if message.choice is not None:
                    payload["choice"] = message.choice
            with runtime.door:
                if not runtime.accepting:
                    raise Refused("the server is shutting down; send it again once "
                                  "it's back")
                runtime.admitting += 1
                runtime.admissions += 1
            def mark_committed():
                nonlocal committed
                committed = True

            try:
                admitted, sid, handled_as = runtime.admit_to_session(
                    message, sid, new, payload, legacy_send, claims=claims,
                    principal=principal,
                    fork_context=fork_context,
                    on_commit=mark_committed,
                    validate_continuation_selection=cont_validate_selection,
                )
                if admitted is True:
                    # Disarm rollback immediately once DB admission commits so post-commit
                    # hooks or dispatch failures never delete an active committed worktree.
                    committed = True
                    for ws_after in ws_after_commits:
                        ws_after(sid, new)
                if admitted == "seq_advanced":
                    rollback_workspace()
                    return handled_as
                if not admitted:
                    rollback_workspace()
                if admitted:
                    for after_commit in after_commits:
                        after_commit(sid)
                    if runtime.started:
                        runtime.dispatch(sid)
            finally:
                with runtime.activity:
                    runtime.admitting -= 1
                    runtime.activity.notify_all()
            return {"admitted": admitted, "session": sid, "handled_as": handled_as}
        except BaseException:
            rollback_workspace()
            raise

    def check_reply(self, sid, message, expected, *, principal=None):
        runtime = self.runtime
        ask = runtime.store.open_ask(sid)
        if not ask or ask["id"] != message.reply_to:
            raise Refused("the addressed question no longer waits in this session")
        private = runtime.private_ask_kinds
        if ask["kind"] in private and expected != ask["kind"]:
            raise Refused(private[ask["kind"]])
        if expected and ask["kind"] != expected:
            raise Refused("the addressed question has another kind")
        if principal is not None:
            actor = principal.actor
        elif message.actor is not None:
            actor = attribution.validate_actor(message.actor)
        else:
            actor = attribution.actor_from_source(message.source)
        if ask["requires_user"] and not attribution.is_user_actor(actor):
            raise Refused(
                "this change needs an answer from the user",
                code=messages.REQUIRES_USER,
            )
        if message.choice is not None:
            offered = replies.ask_row(ask)["choices"]
            if message.choice not in offered:
                raise Refused(f"the question's choices are {', '.join(offered)}, "
                              f"not {message.choice!r}")
            if message.choice in ("project", "saved") and not attribution.is_user_actor(actor):
                raise Refused(
                    "saving a permission grant requires a user client",
                    code=messages.REQUIRES_USER,
                )

    def _sent_before(self, row, message, digest):
        ack = sent_before(row, message, digest)
        # Ensure any staged fork log is promoted before returning the child session id.
        self.runtime.ensure_promoted_fork_log(ack["session"])
        return ack

    def _validate_existing_selection(self, sid):
        """Validate the pinned route outside state.lock and return the checked revision."""
        runtime = self.runtime
        state = runtime.state(sid)
        revision = state.switch_revision
        row = runtime.store.session(sid)
        if row is None:
            return revision, False
        pins = _parse_pins(row.get("pins"))
        if not pins.get("model_pin"):
            return revision, False
        rw = runtime.runs_with(sid)
        runtime.validate_model_selection(rw.get("model"), rw.get("thinking_effort"))
        return revision, True

    def admit_to_session(self, message, sid, new, payload, legacy_send,
                         claims=(), *, principal=None,
                         fork_context=None, on_commit=None,
                         on_admit_under_lock=None,
                         validate_continuation_selection=None):
        """(admitted, session id, handled_as): what becomes of the message
        decided and its row committed under the session's own lock. A new
        session takes a new id, and another when one is taken."""
        runtime = self.runtime
        owner_key = _owner_key(principal)
        committed_fork = None
        if not new:
            if validate_continuation_selection is not None:
                checked_rev = runtime.state(sid).switch_revision
                validate_continuation_selection()
            elif message.reply_to is None:
                checked_rev, _ = self._validate_existing_selection(sid)
            else:
                checked_rev = None
        else:
            checked_rev = None
        membership = runtime.membership_guard() if new else nullcontext()
        with membership:
            fork_row = None
            header = None
            if new and fork_context is not None:
                fork_sid, parent_info, copied, forked_from = fork_context
                runtime.check_refuse_fork(fork_sid, info=parent_info)
                fork_row = runtime.fork_header_row_for(fork_sid, new)
                header = fork_header(
                    copied[0], copied[-1].entry, forked_from, fork_row,
                )
            for tries in range(1, ID_TRIES + 1):
                if new:
                    sid = new_id()
                staged_path = None
                final_path = None
                copied_for_child = None
                attempt_claims = claims
                if new and fork_context is not None:
                    fork_sid, _, copied, _ = fork_context
                    try:
                        staged_path, final_path, copied_for_child = runtime.stage_fork_log(
                            fork_sid, sid, copied, header,
                        )
                    except FileExistsError:
                        if tries == ID_TRIES:
                            raise
                        continue

                    def _fork_claim(
                        db, child_id, _payload,
                        _parent=fork_sid, _copied=copied_for_child, _row=fork_row,
                    ):
                        for service in runtime.services.values():
                            service.session_forked(
                                db, _parent, child_id, _copied, header_row=_row,
                            )

                    attempt_claims = (*claims, _fork_claim)
                state = runtime.state(sid)
                db_committed = False
                try:
                    while True:
                        retry_selection = False
                        gate = runtime.tree_stop_gate.shared() if not new else nullcontext()
                        with gate, state.lock:
                            if state.blocked:
                                raise Refused("This session's log is blocked.")
                            required = payload.get("require_settings")
                            if required is not None:
                                current = dict(runtime.runs_with(sid))
                                cont_ov = payload.get("continuation_overrides")
                                if isinstance(cont_ov, dict) and isinstance(cont_ov.get("fields"), dict):
                                    current.update(cont_ov["fields"])
                                if any(current.get(name) != value for name, value in required.items()):
                                    raise Refused("The confined session's pins changed before admission.")
                                if (state.runner is not None or runtime.store.has_queued(sid)
                                        or runtime.store.open_ask(sid)):
                                    raise Refused("A pinned turn requires an idle session.")
                                registration_id = payload.get("require_registration_id")
                                models = runtime.services.get("models")
                                if models is not None:
                                    models.require_certified_registration(
                                        current["model"], current["thinking_effort"], registration_id,
                                    )
                                elif registration_id is not None:
                                    raise Refused("ChatGPT account verification is unavailable.")
                            if new:
                                if problem := check_execution(
                                    principal,
                                    mode=new.get("mode"),
                                    network=new.get("network"),
                                    context="new session",
                                ):
                                    raise Refused(problem)
                                registration_id = payload.get("require_registration_id")
                                if registration_id is not None and required is None:
                                    models = runtime.services.get("models")
                                    if models is None:
                                        raise Refused("ChatGPT account verification is unavailable.")
                                    new_sw = {}
                                    if isinstance(new.get("switch"), str):
                                        try:
                                            new_sw = json.loads(new["switch"])
                                        except ValueError:
                                            new_sw = {}
                                    pin_sw = (
                                        (new.get("pins") or {}).get("switches")
                                        if isinstance(new.get("pins"), dict)
                                        else None
                                    )
                                    configured_effort = (
                                        runtime.config().get("thinking_effort") or "default"
                                    )
                                    new_effort = new_sw.get(
                                        "thinking_effort",
                                        (pin_sw or {}).get("thinking_effort", configured_effort),
                                    )
                                    models.require_certified_registration(
                                        new["model"], new_effort, registration_id,
                                    )
                                runtime.check_refuse_admit(None, workspace=new.get("workspace"))
                            if not new:
                                seen = runtime.store.inbox_row(
                                    message.id, owner_key=owner_key,
                                )
                                if seen is not None:
                                    ack = self._sent_before(
                                        seen,
                                        message,
                                        payload["request_hash"],
                                    )
                                    return False, ack["session"], ack["handled_as"]
                                if (checked_rev is not None
                                        and state.switch_revision != checked_rev):
                                    retry_selection = True
                                else:
                                    if runtime.is_stopping_descendant(sid):
                                        raise Refused("This session tree is stopping.")
                                    if message.reply_to is not None and runtime.is_stopping_tree(sid):
                                        target_info = runtime.store.session(sid)
                                        if target_info is not None and target_info.get("started_by") == "zero":
                                            raise Refused("This session tree is stopping.")
                                    if message.expected_seq is not None:
                                        mismatch = runtime.check_expected_seq(
                                            sid, message.expected_seq,
                                        )
                                        if mismatch is not None:
                                            return "seq_advanced", sid, mismatch
                                    current_row = runtime.store.session(sid)
                                    if current_row is None:
                                        raise Refused(f"no session {sid!r}")
                                    pending_now = pending_switch(current_row)
                                    cont_ov = payload.get("continuation_overrides")
                                    ov_fields = (
                                        cont_ov.get("fields")
                                        if isinstance(cont_ov, dict) and isinstance(cont_ov.get("fields"), dict)
                                        else {}
                                    )
                                    next_mode = ov_fields.get(
                                        "mode", pending_now.get("mode", current_row["mode"]),
                                    )
                                    next_network = ov_fields.get(
                                        "network", pending_now.get("network", current_row["network"]),
                                    )
                                    if problem := check_execution(
                                        principal,
                                        mode=next_mode,
                                        network=next_network,
                                        context="session continuation",
                                    ):
                                        raise Refused(problem)
                                    standalone_reg_id = payload.get("require_registration_id")
                                    if standalone_reg_id is not None and required is None:
                                        models = runtime.services.get("models")
                                        if models is None:
                                            raise Refused("ChatGPT account verification is unavailable.")
                                        eff_current = dict(runtime.runs_with(sid))
                                        if ov_fields:
                                            eff_current.update(ov_fields)
                                        models.require_certified_registration(
                                            eff_current["model"],
                                            eff_current.get("thinking_effort", "default"),
                                            standalone_reg_id,
                                        )
                                    runtime.check_refuse_admit(sid)
                            if not retry_selection:
                                if message.reply_to is not None:
                                    runtime.check_reply(
                                        sid, message, payload.get("reply_kind"),
                                        principal=principal,
                                    )
                                    handled_as = "reply"
                                else:
                                    pins_verified = (
                                        required is not None
                                        or (not new and standalone_reg_id is not None)
                                    )
                                    handled_as = ("started" if new else runtime.handled_as(
                                        sid, state, message, legacy_send, pins_verified=pins_verified,
                                    ))
                                if not new and handled_as == "steered" and payload.get("reply_schema") is not None:
                                    handled_as = "queued"
                                if not new and handled_as == "steered" and ov_fields:
                                    req_model = ov_fields.get("model")
                                    req_effort = ov_fields.get("thinking_effort")
                                    model_differs = (
                                        req_model is not None
                                        and state.active_turn_model is not None
                                        and req_model != state.active_turn_model
                                    )
                                    effort_differs = (
                                        req_effort is not None
                                        and state.active_turn_effort is not None
                                        and req_effort != state.active_turn_effort
                                    )
                                    if model_differs or effort_differs:
                                        handled_as = "queued"
                                if not new and (
                                    handled_as in ("steered", "reply")
                                    or (state.runner is not None and handled_as != "queued")
                                ):
                                    active_mode = state.active_turn_mode or current_row["mode"]
                                    active_network = state.active_turn_network or current_row["network"]
                                    if problem := check_execution(
                                        principal,
                                        mode=active_mode,
                                        network=active_network,
                                        context="active turn",
                                    ):
                                        raise Refused(problem)
                                    steer_reg_id = payload.get("require_registration_id")
                                    if (
                                        steer_reg_id is not None
                                        and state.runner is not None
                                        and handled_as == "steered"
                                        and state.active_turn_registration_id != steer_reg_id
                                    ):
                                        raise Refused(
                                            "The active ChatGPT account changed after effort verification."
                                        )
                                said = dict(payload)
                                if handled_as == "queued":
                                    said["follow_up"] = True
                                # What a copy of it sent again is told (sent_before)
                                said["handled_as"] = handled_as
                                try:
                                    admitted, sid = runtime.store.admit(
                                        message.id, sid, "user", message.source, said,
                                        new_session=new, claims=attempt_claims,
                                        owner_key=owner_key,
                                    )
                                except ReplyUnavailable as error:
                                    raise Refused(str(error)) from None
                                except UnknownSession:
                                    raise Refused(f"no session {sid!r}") from None
                                except ValueError as error:
                                    raise Refused(str(error)) from None
                                except sqlite3.IntegrityError:
                                    if staged_path is not None:
                                        staged_path.unlink(missing_ok=True)
                                    if not new or tries == ID_TRIES:
                                        raise
                                    break
                                if not admitted:
                                    if staged_path is not None:
                                        staged_path.unlink(missing_ok=True)
                                    row = runtime.store.inbox_row(
                                        message.id, owner_key=owner_key,
                                    )
                                    ack = self._sent_before(
                                        row,
                                        message,
                                        payload["request_hash"],
                                    )
                                    handled_as = ack["handled_as"]
                                    return admitted, sid, handled_as
                                db_committed = True
                                if on_admit_under_lock is not None:
                                    on_admit_under_lock(state)
                                if on_commit is not None:
                                    on_commit()
                                if staged_path is not None:
                                    committed_fork = (sid, staged_path, final_path, copied_for_child)
                                break
                        if retry_selection:
                            if validate_continuation_selection is not None:
                                checked_rev = runtime.state(sid).switch_revision
                                validate_continuation_selection()
                            else:
                                checked_rev, _ = self._validate_existing_selection(sid)
                            continue
                    if db_committed:
                        break
                except BaseException:
                    if not db_committed and staged_path is not None:
                        staged_path.unlink(missing_ok=True)
                    raise
        # Promote staged fork log and run after_fork strictly outside state.lock & membership_guard.
        if committed_fork is not None:
            child_sid, staged_path, final_path, copied_for_child = committed_fork
            zero_paths.promote_file(staged_path, final_path)
            for service in runtime.services.values():
                try:
                    service.after_fork(child_sid, copied_for_child)
                except OSError:
                    traceback.print_exc()
        return True, sid, handled_as

    def handled_as(self, sid, state, message, legacy_send=False, *, pins_verified=False):
        """What becomes of a message to this session, decided under its
        lock: `reply` to its open ask, `steered` or `queued` (a follow-up)
        while a turn runs or waits to, `started` otherwise."""
        runtime = self.runtime
        info = runtime.store.session(sid)
        if info is None:
            raise Refused(f"no session {sid!r}")
        if info.get("confinement") and not pins_verified and (models := runtime.services.get("models")):
            model = pending_switch(info).get("model", info["model"])
            models.require_certified_registration(model, None, None)
        if info["state"] == "waiting":
            ask = runtime.store.open_ask(sid)
            if ask and ask.get("kind") == "observation":
                return "queued" if message.when_busy == "queue" else "steered"
            if legacy_send:
                raise Refused("A question is waiting. Name it with reply_to "
                              "to answer, or use session/submit for new work.")
            return "queued"
        busy = state.runner is not None or runtime.store.has_queued(sid)
        if not busy:
            return "started"
        return "queued" if message.when_busy == "queue" else "steered"

    def check_log(self, sid):
        state = self.runtime.state(sid)
        if not state.blocked:
            try:
                self.runtime.turn_runner.check_turn_log(sid)
            except timeline.UNOPENABLE_LOG_ERRORS as error:
                raise Refused(str(error)) from None
        if state.blocked:
            raise Refused("This session's log is blocked.")

    def continue_turn(self, sid, msg_id, source, *, expected_seq=None, principal=None):
        """Take on a turn that ended without an answer (stopped, failed, past a
        limit), with no new message: the turn opens with a harness note. Refused
        while a turn runs, resumes or waits on an ask (Pi's `continue`)."""
        runtime = self.runtime
        if expected_seq is not None and (type(expected_seq) is not int or expected_seq < 0):
            raise Refused("expected_seq must be a nonnegative integer")
        info = runtime.store.session(sid)
        if info is None:
            raise Refused(f"no session {sid!r}")
        actor = (
            principal.actor
            if principal is not None
            else attribution.actor_from_source(source)
        )
        actor_dict = actor.to_dict()
        text = continue_text(actor)
        message = Message(
            msg_id, text, session=sid, source=source, expected_seq=expected_seq,
        )
        req_payload = {**message.request_fields(), "fields": {"continue": True}}
        digest = request_hash(req_payload, principal=principal)
        owner_key = _owner_key(principal)
        state = runtime.state(sid)
        with state.lock:
            seen = runtime.store.inbox_row(msg_id, owner_key=owner_key)
            if seen is not None:
                return self._sent_before(seen, message, digest)
            if expected_seq is not None:
                mismatch = runtime.check_expected_seq(sid, expected_seq)
                if mismatch is not None:
                    return mismatch
        prepared = runtime.prepare_message(message, {"continue": True}, principal=principal)
        merged_extra = {"continue": True}
        claims = []
        after_commits = []
        for item in prepared:
            if item.payload:
                merged_extra.update(item.payload)
            if item.claim is not None:
                claims.append(item.claim)
            if item.after_commit is not None:
                after_commits.append(item.after_commit)
        payload = {
            "text": text,
            "request_hash": digest,
            "actor": actor_dict,
            "handled_as": "started",
            **merged_extra,
        }
        if principal is not None and (
            principal.max_mode is not None or principal.max_network is not None
        ):
            payload["ceiling"] = {
                "max_mode": principal.max_mode,
                "max_network": principal.max_network,
            }
        checked_rev, _ = self._validate_existing_selection(sid)
        with runtime.door:
            if not runtime.accepting:
                raise Refused("the server is shutting down; send it again once it's back")
            runtime.admitting += 1
            runtime.admissions += 1
        try:
            while True:
                retry_selection = False
                with runtime.tree_stop_gate.shared(), state.lock:
                    seen = runtime.store.inbox_row(
                        msg_id, owner_key=owner_key,
                    )
                    if seen is not None:
                        return self._sent_before(seen, message, digest)
                    if state.switch_revision != checked_rev:
                        retry_selection = True
                    else:
                        if state.blocked:
                            raise Refused("This session's log is blocked.")
                        if runtime.is_stopping_descendant(sid):
                            raise Refused("This session tree is stopping.")
                        if expected_seq is not None:
                            mismatch = runtime.check_expected_seq(sid, expected_seq)
                            if mismatch is not None:
                                return mismatch
                        self.check_log(sid)
                        if state.runner is not None or runtime.store.has_queued(sid):
                            raise Refused("a turn is running in this session; nothing to continue")
                        if runtime.store.open_ask(sid) is not None:
                            raise Refused("a question is waiting in this session: answer it")
                        end = next(
                            (r for r in reversed(runtime.read_branch(sid))
                             if entries.has(r.entry, "turn_end")),
                            None,
                        )
                        if end is None:
                            raise Refused("this session has no turn to go on with")
                        if end.entry.get("outcome") == "answered":
                            raise Refused("its last turn was answered; send a message instead")
                        runtime.check_refuse_admit(sid)
                        current_info = runtime.store.session(sid)
                        if current_info is None:
                            raise Refused(f"no session {sid!r}")
                        pending_cont = pending_switch(current_info)
                        if problem := check_execution(
                            principal,
                            mode=pending_cont.get("mode", current_info["mode"]),
                            network=pending_cont.get("network", current_info["network"]),
                            context="session continue",
                        ):
                            raise Refused(problem)
                        if current_info.get("confinement") and (
                            models := runtime.services.get("models")
                        ):
                            model = pending_switch(current_info).get("model", current_info["model"])
                            models.require_certified_registration(model, None, None)
                        try:
                            admitted, sid = runtime.store.admit(
                                msg_id, sid, "user", source, payload,
                                claims=tuple(claims),
                                owner_key=owner_key,
                            )
                        except ReplyUnavailable as error:
                            raise Refused(str(error)) from None
                        except UnknownSession:
                            raise Refused(f"no session {sid!r}") from None
                        except ValueError as error:
                            raise Refused(str(error)) from None
                        if not admitted:
                            row = runtime.store.inbox_row(
                                msg_id, owner_key=owner_key,
                            )
                            return self._sent_before(
                                row, message, digest,
                            )
                        break
                if retry_selection:
                    checked_rev, _ = self._validate_existing_selection(sid)
                    continue
            for after_commit in after_commits:
                after_commit(sid)
            if runtime.started:
                runtime.dispatch(sid)
            return {"admitted": True, "session": sid, "handled_as": "started"}
        finally:
            with runtime.activity:
                runtime.admitting -= 1
                runtime.activity.notify_all()

    @staticmethod
    def _stop_actor_and_detail(source, principal):
        actor = (
            principal.actor
            if principal is not None
            else attribution.actor_from_source(source)
        )
        actor_dict = actor.to_dict()
        detail = (
            f"stop from {source}"
            if attribution.is_user_actor(actor)
            else f"stop from {actor.label}"
        )
        return actor_dict, detail

    @staticmethod
    def _check_stop_row_match(sid, row, fingerprint):
        if row["kind"] != "stop" or row["session"] != sid:
            raise Refused("message id already used")
        payload = json.loads(row["payload"])
        if not fingerprint or payload.get("fingerprint") != fingerprint:
            raise Refused("message id already used")
        return payload

    def _replay_or_recover_stop(
        self, sid, msg_id, source, row, *, turn, decline_ask, fingerprint,
        actor, stop_detail, settle_timeout_seconds, owner_key="",
    ):
        """Replay a completed stop receipt or recover an unfinished stop outside locks."""
        payload = self._check_stop_row_match(sid, row, fingerprint)
        saved = payload.get("result")
        if isinstance(saved, dict) and not (turn is None and saved.get("settled") is False):
            return copy.deepcopy(saved)
        withdrawn = list(payload.get("withdrawn") or ())
        if turn is None:
            return self._recover_unfinished_tree_stop(
                sid, msg_id, source, payload, withdrawn,
                actor=actor, stop_detail=stop_detail,
                settle_timeout_seconds=settle_timeout_seconds,
                owner_key=owner_key,
            )
        return self._recover_unfinished_targeted_stop(
            sid, msg_id, source, row, payload, turn, decline_ask, withdrawn,
            fingerprint=fingerprint, actor=actor, stop_detail=stop_detail,
            settle_timeout_seconds=settle_timeout_seconds,
            owner_key=owner_key,
        )

    def _recover_unfinished_tree_stop(
        self, sid, msg_id, source, payload, withdrawn, *,
        actor, stop_detail, settle_timeout_seconds, owner_key="",
    ):
        """Recover a tree stop that crashed after committing its stop row."""
        runtime = self.runtime
        state = runtime.state(sid)
        recorded_turn = payload.get("turn")
        recorded_owner = payload.get("turn_owner")
        root_stopped = False
        work_handles = []
        root_work = []
        stopped_descendants = []
        settled = True
        descendants = []
        tree_ids = []
        marked = False
        try:
            with runtime.tree_stop_gate.exclusive():
                descendants = runtime.descendant_sessions(sid)
                with state.lock:
                    if not runtime.accepting:
                        raise Refused("the server is shutting down")
                    tree_ids = [sid, *descendants]
                    runtime.mark_tree_stopping(tree_ids, descendants=descendants)
                    marked = True
                    running = state.running
                    if running is not None and recorded_turn is not None:
                        control, running_row = running
                        if (
                            running_row["id"] == recorded_turn
                            and (
                                recorded_owner is None
                                or (running_row.get("owner_key") or "") == recorded_owner
                            )
                        ):
                            control.stop_detail = stop_detail or f"stop from {source}"
                            control.stop_actor = actor
                            control.stop.set()
                            root_stopped = True
            root_info = runtime.store.session(sid)
            root_by = (
                "ancestor_stop"
                if root_info is not None and root_info.get("started_by") == "zero"
                else "root_stop"
            )
            root_work = runtime.stop_session_work(sid, by=root_by)
            work_handles.extend(root_work)
            stopped_descendants, child_work = self._stop_descendants(
                sid, descendants, detail_prefix="ancestor stop",
            )
            work_handles.extend(child_work)
            deadline = time.monotonic() + float(settle_timeout_seconds)
            for service, handles in work_handles:
                if not service.wait_stopped_work(handles, deadline):
                    settled = False
            wait_root = root_stopped
            if not wait_root and recorded_turn is not None:
                if recorded_owner is not None:
                    turn_rows = runtime.store.query(
                        "SELECT status FROM inbox "
                        "WHERE id = ? AND session = ? AND owner_key = ?",
                        recorded_turn, sid, recorded_owner,
                    )
                else:
                    turn_rows = runtime.store.query(
                        "SELECT status FROM inbox WHERE id = ? AND session = ?",
                        recorded_turn, sid,
                    )
                if turn_rows and turn_rows[0]["status"] == "delivered":
                    wait_root = True
            watch_targets = [
                *([] if not wait_root else [sid]),
                *stopped_descendants,
            ]
            if watch_targets:
                settled = self._wait_runners_settled(
                    watch_targets, threading.current_thread(), deadline,
                ) and settled
            for child_sid in descendants:
                if self._stop_parked_descendant(
                    sid, child_sid, detail_prefix="ancestor stop",
                ):
                    if child_sid not in stopped_descendants:
                        stopped_descendants.append(child_sid)
            runtime.after_tree_stop(tree_ids, settled=settled)
            result = {
                "stopped": (
                    root_stopped
                    or recorded_turn is not None
                    or bool(withdrawn)
                    or bool(root_work)
                    or bool(stopped_descendants)
                ),
                "withdrawn": withdrawn,
                "stopped_descendants": stopped_descendants,
                "settled": settled,
            }
            runtime.store.save_stop_result(msg_id, result, owner_key=owner_key)
            return result
        finally:
            if marked:
                runtime.unmark_tree_stopping(tree_ids, descendants=descendants)
                if runtime.started:
                    for target in tree_ids:
                        runtime.dispatch(target)

    def _recover_unfinished_targeted_stop(
        self, sid, msg_id, source, row, payload, turn, decline_ask, withdrawn, *,
        fingerprint, actor, stop_detail, settle_timeout_seconds, owner_key="",
    ):
        """Recover a targeted stop that crashed after committing its stop row."""
        runtime = self.runtime
        info = runtime.store.session(sid)
        declined = self._stop_confined_waiting(
            sid, msg_id, source, turn, decline_ask,
            info=info, actor=actor, fingerprint=fingerprint,
            recovering_withdrawn=withdrawn, owner_key=owner_key,
        )
        if declined is not None:
            result = {**declined, "stopped_descendants": [], "settled": True}
            runtime.store.save_stop_result(msg_id, result, owner_key=owner_key)
            return result
        state = runtime.state(sid)
        wait_for_runner = False
        signaled = False
        with state.lock:
            if not runtime.accepting:
                raise Refused("the server is shutting down")
            running = state.running
            if (
                running is not None
                and running[1]["id"] == turn
                and (running[1].get("owner_key") or "") == owner_key
            ):
                control, _ = running
                control.stop_detail = stop_detail or f"stop from {source}"
                control.stop_actor = actor
                control.stop.set()
                signaled = True
                wait_for_runner = True
        if not wait_for_runner:
            turn_rows = runtime.store.query(
                "SELECT status FROM inbox WHERE id = ? AND session = ? AND owner_key = ?",
                turn, sid, owner_key,
            )
            if turn_rows and turn_rows[0]["status"] == "delivered":
                wait_for_runner = True
        deadline = time.monotonic() + float(settle_timeout_seconds)
        settled = (
            self._wait_runners_settled([sid], threading.current_thread(), deadline)
            if wait_for_runner else True
        )
        admitted = bool(payload.get("admitted") or "withdrawn" in payload)
        result = {
            "stopped": signaled or bool(withdrawn) or admitted or row["status"] == "queued",
            "withdrawn": withdrawn,
            "stopped_descendants": [],
            "settled": settled,
        }
        runtime.store.save_stop_result(msg_id, result, owner_key=owner_key)
        return result

    def stop_turn(self, sid, msg_id, source, *, turn=None, decline_ask=None,
                  expected_seq=None, settle_timeout_seconds=5.0, principal=None,
                  stop_root_ask=False):
        """Commit the stop and atomically stop and reap the descendant subtree."""
        runtime = self.runtime
        if expected_seq is not None:
            if type(expected_seq) is not int or expected_seq < 0:
                raise Refused("expected_seq must be a nonnegative integer")
        if turn is not None:
            if not (info := runtime.store.session(sid)) or not info.get("confinement"):
                raise Refused("Targeted stops require a confined session.")
        elif expected_seq is not None and runtime.store.session(sid) is None:
            raise Refused(f"no session {sid!r}")
        actor_dict, stop_detail = self._stop_actor_and_detail(source, principal)
        fingerprint = _stop_fingerprint(
            sid, turn, decline_ask, principal, source, expected_seq=expected_seq,
        )
        owner_key = _owner_key(principal)
        stop_key = msg_id if not owner_key else (owner_key, msg_id)
        with self._stops_lock:
            existing = self._in_flight_stops.get(stop_key)
            if existing is None:
                op = _StopOperation(sid, fingerprint)
                self._in_flight_stops[stop_key] = op
            else:
                op = None
        if existing is not None:
            if existing.sid != sid or existing.fingerprint != fingerprint:
                raise Refused("message id already used")
            wait_limit = max(float(settle_timeout_seconds) + 5.0, 10.0)
            if not existing.done.wait(wait_limit):
                return {
                    "stopped": True,
                    "withdrawn": [],
                    "stopped_descendants": [],
                    "settled": False,
                }
            if existing.error is not None:
                raise existing.error
            return copy.deepcopy(existing.result)
        try:
            if turn is not None:
                state = runtime.state(sid)
                seen_row = None
                mismatch = None
                with state.lock:
                    seen_row = runtime.store.inbox_row(
                        msg_id, owner_key=owner_key,
                    )
                    if seen_row is None and expected_seq is not None:
                        mismatch = runtime.check_expected_seq(sid, expected_seq)
                if seen_row is not None:
                    result = self._replay_or_recover_stop(
                        sid, msg_id, source, seen_row,
                        turn=turn, decline_ask=decline_ask,
                        fingerprint=fingerprint, actor=actor_dict,
                        stop_detail=stop_detail,
                        settle_timeout_seconds=settle_timeout_seconds,
                        owner_key=owner_key,
                    )
                    op.result = result
                    return result
                if mismatch is not None:
                    op.result = mismatch
                    return mismatch
                declined = self._stop_confined_waiting(
                    sid, msg_id, source, turn, decline_ask,
                    expected_seq=expected_seq, info=info, actor=actor_dict,
                    fingerprint=fingerprint, owner_key=owner_key,
                )
                if declined is not None:
                    if "_seen_row" in declined:
                        result = self._replay_or_recover_stop(
                            sid, msg_id, source, declined["_seen_row"],
                            turn=turn, decline_ask=decline_ask,
                            fingerprint=fingerprint, actor=actor_dict,
                            stop_detail=stop_detail,
                            settle_timeout_seconds=settle_timeout_seconds,
                            owner_key=owner_key,
                        )
                        op.result = result
                        return result
                    if declined.get("status") == "seq_advanced":
                        op.result = declined
                        return declined
                    result = {**declined, "stopped_descendants": [], "settled": True}
                    runtime.store.save_stop_result(msg_id, result, owner_key=owner_key)
                    op.result = result
                    return result
                result = self._stop_targeted_turn(
                    sid, msg_id, source, turn, expected_seq,
                    decline_ask=decline_ask, fingerprint=fingerprint,
                    actor=actor_dict, stop_detail=stop_detail,
                    settle_timeout_seconds=settle_timeout_seconds,
                    owner_key=owner_key,
                )
                op.result = result
                return result
            result = self._stop_tree(
                sid, msg_id, source,
                expected_seq=expected_seq,
                settle_timeout_seconds=settle_timeout_seconds,
                fingerprint=fingerprint,
                actor=actor_dict,
                stop_detail=stop_detail,
                owner_key=owner_key,
                stop_root_ask=stop_root_ask,
            )
            op.result = result
            return result
        except BaseException as exc:
            op.error = exc
            raise
        finally:
            with self._stops_lock:
                self._in_flight_stops.pop(stop_key, None)
            op.done.set()

    def _stop_targeted_turn(self, sid, msg_id, source, turn, expected_seq, *,
                            decline_ask=None, fingerprint=None,
                            actor=None, stop_detail=None, settle_timeout_seconds=5.0,
                            owner_key=""):
        runtime = self.runtime
        state = runtime.state(sid)
        withdrawn = []
        wait_for_runner = False
        seen_row = None
        immediate_result = None
        publish_withdrawn = []
        with state.lock:
            if not runtime.accepting:
                raise Refused("the server is shutting down")
            seen_row = runtime.store.inbox_row(
                msg_id, owner_key=owner_key,
            )
            if seen_row is None:
                if expected_seq is not None:
                    if mismatch := runtime.check_expected_seq(sid, expected_seq):
                        return mismatch
                running = state.running
                running_matches = (
                    running is not None
                    and running[1]["id"] == turn
                    and (not owner_key or running[1].get("owner_key", "") == owner_key)
                )
                if not running_matches:
                    rows = runtime.store.query(
                        "SELECT arrival, owner_key FROM inbox "
                        "WHERE id = ? AND session = ? AND status = 'queued' AND owner_key = ? "
                        "ORDER BY arrival LIMIT 1",
                        turn, sid, owner_key,
                    )
                    if not rows and not owner_key:
                        rows = runtime.store.query(
                            "SELECT arrival, owner_key FROM inbox "
                            "WHERE id = ? AND session = ? AND status = 'queued' "
                            "ORDER BY arrival LIMIT 1",
                            turn, sid,
                        )
                    if rows:
                        arrival = rows[0]["arrival"]
                        target_owner = rows[0]["owner_key"]
                        try:
                            withdrawn, immediate_result = runtime.store.withdraw_and_record_stop(
                                msg_id, sid, source, arrival,
                                actor=actor, turn=turn, turn_owner=target_owner,
                                decline_ask=decline_ask,
                                fingerprint=fingerprint,
                                owner_key=owner_key,
                            )
                        except ValueError as error:
                            raise Refused(str(error)) from None
                        if state.runner is not None:
                            state.withdrawn_before_start = arrival
                        publish_withdrawn = withdrawn
                    else:
                        immediate_result = {
                            "stopped": False, "withdrawn": [],
                            "stopped_descendants": [], "settled": True,
                        }
                        try:
                            runtime.store.record_stop(
                                msg_id, sid, source, actor=actor, turn=turn,
                                decline_ask=decline_ask, fingerprint=fingerprint,
                                result=immediate_result, owner_key=owner_key,
                            )
                        except ValueError as error:
                            raise Refused(str(error)) from None
                else:
                    control, row = running
                    try:
                        withdrawn = runtime.store.admit_stop(
                            msg_id, sid, source, row, actor=actor,
                            decline_ask=decline_ask, fingerprint=fingerprint,
                            owner_key=owner_key,
                        )
                    except ValueError as error:
                        raise Refused(str(error)) from None
                    control.stop_detail = stop_detail or f"stop from {source}"
                    control.stop_actor = actor
                    control.stop.set()
                    wait_for_runner = True
        if seen_row is not None:
            return self._replay_or_recover_stop(
                sid, msg_id, source, seen_row,
                turn=turn, decline_ask=decline_ask,
                fingerprint=fingerprint, actor=actor,
                stop_detail=stop_detail,
                settle_timeout_seconds=settle_timeout_seconds,
                owner_key=owner_key,
            )
        if immediate_result is not None:
            if publish_withdrawn:
                runtime.publish(sid, {"withdrawn": publish_withdrawn})
            return immediate_result
        if withdrawn:
            runtime.publish(sid, {"withdrawn": withdrawn})
        deadline = time.monotonic() + float(settle_timeout_seconds)
        settled = (
            self._wait_runners_settled([sid], threading.current_thread(), deadline)
            if wait_for_runner else True
        )
        result = {
            "stopped": True, "withdrawn": withdrawn,
            "stopped_descendants": [], "settled": settled,
        }
        runtime.store.save_stop_result(msg_id, result, owner_key=owner_key)
        return result

    def _stop_parked_descendant(self, root_sid, child_sid, *, detail_prefix="ancestor stop"):
        return self.end_parked_turn(child_sid, f"{detail_prefix} from {root_sid}")

    def end_parked_turn(self, sid, detail, *, refused_observation=None):
        """Close a stopped turn or a refused wake without running its model.

        A wake owns just one observation. A late refusal must never close the
        next question, or a turn which another runner is already continuing.
        """
        runtime = self.runtime
        state = runtime.state(sid)
        stopping = refused_observation is None
        with state.lock:
            if state.runner is not None or state.leaving or state.blocked:
                return False
            ask = runtime.store.open_ask(sid)
            if not ask or (not stopping and (
                ask["id"] != refused_observation or ask["kind"] != "observation"
                or runtime.is_stopping_tree(sid)
            )):
                return False
            if not runtime.hold_runner(state, threading.current_thread(), while_accepting=not stopping):
                return False
        try:
            lock = runtime.session_lock(sid)
            lock.acquire()
            try:
                log = runtime.log(sid, lock)
                pending = log.unfinished_turn()
                parked = timeline.parked_ask(pending, current_turn=True)
                if not parked or parked.entry.id != ask["id"]:
                    return False
                row = runtime.store.inbox_row(ask["turn"], owner_key=ask["turn_owner"])
                if not row or row["session"] != sid or pending[0].entry.get("inbox") != row["id"]:
                    return False
                info = runtime.store.session(sid)
                outcome = "stopped" if stopping else "failed"
                runtime.repair_end(log, pending, row, outcome, detail, stopped=stopping, info=info)
                runtime.turn_runner.settle_ended_ask(log, row, outcome, info=info)
                return True
            finally:
                lock.release()
        finally:
            with state.lock:
                runtime.let_go(state, leaving=not stopping)
            if not stopping:
                try:
                    runtime.turn_runner.publish_settled(sid)
                finally:
                    runtime.said_last_word(sid, state)

    def _stop_descendants(self, sid, descendants, *, detail_prefix="ancestor stop"):
        """Stop queued turns, running turns, parked asks, and background jobs across `descendants`."""
        runtime = self.runtime
        stopped_descendants = []
        work_handles = []
        for child_sid in descendants:
            child_state = runtime.state(child_sid)
            child_stopped = False
            maybe_parked = False
            with child_state.lock:
                def _withdraw_child_queued(db, _sid=child_sid):
                    rows = db.execute(
                        "SELECT id FROM inbox "
                        "WHERE session = ? AND status = 'queued' AND kind != 'stop' "
                        "ORDER BY arrival",
                        (_sid,),
                    ).fetchall()
                    if not rows:
                        return []
                    db.execute(
                        "UPDATE inbox SET status = 'done', "
                        "payload = json_set(payload, '$.withdrawn', 1) "
                        "WHERE session = ? AND status = 'queued' AND kind != 'stop'",
                        (_sid,),
                    )
                    return [r["id"] for r in rows]

                child_withdrawn = runtime.store.write(_withdraw_child_queued)
                if child_withdrawn:
                    child_stopped = True
                child_running = child_state.running
                if child_running is not None:
                    child_control, _ = child_running
                    child_control.stop_detail = f"{detail_prefix} from {sid}"
                    child_control.stop.set()
                    child_stopped = True
                # Include transitioning or leaving runners so settlement waits for them.
                if child_state.runner is not None or child_state.leaving:
                    child_stopped = True
                elif not child_state.blocked and runtime.store.open_ask(child_sid) is not None:
                    maybe_parked = True
            if child_withdrawn:
                runtime.notify_withdrawn(child_sid, child_withdrawn)
            if maybe_parked and self._stop_parked_descendant(
                sid, child_sid, detail_prefix=detail_prefix,
            ):
                child_stopped = True
            child_work = runtime.stop_session_work(child_sid, by="ancestor_stop")
            if child_work:
                work_handles.extend(child_work)
                child_stopped = True
            if child_stopped:
                stopped_descendants.append(child_sid)
        return stopped_descendants, work_handles

    def _stop_tree(self, sid, msg_id, source, *, expected_seq=None, settle_timeout_seconds=5.0,
                   fingerprint=None, actor=None, stop_detail=None, owner_key="",
                   stop_root_ask=False):
        runtime = self.runtime
        state = runtime.state(sid)
        root_stopped = False
        withdrawn = []
        stopped_descendants = []
        work_handles = []
        root_work = []
        settled = True
        descendants = []
        tree_ids = []
        marked = False
        recorded_stop = False
        seen_row = None
        try:
            # Freeze the descendant snapshot under tree_stop_gate, then validate
            # accepting/seen/expected_seq under state.lock before marking the tree
            # stopping so rejected stops never mutate state.
            with runtime.tree_stop_gate.exclusive():
                descendants = runtime.descendant_sessions(sid)
                with state.lock:
                    if not runtime.accepting:
                        raise Refused("the server is shutting down")
                    seen_row = runtime.store.inbox_row(
                        msg_id, owner_key=owner_key,
                    )
                    if seen_row is None:
                        session_row = runtime.store.session(sid)
                        if session_row is None:
                            if expected_seq is not None:
                                raise Refused(f"no session {sid!r}")
                            return {
                                "stopped": False, "withdrawn": [],
                                "stopped_descendants": [], "settled": True,
                            }
                        if expected_seq is not None:
                            if mismatch := runtime.check_expected_seq(sid, expected_seq):
                                return mismatch
                        tree_ids = [sid, *descendants]
                        runtime.mark_tree_stopping(tree_ids, descendants=descendants)
                        marked = True
                        extra_writes = runtime.stop_commit_writers(sid)
                        running = state.running
                        if session_row["state"] == "waiting":
                            parked = runtime.store.open_ask(sid)
                            if parked and parked.get("kind") == "observation":
                                stop_root_ask = True
                        if running is not None:
                            control, row = running
                            log = runtime.read_log(sid)
                            pending = log.unfinished_turn()
                            parked = timeline.parked_ask(pending, current_turn=True)
                            is_parked_ask = parked is not None
                            if parked and parked.entry.get("kind") == "observation":
                                stop_root_ask = True
                                root_stopped = True
                            can_stop_running = (
                                (pending and not is_parked_ask)
                                or (stop_root_ask and not is_parked_ask)
                            )
                            if can_stop_running:
                                try:
                                    withdrawn = runtime.store.admit_stop(
                                        msg_id, sid, source, row,
                                        actor=actor, fingerprint=fingerprint,
                                        owner_key=owner_key,
                                        extra_writes=extra_writes,
                                    )
                                except ValueError as error:
                                    raise Refused(str(error)) from None
                                runtime.notify_stop_committed(sid)
                                control.stop_detail = stop_detail or f"stop from {source}"
                                control.stop_actor = actor
                                control.stop.set()
                                root_stopped = True
                                recorded_stop = True
                        if not recorded_stop:
                            # Scope pre-turn-input root withdrawal strictly to owned child reaping
                            # (`stop_root_ask=True`) so ordinary root stops keep 7.18.1 semantics.
                            should_withdraw = bool(stop_root_ask and running is None)
                            try:
                                _, queued_ids = runtime.store.record_root_stop(
                                    msg_id, sid, source,
                                    actor=actor, fingerprint=fingerprint,
                                    owner_key=owner_key,
                                    withdraw_queued=should_withdraw,
                                    extra_writes=extra_writes,
                                )
                            except ValueError as error:
                                raise Refused(str(error)) from None
                            runtime.notify_stop_committed(sid)
                            recorded_stop = True
                            if queued_ids:
                                withdrawn = queued_ids
                                root_stopped = True
                            elif should_withdraw and (state.runner is not None or state.leaving):
                                root_stopped = True
            if seen_row is not None:
                return self._replay_or_recover_stop(
                    sid, msg_id, source, seen_row,
                    turn=None, decline_ask=None,
                    fingerprint=fingerprint, actor=actor,
                    stop_detail=stop_detail,
                    settle_timeout_seconds=settle_timeout_seconds,
                    owner_key=owner_key,
                )
            if withdrawn:
                runtime.publish(sid, {"withdrawn": withdrawn})
                runtime.notify_withdrawn(sid, withdrawn)
            root_info = runtime.store.session(sid)
            root_by = (
                "ancestor_stop"
                if root_info is not None and root_info.get("started_by") == "zero"
                else "root_stop"
            )
            root_work = runtime.stop_session_work(sid, by=root_by)
            work_handles.extend(root_work)
            stopped_descendants, child_work = self._stop_descendants(
                sid, descendants, detail_prefix="ancestor stop",
            )
            work_handles.extend(child_work)
            deadline = time.monotonic() + float(settle_timeout_seconds)
            for service, handles in work_handles:
                if not service.wait_stopped_work(handles, deadline):
                    settled = False
            watch_targets = [
                *([] if not root_stopped else [sid]),
                *stopped_descendants,
            ]
            current_thread = threading.current_thread()
            if watch_targets:
                settled = self._wait_runners_settled(
                    watch_targets, current_thread, deadline,
                ) and settled
            # Sweep any descendant (and owned root child when requested) that parked on an ask.
            if stop_root_ask and self._stop_parked_descendant(
                sid, sid, detail_prefix="ancestor stop",
            ):
                root_stopped = True
            for child_sid in descendants:
                if self._stop_parked_descendant(
                    sid, child_sid, detail_prefix="ancestor stop",
                ):
                    if child_sid not in stopped_descendants:
                        stopped_descendants.append(child_sid)
            runtime.after_tree_stop(tree_ids, settled=settled)
            result = {
                "stopped": root_stopped or bool(root_work) or bool(stopped_descendants),
                "withdrawn": withdrawn,
                "stopped_descendants": stopped_descendants,
                "settled": settled,
            }
            if recorded_stop:
                runtime.store.save_stop_result(msg_id, result, owner_key=owner_key)
            return result
        finally:
            if marked:
                runtime.unmark_tree_stopping(tree_ids, descendants=descendants)
                if runtime.started:
                    for target in tree_ids:
                        runtime.dispatch(target)

    def stop_descendants_for_timeout(
        self, sid, *, expected_control=None, stop_detail=None, settle_timeout_seconds=5.0,
    ):
        """Stop and reap `sid`'s descendant subtree (and own jobs if subagent) on timeout.

        When `expected_control` is supplied, validates under `tree_stop_gate.exclusive()`
        and `state.lock` that the expiring turn is still the active running generation
        before marking stopping or signaling `expected_control`, so a stale timeout
        callback can never stop a later turn's children.
        """
        runtime = self.runtime
        state = runtime.state(sid)
        with runtime.tree_stop_gate.exclusive():
            if expected_control is not None:
                with state.lock:
                    running = state.running
                    if running is None or running[0] is not expected_control:
                        return {
                            "stopped_descendants": [],
                            "settled": True,
                            "matched": False,
                        }
                    descendants = runtime.descendant_sessions(sid)
                    tree_ids = [sid, *descendants]
                    runtime.mark_tree_stopping(tree_ids, descendants=descendants)
                    expected_control.stop_outcome = "timed_out"
                    if stop_detail is not None:
                        expected_control.stop_detail = stop_detail
                    expected_control.stop.set()
            else:
                descendants = runtime.descendant_sessions(sid)
                tree_ids = [sid, *descendants]
                runtime.mark_tree_stopping(tree_ids, descendants=descendants)
        work_handles = []
        settled = True
        try:
            root_info = runtime.store.session(sid)
            if root_info is not None and root_info.get("started_by") == "zero":
                work_handles.extend(runtime.stop_session_work(sid, by="ancestor_stop"))
            stopped_descendants, child_work = self._stop_descendants(
                sid, descendants, detail_prefix="ancestor timeout",
            )
            work_handles.extend(child_work)
            deadline = time.monotonic() + float(settle_timeout_seconds)
            for service, handles in work_handles:
                if not service.wait_stopped_work(handles, deadline):
                    settled = False
            if stopped_descendants:
                settled = self._wait_runners_settled(
                    stopped_descendants, threading.current_thread(), deadline,
                ) and settled
            for child_sid in descendants:
                if self._stop_parked_descendant(
                    sid, child_sid, detail_prefix="ancestor timeout",
                ):
                    if child_sid not in stopped_descendants:
                        stopped_descendants.append(child_sid)
            runtime.after_tree_stop(tree_ids, settled=settled)
        finally:
            runtime.unmark_tree_stopping(tree_ids, descendants=descendants)
            if runtime.started:
                for target in tree_ids:
                    runtime.dispatch(target)
        return {
            "stopped_descendants": stopped_descendants,
            "settled": settled,
            "matched": True,
        }

    def _wait_runners_settled(self, sids, current_thread, deadline):
        runtime = self.runtime
        while True:
            still_busy = False
            for target in sids:
                target_state = runtime.state(target)
                with target_state.lock:
                    runner = target_state.runner
                    if (runner is not None and runner is not current_thread) or target_state.leaving:
                        still_busy = True
                        break
            if not still_busy:
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            with runtime.activity:
                runtime.activity.wait(min(0.05, remaining))

    def _stop_confined_waiting(self, sid, msg_id, source, turn, decline_ask, *,
                               expected_seq=None, info=None, actor=None,
                               fingerprint=None, recovering_withdrawn=None,
                               owner_key=""):
        runtime = self.runtime
        ask = runtime.store.open_ask(sid)
        ask_owner = (ask.get("turn_owner") or "") if ask is not None else ""
        if (
            ask is None
            or ask["turn"] != turn
            or ask_owner != owner_key
            or (decline_ask is not None and ask["id"] != decline_ask)
        ):
            return None
        seen_row = None
        with runtime.held(sid, "The confined session is still settling."):
            lock = runtime.session_lock(sid)
            lock.acquire()
            try:
                log = runtime.log(sid, lock)
                pending = log.unfinished_turn()
                parked = timeline.parked_ask(pending, current_turn=True)
                if (
                    parked is None
                    or parked.entry.id != ask["id"]
                    or pending[0].entry.get("inbox") != turn
                    or attribution.entry_owner_key(pending[0].entry) != owner_key
                ):
                    return None
                turn_rows = runtime.store.query(
                    "SELECT * FROM inbox WHERE id = ? AND session = ? AND owner_key = ? "
                    "ORDER BY (status = 'delivered') DESC, arrival DESC LIMIT 1",
                    turn, sid, owner_key,
                )
                if not turn_rows:
                    return None
                row = turn_rows[0]
                if recovering_withdrawn is not None:
                    withdrawn = list(recovering_withdrawn)
                else:
                    # Single ordering point with admit_to_session under state.lock.
                    with runtime.state(sid).lock:
                        if not runtime.accepting:
                            raise Refused("the server is shutting down")
                        seen_row = runtime.store.inbox_row(
                            msg_id, owner_key=owner_key,
                        )
                        if seen_row is None and expected_seq is not None:
                            if mismatch := runtime.check_expected_seq(sid, expected_seq):
                                return mismatch
                        if seen_row is None:
                            try:
                                withdrawn = runtime.store.admit_stop(
                                    msg_id, sid, source, row,
                                    actor=actor, decline_ask=decline_ask,
                                    fingerprint=fingerprint, owner_key=owner_key,
                                )
                            except ValueError as error:
                                raise Refused(str(error)) from None
                if seen_row is None:
                    runtime.repair_end(
                        log, pending, row, "declined", "The bridge declined the question.",
                        info=info, actor=actor,
                    )
                    branch = log.branch()
                    end = branch[-1]
                    services = [service.rebuild for service in runtime.services.values()]
                    writes, prepared = runtime.turn_runner.prepare_receipts(sid, branch, end, info=info)
                    tracked = runtime.turn_runner.is_tracked_terminal(sid, end, writes, info=info)
                    runtime.store.rebuild(
                        sid, rebuild.kernel_rows(branch), branch, services,
                        receipt=end, receipt_writes=writes, record_receipt=tracked,
                    )
                    runtime.store.finish(row["arrival"], sid, "idle", log.last_seq)
            finally:
                lock.release()
            if seen_row is None:
                if withdrawn:
                    runtime.publish(sid, {"withdrawn": withdrawn})
                runtime.turn_ended(
                    sid, "declined", records=branch, receipt=end, info=info, prepared=prepared,
                )
        if seen_row is not None:
            return {"_seen_row": seen_row}
        return {"stopped": True, "withdrawn": withdrawn}
