"""Each message that changes something runs once by its id (design rule 6:
safe to send twice).

The sender picks the id, new for each message, and sends the same id again
when it doesn't know whether the first got through (a dropped connection, a
server that stopped as it answered). The id is claimed in the database
before the message runs (the message_replies table), and its reply kept
there once it has; the same id again gets that reply, marked `replayed`, and
runs nothing (Stripe's idempotency keys, kept as Hermes keeps its runs).
The same id with another request is refused; a copy that comes while the
first runs waits for its reply; an id whose run a stop cut off before its
reply was kept is answered so, since whether it ran is unknown: so a
message runs at most once. Replies are kept a day (KEEP_SECONDS), far past
any retry.

The inbox's own messages (session/send, session/continue, session/stop) keep
their id in their inbox row instead, which commits with the change itself
(server/runtime.py).
"""

import hashlib
import json
import threading
import time

from core import attribution

# How long an id's reply is kept, and how often the old ones are swept
KEEP_SECONDS = 24 * 3600
SWEEP_EVERY_SECONDS = 3600
# How long a copy waits for the first's reply: the longest a message runs
# (a model server's connect test, a model's features measured)
WAIT_SECONDS = 600
# What a request's hash leaves out: how it was sent, not what it asks
NOT_HASHED = ("id", "protocol", "token")

OTHER_REQUEST = ("message id {id!r} was used for another request; a new "
                 "message takes a new id")
CUT_OFF = ("message id {id!r} was cut off by the server's stop before its "
           "reply, so whether it ran is unknown: look before sending it "
           "again with a new id")
STILL_RUNNING = ("message id {id!r} is still running after {seconds} s; "
                 "send it again later for its reply")


DIGEST_VERSION = "v3:"


def caller_scope(principal=None):
    """Canonical idempotency namespace key: '' for human user, '{kind}:{id}' for other callers."""
    if principal is None:
        return ""
    actor = getattr(principal, "actor", None)
    if actor is None or attribution.is_user_actor(actor):
        return ""
    return f"{actor.kind}:{actor.id}"


def scoped_id(msg_id, principal=None):
    """Injective storage/in-flight key scoping `msg_id` to its caller namespace."""
    scope = caller_scope(principal)
    if not scope:
        return msg_id
    return f"p:{len(scope)}:{scope}:{msg_id}"


def request_hash(request, *, principal=None):
    """What a request asks, as a versioned digest scoped to its principal."""
    asked = {k: v for k, v in request.items() if k not in NOT_HASHED}
    target = {"principal": principal.owner_key if principal else None, "request": asked}
    text = json.dumps(target, sort_keys=True, ensure_ascii=False, default=str)
    return f"{DIGEST_VERSION}{hashlib.sha256(text.encode()).hexdigest()[:32]}"


class _InFlight:
    __slots__ = ("digest", "done", "aborted_reply")

    def __init__(self, digest):
        self.digest = digest
        self.done = threading.Event()
        self.aborted_reply = None


class MessageReplies:
    def __init__(self, store, wait_seconds=WAIT_SECONDS):
        self.store = store
        self.wait_seconds = wait_seconds
        # The ids running now, each with what its copies wait on
        self.running = {}
        self.lock = threading.Lock()
        self.swept_at = 0.0

    def start(self):
        """At the server's start: what a stop cut off is said so, and the
        old replies swept."""
        self.store.cut_off_replies()
        self.sweep()

    def sweep(self, now=None):
        now = time.time() if now is None else now
        self.swept_at = now
        self.store.forget_replies(now - KEEP_SECONDS)

    def _reply_for(self, owner_key, msg_id):
        found = self.store.message_reply(msg_id, owner_key=owner_key)
        if found is None and owner_key:
            # An opaque receipt cannot establish ownership. It blocks
            # another execution but can never authorize a replay.
            bare = self.store.message_reply(msg_id, owner_key="")
            if bare and not bare["request_hash"].startswith(DIGEST_VERSION):
                return bare
        return found

    def run(self, name, request, answer, *, principal=None,
            precheck=None, defer_claim=False, atomic_commit=False):
        """`answer(request)`'s reply, run once for `(principal, id)`; the
        first reply again for an id already run by the same caller."""
        msg_id = request["id"]
        owner_key = caller_scope(principal)
        key = (owner_key, msg_id)
        full_request = {**request, "message": name}
        digest = request_hash(full_request, principal=principal)
        with self.lock:
            waiting = self.running.get(key)
            if waiting is None:
                mine = _InFlight(digest)
                self.running[key] = mine
        if waiting is not None:
            if not waiting.done.wait(self.wait_seconds):
                return error(STILL_RUNNING.format(id=msg_id,
                                                  seconds=self.wait_seconds))
            if waiting.aborted_reply is not None:
                if waiting.digest != digest:
                    return error(OTHER_REQUEST.format(id=msg_id))
                return dict(waiting.aborted_reply)
            return self.replay(msg_id, self._reply_for(owner_key, msg_id), digest)
        try:
            found = self._reply_for(owner_key, msg_id)
            if found is not None:
                return self.replay(msg_id, found, digest)
            if self.store.inbox_row(msg_id, owner_key=owner_key) is not None:
                conflict = error(OTHER_REQUEST.format(id=msg_id))
                mine.aborted_reply = conflict
                return conflict
            if precheck is not None:
                short_circuit = precheck(request)
                if short_circuit is not None:
                    mine.aborted_reply = short_circuit
                    return short_circuit
            if time.time() - self.swept_at > SWEEP_EVERY_SECONDS:
                self.sweep()
            if defer_claim:
                claimed = False
                committed_in_tx = False

                def claim():
                    nonlocal claimed
                    if not claimed:
                        self.store.claim_reply(msg_id, name, digest, owner_key=owner_key)
                        claimed = True

                def commit_reply_deferred(db, tx_reply):
                    nonlocal claimed, committed_in_tx
                    self.store.keep_reply_in_tx(
                        db,
                        msg_id,
                        json.dumps(tx_reply, ensure_ascii=False),
                        owner_key=owner_key,
                        message=name,
                        request_hash=digest,
                    )
                    claimed = True
                    committed_in_tx = True

                try:
                    if atomic_commit:
                        reply = answer(request, claim, commit_reply_deferred)
                    else:
                        reply = answer(request, claim)
                except ValueError:
                    if committed_in_tx:
                        raise
                    conflict = error(OTHER_REQUEST.format(id=msg_id))
                    mine.aborted_reply = conflict
                    return conflict
                if isinstance(reply, dict) and reply.get("status") == "seq_advanced":
                    if claimed and not committed_in_tx:
                        self.store.delete_reply(msg_id, owner_key=owner_key)
                    mine.aborted_reply = reply
                    return reply
                if not claimed:
                    try:
                        claim()
                    except ValueError:
                        conflict = error(OTHER_REQUEST.format(id=msg_id))
                        mine.aborted_reply = conflict
                        return conflict
                if not committed_in_tx:
                    encoded = json.dumps(reply, ensure_ascii=False)
                    if owner_key:
                        self.store.keep_reply(msg_id, encoded, owner_key=owner_key)
                    else:
                        self.store.keep_reply(msg_id, encoded)
                return reply
            try:
                self.store.claim_reply(msg_id, name, digest, owner_key=owner_key)
            except ValueError:
                conflict = error(OTHER_REQUEST.format(id=msg_id))
                mine.aborted_reply = conflict
                return conflict
            if atomic_commit:
                committed_in_tx = False

                def commit_reply(db, tx_reply):
                    nonlocal committed_in_tx
                    self.store.keep_reply_in_tx(
                        db,
                        msg_id,
                        json.dumps(tx_reply, ensure_ascii=False),
                        owner_key=owner_key,
                        message=name,
                        request_hash=digest,
                    )
                    committed_in_tx = True

                reply = answer(request, commit_reply)
                if isinstance(reply, dict) and reply.get("status") == "seq_advanced":
                    if not committed_in_tx:
                        self.store.delete_reply(msg_id, owner_key=owner_key)
                    mine.aborted_reply = reply
                    return reply
                if committed_in_tx and isinstance(reply, dict) and reply.get("ok") is False:
                    # Never overwrite an already-committed transactional success receipt.
                    return reply
                encoded = json.dumps(reply, ensure_ascii=False)
                # Refresh the cached reply with final post-commit fields (e.g. summary_revision);
                # if a crash occurs before this write, commit_reply already persisted state='done'.
                if owner_key:
                    self.store.keep_reply(msg_id, encoded, owner_key=owner_key)
                else:
                    self.store.keep_reply(msg_id, encoded)
                return reply
            reply = answer(request)
            if isinstance(reply, dict) and reply.get("status") == "seq_advanced":
                self.store.delete_reply(msg_id, owner_key=owner_key)
                mine.aborted_reply = reply
                return reply
            encoded = json.dumps(reply, ensure_ascii=False)
            if owner_key:
                self.store.keep_reply(msg_id, encoded, owner_key=owner_key)
            else:
                self.store.keep_reply(msg_id, encoded)
            return reply
        finally:
            with self.lock:
                self.running.pop(key, None)
            mine.done.set()

    @staticmethod
    def replay(msg_id, found, digest):
        if found is None:
            return error(CUT_OFF.format(id=msg_id))
        if found["request_hash"] != digest:
            return error(OTHER_REQUEST.format(id=msg_id))
        if found["state"] != "done":
            return error(CUT_OFF.format(id=msg_id))
        return {**json.loads(found["reply"]), "replayed": True}


def error(text):
    return {"ok": False, "error": text}
