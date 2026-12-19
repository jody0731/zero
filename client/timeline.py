"""Follow the human conversation timeline, including reads of a prior request after a rewind."""

import math
import re
import time

from client.connection import OMITTED, NotRunning, ProtocolError, WaitDisconnected
from client.local import LocalClient


DEFAULT_WAIT_TIMEOUT_SECONDS = 300.0
MAX_WIRE_WAIT_SECONDS = 3600.0
RECONNECT_INITIAL_SLEEP_SECONDS = 0.05
RECONNECT_MAX_SLEEP_SECONDS = 0.25
DEFAULT_READ_LIMIT = 100
MAX_READ_LIMIT = 500
_CONTROL_OR_BRACKET = re.compile(r"[\x00-\x1f\x7f\[\]]+")
_TERMINAL_SOURCE_RE = re.compile(r"terminal-[0-9]+")


def _normalize_wait_sessions(sessions):
    """Normalize `sessions` entries to `[{'session_id': str, 'after_seq': int|None}]`."""
    if not isinstance(sessions, (list, tuple)) or not sessions:
        raise ValueError("sessions must be a nonempty sequence of session entries.")
    normalized = []
    for item in sessions:
        if isinstance(item, str):
            normalized.append({"session_id": item, "after_seq": None})
        elif isinstance(item, dict):
            sid = item.get("session_id")
            if not isinstance(sid, str) or not sid:
                raise ValueError("each sessions entry needs a nonempty session_id.")
            entry = {"session_id": sid}
            if "after_seq" in item:
                entry["after_seq"] = item["after_seq"]
            normalized.append(entry)
        elif isinstance(item, (tuple, list)) and len(item) == 2:
            normalized.append({"session_id": item[0], "after_seq": item[1]})
        else:
            raise ValueError(
                "sessions entries must be dicts {'session_id', 'after_seq'}, "
                "(session_id, after_seq) pairs, or session_id strings."
            )
    return normalized


def _extract_reply_from_turn_end(rec):
    """Extract `{answer, why, next}` from one `sessions/turn_end` wire record."""
    if not isinstance(rec, dict):
        return None
    entry = rec.get("entry")
    if not isinstance(entry, dict) or entry.get("type") != "sessions/turn_end":
        return None
    fields = entry.get("fields") if isinstance(entry.get("fields"), dict) else {}
    raw_reply = fields.get("reply")
    answer = fields.get("answer")
    outcome = fields.get("outcome")
    has_reply = isinstance(raw_reply, dict)
    has_answer = isinstance(answer, str) and (bool(answer) or outcome == "answered")
    if not has_reply and not has_answer:
        return None
    next_raw = (
        raw_reply.get("next")
        if has_reply and isinstance(raw_reply.get("next"), dict)
        else {}
    )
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


def _status_from_turn_end_record(rec):
    entry = rec.get("entry") if isinstance(rec, dict) else None
    fields = entry.get("fields") if isinstance(entry, dict) and isinstance(entry.get("fields"), dict) else {}
    outcome = fields.get("outcome")
    if outcome == "answered":
        return "answered"
    if outcome == "blocked_on_approval":
        return "blocked_on_approval"
    if outcome in ("stopped", "interrupted", "cancelled"):
        return "stopped"
    return "failed"


def _is_user_source(source):
    return source in ("web", "cli", "user") or (
        isinstance(source, str) and _TERMINAL_SOURCE_RE.fullmatch(source) is not None
    )


def _actor_caller_scope(actor):
    """Canonical idempotency namespace key matching `server/idempotency.py:caller_scope`."""
    if not isinstance(actor, dict):
        return None
    kind = actor.get("kind")
    if kind == "user":
        return ""
    raw_id = actor.get("id")
    if isinstance(kind, str) and isinstance(raw_id, str):
        clean_id = _CONTROL_OR_BRACKET.sub("", raw_id).strip()[:128]
        if clean_id:
            return f"{kind}:{clean_id}"
    return None


def _source_caller_scope(source):
    if _is_user_source(source):
        return ""
    if source == "mcp":
        return "caller:mcp"
    if isinstance(source, str) and source.strip():
        clean_id = _CONTROL_OR_BRACKET.sub("", source).strip()[:64] or "caller"
        return f"caller:{clean_id}"
    return "caller:unknown"


def _client_caller_scope(connection):
    actor = getattr(connection, "actor", None)
    if actor is not None:
        scope = _actor_caller_scope(actor)
        if scope is not None:
            return scope
    return _source_caller_scope(getattr(connection, "source", None))


def _entry_caller_scope(rec):
    entry = rec.get("entry") if isinstance(rec, dict) else None
    if not isinstance(entry, dict):
        return ""
    fields = entry.get("fields") if isinstance(entry.get("fields"), dict) else {}
    if isinstance(fields.get("actor"), dict):
        scope = _actor_caller_scope(fields["actor"])
        if scope is not None:
            return scope
    source = fields.get("source")
    if source is not None:
        return _source_caller_scope(source)
    return ""


def _find_turn_receipt(records, msg_id, *, caller_scope=None):
    """Find `(start_record, turn_end_record, turn_events)` for `(caller_scope, msg_id)`.

    Derives the turn's owning caller strictly from the submitting input record
    (never from `turn_end.actor`, which can belong to a different caller who
    stopped the turn).
    """
    if not msg_id or not records:
        return None, None, []
    opening = None
    turn_inbox = None
    for idx, rec in enumerate(records):
        entry = rec.get("entry") if isinstance(rec, dict) else None
        if not isinstance(entry, dict):
            continue
        etype = entry.get("type")
        fields = entry.get("fields") if isinstance(entry.get("fields"), dict) else {}
        inbox = fields.get("inbox")
        if etype == "sessions/turn_end":
            if opening is not None and turn_inbox in (None, inbox):
                return records[opening], rec, list(records[opening:idx + 1])
            if turn_inbox is None and inbox == msg_id:
                # Only a complete history can establish a standalone refusal.
                if caller_scope is None or _entry_caller_scope(rec) == caller_scope:
                    return rec, rec, [rec]
            turn_inbox = opening = None
        elif etype == "sessions/rewind_note":
            turn_inbox = opening = None
        elif etype in ("chat/user_message", "sessions/notice", "sessions/answer"):
            # Steers and ask replies belong to the enclosing turn.
            if etype != "sessions/answer" and not fields.get("steer"):
                turn_inbox = inbox
                opening = None
            if inbox == msg_id and (caller_scope is None or _entry_caller_scope(rec) == caller_scope):
                opening = idx
    if opening is not None:
        return records[opening], None, list(records[opening:])
    return None, None, []


def _historical_effective_pins(records, up_to_seq, current_pins):
    """Reconstruct `effective_pins` as of `up_to_seq` so later retunes never overwrite
    a replayed historical turn's pins."""
    if not isinstance(current_pins, dict):
        return current_pins
    pins = dict(current_pins)
    if not records:
        return pins

    # Roll back any switches recorded AFTER up_to_seq using their `from` values.
    for rec in reversed(records):
        if not isinstance(rec, dict):
            continue
        seq = rec.get("seq")
        if not isinstance(seq, int) or seq <= up_to_seq:
            continue
        entry = rec.get("entry")
        if not isinstance(entry, dict):
            continue
        etype = entry.get("type")
        fields = entry.get("fields") if isinstance(entry.get("fields"), dict) else {}
        if etype == "sessions/switch_note" or (
            etype == "sessions/harness_note" and fields.get("kind") == "switch"
        ):
            prior = fields.get("from")
            if isinstance(prior, dict):
                for key, value in prior.items():
                    pins[key] = value
                    if key == "thinking_effort":
                        pins["effort"] = value

    # Replay header and switches up to up_to_seq so unlogged pending switches also roll back.
    for rec in records:
        if not isinstance(rec, dict):
            continue
        seq = rec.get("seq")
        if not isinstance(seq, int) or seq > up_to_seq:
            break
        entry = rec.get("entry")
        if not isinstance(entry, dict):
            continue
        etype = entry.get("type")
        fields = entry.get("fields") if isinstance(entry.get("fields"), dict) else {}
        if etype == "sessions/header":
            if fields.get("model") is not None:
                pins["model"] = fields["model"]
            if fields.get("mode") is not None:
                pins["mode"] = fields["mode"]
        elif etype == "sessions/switch_note" or (
            etype == "sessions/harness_note" and fields.get("kind") == "switch"
        ):
            target = fields.get("to")
            if isinstance(target, dict):
                for key, value in target.items():
                    pins[key] = value
                    if key == "thinking_effort":
                        pins["effort"] = value

    return pins


def _receipt_from_turn_end(sid, meta, turn_end_rec, turn_events, *, effective_pins=OMITTED):
    """Build the timeline result directly from a matched `turn_end` record."""
    entry = turn_end_rec.get("entry") or {}
    fields = entry.get("fields") if isinstance(entry.get("fields"), dict) else {}
    status = _status_from_turn_end_record(turn_end_rec)
    pending_ask = (
        fields.get("pending_ask")
        if status == "blocked_on_approval"
        else None
    )
    git_state = fields.get("git_state")
    if git_state is None and fields.get("git_state_error") is None:
        git_state = meta.get("git_state")
    pins_value = (
        meta.get("effective_pins") if effective_pins is OMITTED else effective_pins
    )
    return {
        "session_id": sid,
        "project_id": meta.get("project_id"),
        "status": status,
        "seq": turn_end_rec["seq"],
        "effective_pins": pins_value,
        "reply": _extract_reply_from_turn_end(turn_end_rec),
        "pending_ask": pending_ask,
        "git_state": git_state,
        "usage": fields.get("usage"),
        "events": turn_events,
    }


def check_duration(timeout_seconds, *, allow_zero=False):
    if timeout_seconds is None:
        return None
    if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float)):
        raise ValueError("timeout_seconds must be a number.")
    try:
        value = float(timeout_seconds)
    except OverflowError:
        raise ValueError("timeout_seconds must be a finite number.") from None
    if not math.isfinite(value):
        raise ValueError("timeout_seconds must be a finite number.")
    if allow_zero:
        if value < 0:
            raise ValueError("timeout_seconds must be >= 0.")
    elif value <= 0:
        raise ValueError("timeout_seconds must be > 0.")
    return value


def _validate_read_limit(limit):
    if limit is None:
        return DEFAULT_READ_LIMIT
    if isinstance(limit, bool) or not isinstance(limit, int) or not (1 <= limit <= MAX_READ_LIMIT):
        raise ValueError(f"limit must be an integer between 1 and {MAX_READ_LIMIT}.")
    return limit


class Timeline(LocalClient):
    """Read a conversation or submit a message and track its receipt under the same caller identity."""

    def submit(
        self,
        prompt,
        *,
        session_id=None,
        workspace=None,
        project_id=OMITTED,
        worktree=None,
        fork_session_id=None,
        fork_seq=None,
        model=None,
        effort=OMITTED,
        mode=None,
        network=None,
        writable_paths=None,
        subagents=OMITTED,
        subagent_model=OMITTED,
        subagent_effort=OMITTED,
        skills=None,
        ask_policy=None,
        budget_weighted_tokens=None,
        timeout_seconds=None,
        expected_seq=None,
        wait=True,
        request_id=None,
        attachments=None,
        reply_to=None,
        choice=None,
        title=None,
        when_busy="steer",
    ):
        """Start, continue, or fork a Z.E.R.O. session, optionally waiting for settlement."""
        receipt, _ack = self.submit_with_ack(
            prompt,
            session_id=session_id,
            workspace=workspace,
            project_id=project_id,
            worktree=worktree,
            fork_session_id=fork_session_id,
            fork_seq=fork_seq,
            model=model,
            effort=effort,
            mode=mode,
            network=network,
            writable_paths=writable_paths,
            subagents=subagents,
            subagent_model=subagent_model,
            subagent_effort=subagent_effort,
            skills=skills,
            ask_policy=ask_policy,
            budget_weighted_tokens=budget_weighted_tokens,
            timeout_seconds=timeout_seconds,
            expected_seq=expected_seq,
            wait=wait,
            request_id=request_id,
            attachments=attachments,
            reply_to=reply_to,
            choice=choice,
            title=title,
            when_busy=when_busy,
            default_ask_policy="return_to_caller",
        )
        return receipt

    def _request_snapshot(self, sid, msg_id, scope):
        # Delivery must precede the read. A completed delivery must already
        # have a record unless withdrawn or left behind by a rewind.
        delivery = self.connection.deliveries(sid, [msg_id]).get(msg_id)
        full = self.connection.read(sid, after=0, limit=None)
        records = full.get("records") or ()
        opening, end, events = _find_turn_receipt(records, msg_id, caller_scope=scope)
        if opening is None and delivery in ("done", "withdrawn"):
            raise ProtocolError(
                f"Request {msg_id!r} is no longer on the active branch "
                "(rewound or withdrawn). A new message needs a new request_id."
            )
        receipt = None
        if end is not None:
            pins = _historical_effective_pins(records, end["seq"], full.get("effective_pins"))
            receipt = _receipt_from_turn_end(sid, full, end, events, effective_pins=pins)
        return full, opening, receipt

    def _window_receipt(self, sid, msg_id, scope, records, *, from_start, single_snapshot, meta=None):
        opening, end, events = _find_turn_receipt(records, msg_id, caller_scope=scope)
        if end is None:
            return None
        # Polls can straddle a rewind. A window starting mid-turn can also
        # make another caller's terminal look like a standalone refusal.
        if not single_snapshot or (opening is end and not from_start):
            _, _, receipt = self._request_snapshot(sid, msg_id, scope)
            return receipt
        if meta is None:
            meta = self.connection.read(sid, limit=0)
        return _receipt_from_turn_end(sid, meta, end, events)

    def submit_with_ack(
        self,
        prompt,
        *,
        session_id=None,
        workspace=None,
        project_id=OMITTED,
        worktree=None,
        fork_session_id=None,
        fork_seq=None,
        model=None,
        effort=OMITTED,
        mode=None,
        network=None,
        writable_paths=None,
        subagents=OMITTED,
        subagent_model=OMITTED,
        subagent_effort=OMITTED,
        skills=None,
        ask_policy=None,
        budget_weighted_tokens=None,
        timeout_seconds=None,
        expected_seq=None,
        wait=True,
        request_id=None,
        attachments=None,
        reply_to=None,
        choice=None,
        title=None,
        when_busy="steer",
        default_ask_policy="return_to_caller",
    ):
        """Internal runner returning `(canonical_receipt, raw_ack)` for CLI parity."""
        wait_flag = True if wait is None else bool(wait)
        validated_timeout = check_duration(timeout_seconds, allow_zero=False)

        if session_id is not None:
            # Fail closed on create-only options passed to an existing session.
            create_only = [
                name for name, bad in (
                    ("worktree", worktree is not None),
                    ("project_id", project_id is not OMITTED),
                    ("fork_session_id", fork_session_id is not None),
                    ("fork_seq", fork_seq is not None),
                    ("workspace", workspace is not None),
                ) if bad
            ]
            if create_only:
                joined = ", ".join(create_only)
                raise ValueError(
                    f"Cannot specify {joined} when continuing an existing session_id."
                )
        elif fork_session_id is None:
            # Mirror Charter §3.2 default for brand-new (non-fork) sessions when configured.
            if ask_policy is None and default_ask_policy is not None:
                ask_policy = default_ask_policy

        # Preserve the pre-admission cursor even when the observer returns immediately.
        before_seq = 0
        pre_pins = None
        pre_tail_seq = None
        if session_id is not None:
            pre_read = self.connection.read(session_id, limit=0)
            pre_pins = pre_read.get("effective_pins") or {}
            pre_tail_seq = pre_read.get("tail_seq", 0)
            before_seq = expected_seq if expected_seq is not None else pre_tail_seq
        elif fork_session_id is not None:
            parent_read = self.connection.read(fork_session_id, limit=0)
            pre_pins = parent_read.get("effective_pins") or {}

        pinned = model is not None or effort is not OMITTED or (pre_pins or {}).get("model_pin")
        require_registration_id = None
        stale_expected_seq = (
            session_id is not None
            and expected_seq is not None
            and pre_tail_seq is not None
            and pre_tail_seq > expected_seq
        )
        if pinned and reply_to is None and (request_id is not None or not stale_expected_seq):
            hello_info = None
            effective_model = model or (pre_pins or {}).get("model")
            if effective_model is None:
                hello_info = self.connection.hello()
                effective_model = hello_info.get("model")
            if effort is not OMITTED:
                effective_effort = "default" if effort is None else effort
            elif pre_pins is not None:
                effective_effort = pre_pins.get("thinking_effort", "default")
            else:
                if hello_info is None:
                    hello_info = self.connection.hello()
                effective_effort = hello_info.get("thinking_effort") or "default"
            if effective_model:
                certified_reg_id = self._certify_selection(
                    effective_model, effective_effort,
                )
                if certified_reg_id is not None:
                    require_registration_id = certified_reg_id

        # Pass continuation pin/setting overrides atomically in session/submit
        # (never via a separate pre-submit session/set), and keep timeout_seconds
        # strictly as this call's wait ceiling (never a persisted session pin).
        send_kwargs = {
            "session": session_id,
            "mode": mode,
            "network": network,
            "model": model,
            "ask_policy": ask_policy,
            "writable_paths": writable_paths,
            "budget_weighted_tokens": budget_weighted_tokens,
            "reply_to": reply_to,
            "when_busy": when_busy,
            "choice": choice,
            "attachments": attachments,
            "expected_seq": expected_seq,
            "skills": skills,
            "request_id": request_id,
            "title": title,
        }
        if effort is not OMITTED:
            send_kwargs["effort"] = effort
        if subagents is not OMITTED:
            send_kwargs["subagents"] = subagents
        if subagent_model is not OMITTED:
            send_kwargs["subagent_model"] = subagent_model
        if subagent_effort is not OMITTED:
            send_kwargs["subagent_effort"] = subagent_effort
        if require_registration_id is not None:
            send_kwargs["require_registration_id"] = require_registration_id
        if session_id is None:
            send_kwargs.update({
                "workspace": str(workspace) if workspace is not None else None,
                "worktree": worktree,
                "fork_session_id": fork_session_id,
                "fork_seq": fork_seq,
            })
            if project_id is not OMITTED:
                send_kwargs["project_id"] = project_id

        ack = self.connection.send(prompt, **send_kwargs)
        sid = ack.get("session") or session_id
        msg_id = ack.get("id")
        my_scope = _client_caller_scope(self.connection)

        if ack.get("status") == "seq_advanced":
            meta = self.connection.read(sid, limit=0)
            return {
                "session_id": sid,
                "project_id": meta.get("project_id"),
                "status": "seq_advanced",
                "seq": ack["current_seq"],
                "effective_pins": meta.get("effective_pins"),
                "reply": None,
                "pending_ask": meta.get("pending_ask"),
                "git_state": meta.get("git_state"),
                "usage": meta.get("usage"),
                "events": ack.get("events", []),
            }, ack

        # On idempotent request_id replay (admitted=False), resolve the exact
        # caller-scoped admitted turn BEFORE the wait=False early return so both
        # wait=True and wait=False return the original settled turn (with its
        # historical effective_pins) or an in-flight cursor strictly before turn_end.
        replay_start = None
        if ack.get("admitted") is False and msg_id:
            full, replay_start, receipt = self._request_snapshot(sid, msg_id, my_scope)
            if receipt is not None:
                return receipt, ack
            if not wait_flag:
                replay_seq = (
                    max(0, replay_start["seq"] - 1)
                    if replay_start is not None
                    else before_seq
                )
                return {
                    "session_id": sid,
                    "project_id": full.get("project_id"),
                    "status": "running",
                    "seq": replay_seq,
                    "effective_pins": full.get("effective_pins"),
                    "reply": None,
                    "pending_ask": full.get("pending_ask"),
                    "git_state": full.get("git_state"),
                    "usage": full.get("usage"),
                    "events": [],
                }, ack

        if not wait_flag:
            meta = self.connection.read(sid, after=before_seq, limit=MAX_READ_LIMIT)
            receipt = self._window_receipt(
                sid, msg_id, my_scope, meta.get("records") or (),
                from_start=not before_seq and not meta.get("earlier_count"),
                single_snapshot=True, meta=meta,
            )
            if receipt is not None:
                return receipt, ack
            return {
                "session_id": sid,
                "project_id": meta.get("project_id"),
                "status": "running",
                "seq": before_seq,
                "effective_pins": meta.get("effective_pins"),
                "reply": None,
                "pending_ask": meta.get("pending_ask"),
                "git_state": meta.get("git_state"),
                "usage": meta.get("usage"),
                "events": [],
            }, ack

        if ack.get("admitted") is False:
            cursor = max(0, replay_start["seq"] - 1) if replay_start is not None else 0
        else:
            cursor = before_seq
        deadline = (
            None
            if validated_timeout is None
            else time.monotonic() + validated_timeout
        )
        accumulated_events = []
        last_item = None

        while True:
            if deadline is None:
                chunk_timeout = DEFAULT_WAIT_TIMEOUT_SECONDS
            else:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                chunk_timeout = min(remaining, MAX_WIRE_WAIT_SECONDS)
            waited = self.wait(
                [{"session_id": sid, "after_seq": cursor}],
                wait_for="turn_settled",
                timeout_seconds=chunk_timeout,
            )
            if waited["ready"]:
                item = waited["ready"][0]
                first_response = last_item is None
                last_item = item
                item_events = item.get("events") or ()
                if item_events:
                    accumulated_events.extend(item_events)
                if item["status"] == "deleted":
                    return {
                        "session_id": sid,
                        "project_id": None,
                        "status": "deleted",
                        "seq": item["seq"],
                        "effective_pins": None,
                        "reply": None,
                        "pending_ask": None,
                        "git_state": None,
                        "usage": None,
                        "events": accumulated_events,
                    }, ack
                if msg_id:
                    receipt = self._window_receipt(
                        sid, msg_id, my_scope, accumulated_events, from_start=cursor == 0,
                        single_snapshot=first_response and ack.get("admitted") is not False,
                    )
                    if receipt is not None:
                        return receipt, ack
                if item["status"] != "running":
                    break
                # Never advance cursor past a terminal turn_end while still looping
                # as running unless a newer event already started a subsequent turn.
                last_ev = item_events[-1] if item_events else None
                last_ev_entry = last_ev.get("entry") if isinstance(last_ev, dict) else None
                if isinstance(last_ev_entry, dict) and last_ev_entry.get("type") == "sessions/turn_end":
                    next_cursor = cursor
                    for ev in item_events:
                        ev_entry = ev.get("entry") if isinstance(ev, dict) else None
                        if isinstance(ev_entry, dict) and ev_entry.get("type") == "sessions/turn_end":
                            break
                        ev_seq = ev.get("seq")
                        if isinstance(ev_seq, int) and ev_seq > next_cursor:
                            next_cursor = ev_seq
                    cursor = next_cursor
                else:
                    cursor = item["seq"]
                if deadline is not None and time.monotonic() >= deadline:
                    break
            elif deadline is not None and time.monotonic() >= deadline:
                break

        # Even the first poll may describe a replacement turn. Never use
        # the session's most recent reply as a receipt for this request.
        if msg_id and last_item is not None:
            meta, _, receipt = self._request_snapshot(sid, msg_id, my_scope)
            if receipt is not None:
                return receipt, ack
            if last_item["status"] not in ("running", "waiting_for_approval", "waiting_for_input"):
                raise ProtocolError(f"Request {msg_id!r} has no receipt on the active branch.")
        else:
            meta = self.connection.read(sid, limit=0)
        if last_item is None:
            return {
                "session_id": sid,
                "project_id": meta.get("project_id"),
                "status": "running",
                "seq": cursor,
                "effective_pins": meta.get("effective_pins"),
                "reply": None,
                "pending_ask": meta.get("pending_ask"),
                "git_state": meta.get("git_state"),
                "usage": meta.get("usage"),
                "events": accumulated_events,
            }, ack

        git_state = last_item.get("git_state")
        if git_state is None and last_item.get("git_state_error") is None:
            git_state = meta.get("git_state")
        return {
            "session_id": sid,
            "project_id": meta.get("project_id"),
            "status": last_item["status"],
            "seq": last_item["seq"],
            "effective_pins": meta.get("effective_pins"),
            "reply": None if msg_id else last_item.get("reply"),
            "pending_ask": last_item.get("pending_ask"),
            "git_state": git_state,
            "usage": (
                last_item.get("usage")
                if last_item.get("usage") is not None
                else meta.get("usage")
            ),
            "events": accumulated_events,
        }, ack

    def wait(
        self,
        sessions,
        *,
        wait_for="turn_settled",
        timeout_seconds=DEFAULT_WAIT_TIMEOUT_SECONDS,
        keeps_server_up=True,
        allow_missing=False,
    ):
        """Wait for one or more sessions under one absolute deadline (including
        server startup), reconnecting automatically across server restarts."""
        normalized = _normalize_wait_sessions(sessions)
        if timeout_seconds is None:
            total_timeout = DEFAULT_WAIT_TIMEOUT_SECONDS
        else:
            total_timeout = check_duration(timeout_seconds, allow_zero=True)
        deadline = time.monotonic() + total_timeout
        backoff = RECONNECT_INITIAL_SLEEP_SECONDS
        validated = bool(allow_missing)
        disconnect_exc = None

        # Include initial server startup inside the caller's single deadline.
        ready_fn = getattr(self.connection, "ready", None)
        if callable(ready_fn):
            try:
                ready_fn()
            except NotRunning:
                if time.monotonic() >= deadline:
                    raise

        if total_timeout > 0.0 and deadline - time.monotonic() <= 0.0:
            return {"timed_out": True, "ready": []}

        while True:
            remaining = deadline - time.monotonic()
            if total_timeout > 0.0 and remaining <= 0.0:
                if disconnect_exc is not None:
                    raise disconnect_exc
                return {"timed_out": True, "ready": []}
            wire_timeout = min(max(0.0, remaining), MAX_WIRE_WAIT_SECONDS)
            try:
                reply = self.connection.wait_sessions(
                    normalized,
                    wait_for=wait_for,
                    timeout_seconds=wire_timeout,
                    keeps_server_up=keeps_server_up,
                    allow_missing=validated,
                    retry_on_not_running=False,
                )
                validated = True
                if reply["timed_out"] and time.monotonic() < deadline and wire_timeout < remaining:
                    continue
                return {
                    "timed_out": bool(reply["timed_out"]),
                    "ready": reply["ready"],
                }
            except WaitDisconnected as exc:
                # Server explicitly validated and parked this wait before sending bye.
                validated = True
                disconnect_exc = exc
            except NotRunning as exc:
                # Never set validated=True on a raw pre-validation socket disconnect
                # or ServerAsleep so a never-existing session still fails closed on retry.
                disconnect_exc = exc

            is_cancelled = getattr(self.connection, "is_cancelled", None)
            if callable(is_cancelled) and is_cancelled():
                raise NotRunning("request cancelled")
            if deadline - time.monotonic() <= 0.0:
                raise disconnect_exc
            self.connection.checked = False
            if self.connection.ensure is not None:
                try:
                    self.connection.ensure()
                    self.connection.checked = True
                except NotRunning:
                    pass
            if callable(is_cancelled) and is_cancelled():
                raise NotRunning("request cancelled")
            if deadline - time.monotonic() <= 0.0:
                raise disconnect_exc
            # Always apply bounded backoff on repeated disconnects so a
            # restarting server never triggers a tight spin loop.
            sleep_for = min(backoff, max(0.0, deadline - time.monotonic()))
            if sleep_for > 0:
                cancel_ev = getattr(self.connection, "_cancel_event", None)
                if cancel_ev is not None:
                    if cancel_ev.wait(sleep_for):
                        raise NotRunning("request cancelled")
                else:
                    time.sleep(sleep_for)
            backoff = min(RECONNECT_MAX_SLEEP_SECONDS, backoff * 1.5)
            if deadline - time.monotonic() <= 0.0:
                raise disconnect_exc

    def edit(
        self,
        session_id,
        action,
        *,
        model=OMITTED,
        effort=OMITTED,
        mode=OMITTED,
        network=OMITTED,
        subagents=OMITTED,
        subagent_model=OMITTED,
        subagent_effort=OMITTED,
        ask_policy=OMITTED,
        budget_weighted_tokens=OMITTED,
        timeout_seconds=OMITTED,
        skills=OMITTED,
        writable_paths=OMITTED,
        workspace=OMITTED,
        keep_branch=OMITTED,
        force=OMITTED,
        expected_seq=None,
        request_id=None,
    ):
        """Stop, retune (`update`), or clean up a session's managed worktree."""
        update_pairs = (
            ("model", model),
            ("effort", effort),
            ("mode", mode),
            ("network", network),
            ("subagents", subagents),
            ("subagent_model", subagent_model),
            ("subagent_effort", subagent_effort),
            ("ask_policy", ask_policy),
            ("budget_weighted_tokens", budget_weighted_tokens),
            ("timeout_seconds", timeout_seconds),
            ("skills", skills),
            ("writable_paths", writable_paths),
            ("workspace", workspace),
        )
        cleanup_pairs = (
            ("keep_branch", keep_branch),
            ("force", force),
        )
        supplied_update = [name for name, value in update_pairs if value is not OMITTED]
        supplied_cleanup = [name for name, value in cleanup_pairs if value is not OMITTED]
        if action == "stop":
            disallowed = [*supplied_update, *supplied_cleanup]
            if disallowed:
                raise ValueError(
                    f"edit(action='stop') does not accept {', '.join(disallowed)}."
                )
            return self.connection.stop(
                session_id,
                expected_seq=expected_seq,
                request_id=request_id,
            )
        if action == "update":
            if supplied_cleanup:
                raise ValueError(
                    f"edit(action='update') does not accept {', '.join(supplied_cleanup)}."
                )
            if not supplied_update:
                raise ValueError(
                    "edit(action='update') requires at least one setting to update."
                )
            non_nullable_update = (
                ("model", model),
                ("mode", mode),
                ("network", network),
                ("subagents", subagents),
                ("ask_policy", ask_policy),
                ("skills", skills),
                ("workspace", workspace),
            )
            for name, value in non_nullable_update:
                if value is None:
                    raise ValueError(
                        f"{name} cannot be null on edit(action='update')."
                    )
            return self.connection.set(
                session_id,
                mode=None if mode is OMITTED else mode,
                network=None if network is OMITTED else network,
                model=None if model is OMITTED else model,
                workspace=None if workspace is OMITTED else str(workspace),
                effort=effort,
                ask_policy=ask_policy,
                skills=skills,
                writable_paths=writable_paths,
                budget_weighted_tokens=budget_weighted_tokens,
                timeout_seconds=timeout_seconds,
                subagents=subagents,
                subagent_model=subagent_model,
                subagent_effort=subagent_effort,
                expected_seq=expected_seq,
                request_id=request_id,
            )
        if action == "cleanup_worktree":
            if supplied_update:
                raise ValueError(
                    "edit(action='cleanup_worktree') does not accept "
                    f"{', '.join(supplied_update)}."
                )
            return self.connection.cleanup_worktree(
                session_id,
                keep_branch=None if keep_branch is OMITTED else keep_branch,
                force=False if force is OMITTED or force is None else bool(force),
                expected_seq=expected_seq,
                request_id=request_id,
            )
        raise ValueError(
            f"unknown control_session action {action!r}; "
            "expected 'stop', 'update', or 'cleanup_worktree'"
        )

    def read(
        self,
        session_id=None,
        *,
        after_seq=None,
        limit=100,
        project_id=None,
        state=None,
        archived=False,
        workspace=None,
    ):
        """Read one session's detail and events, or list filtered sessions."""
        validated_limit = _validate_read_limit(limit)
        if session_id is None:
            rows = self.connection.sessions(
                archived=archived,
                workspace=str(workspace) if workspace is not None else None,
                project_id=project_id,
                state=state,
                limit=validated_limit,
            )
            return {"sessions": rows}

        reply = self.connection.read(
            session_id,
            after=0 if after_seq is None else after_seq,
            limit=validated_limit,
        )
        records = reply.get("records") or []
        latest_seq = reply.get("tail_seq")
        if latest_seq is None:
            latest_seq = records[-1]["seq"] if records else 0
        return {
            "session_id": session_id,
            "project_id": reply.get("project_id"),
            "status": reply.get("status", "idle"),
            "seq": latest_seq,
            "effective_pins": reply.get("effective_pins"),
            "runs_with": reply.get("runs_with"),
            "reply": reply.get("reply"),
            "pending_ask": reply.get("pending_ask"),
            "git_state": reply.get("git_state"),
            "worktree": reply.get("worktree"),
            "workscheme": reply.get("workscheme"),
            "usage": reply.get("usage"),
            "context": reply.get("context"),
            "earlier_count": reply.get("earlier_count", 0),
            "events": records,
        }

    def projects(self, action, *, root=None, project_id=None, name=None):
        """List, add, remove, or rename registered Z.E.R.O. Projects."""
        if action == "list":
            return {"projects": self.connection.projects()}
        if action == "add":
            if not root:
                raise ValueError("projects(action='add') requires root.")
            return {"project": self.connection.add_project(root, name=name)}
        if action == "remove":
            if not project_id:
                raise ValueError("projects(action='remove') requires project_id.")
            return self.connection.remove_project(project_id)
        if action == "rename":
            if not project_id or not name:
                raise ValueError(
                    "projects(action='rename') requires project_id and name."
                )
            return {"project": self.connection.rename_project(project_id, name)}
        raise ValueError(
            f"unknown manage_projects action {action!r}; "
            "expected 'list', 'add', 'remove', or 'rename'"
        )
