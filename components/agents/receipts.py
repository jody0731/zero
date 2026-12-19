"""One receipt for each observer. Transcript pages progress toward the present."""

from core import attribution, entries, replay
from server import observations, replies
from server.services import Refused


def page_size(request, default):
    limit = request.get("limit", default)
    if type(limit) is not int or not 1 <= limit <= 500:
        raise Refused("limit must be an integer between 1 and 500.")
    return limit


def state_of(status, ask):
    if ask:
        return "waiting_for_user" if ask.get("requires_user") else "waiting_for_answer"
    return "idle" if status == "answered" else status


def human_messages(store, sid, scope, records, seq):
    """Advance only after a receipt has been built. Concurrent readers divide delivery."""
    if not scope or not seq:
        return []

    def advance(db):
        row = db.execute(
            "SELECT seq FROM agent_cursors WHERE agent_id=? AND observer=?", (sid, scope),
        ).fetchone()
        seen = row[0] if row else 0
        if seq > seen:
            db.execute(
                "INSERT INTO agent_cursors VALUES (?,?,?) "
                "ON CONFLICT(agent_id,observer) DO UPDATE SET seq=excluded.seq",
                (sid, scope, seq),
            )
        return seen

    after = max(store.write(advance), attribution.copied_through(records[0]))
    return [
        {"seq": record.seq, "message": attribution.delivered_text(record.entry)}
        for record in records if record.seq > after
        and (attribution.is_turn_input(record.entry) or entries.has(record.entry, "answer"))
        and attribution.is_user_actor(attribution.actor_of(record.entry))
    ]


def page(runtime, sid, records, since, limit):
    if type(since) is not int or since < 0:
        raise Refused("since_seq must be a nonnegative integer.")
    visible = [record for record in replay.transcript(records) if record.seq > since
               and not entries.has(record.entry, "private_continuation")]
    events = []
    for record, origin in runtime.record_sessions(sid, visible):
        if (event := replies.record(record, session=origin)) is not None:
            if len(events) == limit:
                return {"events": events, "has_more": True}
            events.append(event)
    return {"events": events, "has_more": False}


def receipt(runtime, sid, scope=None, *, since_seq=0, limit=None, turn=None, advance_cursor=True):
    snapshot, row, records, end = runtime.session_snapshot(sid, turn=turn)
    if turn is not None and (snapshot["status"] == "running" or not observations.released(
        runtime.states.get(sid), turn=turn,
    )):
        return None
    pins = runtime._effective_pins_from_row(sid, row)
    ask = snapshot["pending_ask"]
    status = state_of(snapshot["status"], ask)
    reply = snapshot["reply"] or {}
    settled = end is not None and status in ("idle", "failed", "stopped")
    if settled and entries.has(end.entry, "run_end"):
        value = entries.thaw(end.entry.get("result"))
        reply = {"answer": value if isinstance(value, str) else None, "data": value}
    # The durable run has a session id for observation, but only its workers use models.
    is_run = len(records) > 1 and entries.has(records[1].entry, "run_start")
    result = {
        "agent_id": sid,
        "kind": "python_run" if is_run else "agent",
        "state": status,
        "reply": {"answer": reply.get("answer"), "data": reply.get("data")},
        "ask": ask,
        "workspace": row["workspace"],
        "worktree": pins.get("worktree"),
        "settings": {key: pins.get(key) for key in (
            "mode", "network", "model", "effort", "subagents", "budget_weighted_tokens",
        )},
        "seq": snapshot["tail_seq"],
        "usage": snapshot["usage"],
    }
    result["settings"]["turn_timeout_seconds"] = pins.get("timeout_seconds")
    if is_run:
        result["settings"].update(model=None, effort=None)
        if scope is not None:
            result["boards"] = runtime.services["boards"].run_boards(scope, sid)
    if settled:
        for key in ("git_state", "git_state_error", "error"):
            if (value := end.entry.get(key)) is not None:
                result[key] = entries.thaw(value)
        if status == "failed" and "error" not in result:
            result["error"] = end.entry.get("detail") or end.entry.get("outcome")
    if limit:
        result.update(page(runtime, sid, records, since_seq, limit))
    result["from_user"] = human_messages(
        runtime.store, sid, scope, records, result["seq"],
    ) if advance_cursor else []
    return result
