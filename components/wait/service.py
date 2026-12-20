"""Durable event subscriptions. Only an arrival or a deadline needs a worker."""

from functools import partial
import json
import threading
import time
import traceback

from core import attribution, entries, timeline, tools
from server import agent_scope, observations
from server.runtime import Message
from server.services import Principal, Refused, Service
from components.wait.tool import came_text, held_text


class Waits(Service):
    name = "wait"
    private_ask_kinds = {"observation": "A suspended tool resumes on its event."}

    def __init__(self):
        self.condition = threading.Condition()
        self.pending = {}
        self.retry_at = {}
        self.changed = set()
        self.worker = None
        self.closed = False
        self.listener = None

    def session_built(self, sid, session):
        session.tool_context["session_wait"] = partial(self.watch, sid)

    def watch(self, sid, until, agent_ids, wait_seconds, board_id, since_seq, mentions):
        try:
            targets = agent_scope.ids(agent_ids, "agent_ids")
            if sid in targets:
                raise Refused("An agent can observe its own inbox by omitting agent_ids.")
            try:
                agent_scope.require(self.runtime.store, agent_scope.agent(sid), targets)
            except Refused as exc:
                return tools.Result(
                    f"{exc} Omit agent_ids to wait for inbox replies. "
                    "For shared posts, use wait(board_id=..., since_seq=...) without agent_ids.",
                    failed=True,
                )
            start = time.time()
            watch = {
                "targets": targets, "until": until, "board_id": board_id, "since_seq": since_seq,
                "mentions": mentions, "deadline": start + observations.duration(wait_seconds),
                "started_at": start,
                "cursors": observations.cursors(observations.snapshot(self.runtime, targets)),
            }
            return self.result(sid, watch) or tools.Observation(watch)
        except Refused as exc:
            return tools.Result(str(exc), failed=True)

    def result(self, sid, watch, *, claims=None):
        store = self.runtime.store
        now = time.time()
        held = held_text(now - watch["started_at"])
        if job_id := watch.get("job_id"):
            result = self.runtime.services["jobs"].wait_result(
                sid, job_id, elapsed=now >= watch["deadline"], claims=claims,
            )
            if result is not None:
                return result
        steers = store.steers(sid, 0)
        if watch.get("targets") and watch["until"] in ("all_settled", "quiet"):
            # Keep the receipts queued for the resumed turn. Messages and asks still interrupt.
            steers = [s for s in steers if s.get("completed_session") not in watch["targets"]]
        if steers:
            return f"Held {held}: {came_text(steers)} came, read at the next step."
        if watch.get("job_id"):
            return None
        if board_id := watch["board_id"]:
            boards = self.runtime.services["boards"]
            page = store.read(lambda db: boards.read(
                db, agent_scope.agent(sid), board_id, since_seq=watch["since_seq"],
                mentions=watch["mentions"],
            ))
            if page["posts"]:
                return json.dumps(page, ensure_ascii=False)
        if targets := watch["targets"]:
            current = observations.snapshot(self.runtime, targets)
            ready = observations.ready(current, watch["until"], watch["cursors"])
            progress = watch["until"] == "any_event"
            # A board can open between returning a receipt and registering the wait.
            if progress and not board_id and watch["since_seq"]:
                ready |= current[targets[0]].seq > watch["since_seq"]
            if ready or (progress and now >= watch["deadline"]):
                return json.dumps({
                    "until": watch["until"], "timed_out": not ready, "agents": {
                        target: {
                            **self.runtime.services["agents"].snapshot(agent_scope.agent(sid), target),
                            "queued": current[target].queued,
                        } for target in targets
                    },
                })
        if now >= watch["deadline"]:
            return f"Held {held}: nothing came."
        return None

    def before_dispatch(self):
        self.listener = self.runtime.watcher_hub.add_wait_listener(self.notify)
        for row in self.runtime.store.open_asks():
            if row["kind"] != "observation":
                continue
            sid = row["session"]
            if sid in self.runtime.blocked:
                continue
            record = timeline.parked_ask(self.runtime.read_branch(sid))
            if record and record.entry.id == row["id"]:
                self.observing(sid, record)

    def observing(self, sid, record):
        watch = entries.thaw(record.entry.get("notes")["observation"])
        with self.condition:
            self.retry_at.pop(sid, None)
            self.pending[sid] = (record.entry.id, watch)
            self.changed.add(sid)
            self._schedule()

    def _schedule(self):
        if not self.closed and self.worker is None:
            self.worker = threading.Thread(target=self.run, name="event-waits", daemon=True)
            self.worker.start()

    @staticmethod
    def affected(watch, changed):
        # A commissioner can observe a board without joining its membership.
        return watch.get("board_id") in changed or not changed.isdisjoint(watch.get("targets", ()))

    def notify(self, changed=()):
        # The writer only signals. Every read and admission runs off the writer thread.
        with self.condition:
            if not self.pending or self.closed:
                return
            changed = frozenset(changed)
            if changed and self.pending.keys().isdisjoint(changed) and all(
                not self.affected(watch, changed) for _, watch in self.pending.values()
            ):
                return
            self.changed.update(changed)
            self._schedule()

    def busy_with(self):
        with self.condition:
            return {"observing": sorted(self.pending)}

    def has_held_turns(self):
        with self.condition:
            return bool(self.pending)

    def shutdown(self):
        if self.listener is not None:
            self.runtime.watcher_hub.remove_wait_listener(self.listener)
        with self.condition:
            self.closed = True
            self.runtime.store.wake_at(None)
            worker = self.worker
        if worker is not None:
            worker.join(timeout=5)

    def run(self):
        while True:
            with self.condition:
                now = time.time()
                selected = [
                    (sid, item) for sid, item in self.pending.items()
                    if sid in self.changed or self.affected(item[1], self.changed)
                    or self.retry_at.get(sid, item[1]["deadline"]) <= now
                ]
                self.changed.clear()
                if self.closed or not selected:
                    if not self.closed:
                        deadlines = (
                            self.retry_at.get(sid, watch["deadline"])
                            for sid, (_, watch) in self.pending.items()
                        )
                        self.runtime.store.wake_at(min(deadlines, default=None), self.notify)
                    self.worker = None
                    self.condition.notify_all()
                    return
            for sid, item in selected:
                try:
                    done = self.resume(sid, *item)
                except Exception:
                    # A transient read or commit failure must not strand the
                    # turn. Retrying uses the same durable reply id.
                    traceback.print_exc()
                    done = None
                with self.condition:
                    if self.pending.get(sid) is not item:
                        continue
                    if done is None:
                        self.retry_at[sid] = time.time() + 1
                    else:
                        self.retry_at.pop(sid, None)
                    if not done:
                        continue
                    del self.pending[sid]
                with self.runtime.activity:
                    self.runtime.activity.notify_all()

    def resume(self, sid, key, watch):
        if not self.runtime.accepting:
            return True
        ask = self.runtime.store.open_ask(sid)
        if not ask or ask["id"] != key:
            return True
        claims = []
        try:
            result = self.result(sid, watch, claims=claims)
        except Refused as exc:
            result = str(exc)
        if result is None:
            return False
        try:
            self.runtime.admit(
                Message(f"resume:{key}", result, sid, source="server", reply_to=key),
                extra={"reply_kind": "observation"}, claims=claims,
                principal=Principal(actor=attribution.actor_from_source("server")),
            )
        except Refused as error:
            # A refused continuation is a turn outcome, not log damage. If
            # the parking runner is still leaving, its release signals us again.
            if self.runtime.accepting and not self.runtime.admission.end_parked_turn(
                sid, f"Could not resume wait: {error}", refused_observation=key,
            ):
                current = self.runtime.store.open_ask(sid)
                if current and current["id"] == key:
                    return None
        return True

    def reply(self, sid, ask, payload, *, model, registration_id=None):
        if ask.entry.get("kind") == "observation":
            return None, None
