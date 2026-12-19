"""Wait predicates shared by clients, parked turns and workschemes."""

from dataclasses import dataclass
import math

from server.services import Refused


UNTIL = ("any_settled", "all_settled", "quiet", "any_event", "message")


def duration(value):
    if type(value) not in (int, float) or not 0 <= value <= 3600 or not math.isfinite(value):
        raise Refused("wait_seconds must be a number between 0 and 3600.")
    return float(value)


@dataclass(frozen=True, slots=True)
class Observation:
    state: str
    ask: bool
    queued: bool
    answering: bool
    released: bool
    seq: int
    arrival: int
    revision: int

    @property
    def settled(self):
        if not self.released:
            return False
        if self.ask:
            return not self.answering
        return self.state not in ("running", "waiting") and not self.queued

    @property
    def quiet(self):
        return self.released and self.state == "idle" and not self.ask and not self.queued

    def cursor(self):
        return [self.seq, self.arrival, self.revision]


def released(state, *, turn=None):
    """A committed end can precede release of the runner and its checkout.

    A later queued turn may already own the runner. The earlier caller
    can then take its own reply without waiting for the later one.
    """
    if state is None:
        return True
    if turn is not None and (running := state.running) is not None and running[1]["id"] != turn:
        return True
    return state.runner is None and not state.leaving


def snapshot(runtime, targets):
    """All rows, inboxes and open asks at one commit boundary."""
    if not targets:
        return {}
    placeholders = ",".join("?" for _ in targets)
    sql = f"""
        SELECT s.id, s.state, s.log_seq, s.summary_revision,
               EXISTS (SELECT 1 FROM asks WHERE session=s.id AND status='open'
                       AND kind != 'observation') AS ask,
               EXISTS (SELECT 1 FROM inbox WHERE session=s.id AND status='queued') AS queued,
               EXISTS (SELECT 1 FROM inbox WHERE session=s.id AND status='queued'
                       AND json_extract(payload,'$.reply_to') IS NOT NULL) AS answering,
               COALESCE((SELECT max(arrival) FROM inbox WHERE session=s.id),0) AS arrival
        FROM sessions s WHERE s.id IN ({placeholders})
    """
    rows = runtime.store.query(sql, *targets)
    if len(rows) != len(set(targets)):
        raise Refused("A watched agent no longer exists.")
    result = {}
    for row in rows:
        state = runtime.states.get(row["id"])
        # Appends between SQLite checkpoints matter for any_event only.
        seq = max(row["log_seq"], (state.last_record_seq if state else 0) or 0)
        result[row["id"]] = Observation(
            row["state"], bool(row["ask"]), bool(row["queued"]), bool(row["answering"]),
            released(state), seq, row["arrival"], row["summary_revision"],
        )
    return result


def ready(current, until, cursors):
    if until == "quiet":
        return all(item.quiet for item in current.values())
    if until == "any_settled":
        return any(item.settled for item in current.values())
    if until == "all_settled":
        return all(item.settled for item in current.values())
    if until == "any_event":
        return any(item.cursor() != cursors[sid] for sid, item in current.items())
    if until == "message":
        return any(item.arrival > cursors[sid][1] for sid, item in current.items())
    raise Refused(f"until must be one of {', '.join(UNTIL)}.")


def cursors(current):
    return {sid: item.cursor() for sid, item in current.items()}
