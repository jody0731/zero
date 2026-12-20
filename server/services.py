"""What a component adds to the server: its service (jobs/service.py,
permissions/service.py).

The assembly makes the services and server/main.py hands them to the runtime, which
attaches each one, so the kernel names no component. A service may bring a table
in the one database, messages (described in protocol/messages.py; those
that only look named in `looking`), something to start and stop with the
server, what keeps the server up, a session's share of it, and the reply
step. Every hook does nothing until a service says otherwise, as core's
hooks do. Refused is the server's no, from the kernel or a service.
"""


from contextlib import nullcontext
from dataclasses import dataclass, field

from core import attribution


class Refused(Exception):
    """A request the server won't take; the reason goes back to its sender."""

    def __init__(self, message, *, code=None):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class Principal:
    """Server-derived identity for one authenticated request."""

    relayed: bool = False
    actor: attribution.Actor = attribution.UNKNOWN_CALLER_ACTOR
    max_mode: str | None = None
    max_network: str | None = None

    @property
    def owner_key(self):
        """Stable owner bucket for staged attachments and idempotency."""
        transport = "relayed" if self.relayed else "local"
        return f"{transport}:{self.actor.kind}:{self.actor.id}"

    @property
    def can_add_host_path(self):
        """Host-path attachment/add is available to direct client connections."""
        return not self.relayed


@dataclass(slots=True)
class PreparedMessage:
    """Service-prepared additions to an admitted user message."""

    payload: dict = field(default_factory=dict)
    fallback_title: str | None = None
    has_content: bool = False
    claim: object = None
    after_commit: object = None


@dataclass(slots=True)
class PreparedWorkspace:
    """Service-prepared workspace, pins, DB writer, post-commit hook, and rollback."""

    workspace: str | None = None
    pins_patch: dict = field(default_factory=dict)
    row_writer: object = None
    after_commit: object = None
    rollback: object = None
    reuse_session: str | None = None


class Service:
    # The service's name: the runtime's `services` key
    name = ""
    # SQL creating its tables, run when the store opens
    schema = ""
    # Its tables with a `session` column: a deleted session's rows go too
    tables = ()
    # Optional capability flags advertised in `server/hello`'s `features`
    features = ()
    # Messages whose id and reply are held only by their in-memory service.
    volatile_replies = ()
    # Its messages whose handler receives `(request, principal)`
    principal_messages = ()
    # Its messages that may detach onto the server's 0-thread WaitRegistry selector
    deferred_wait_messages = ()
    # Its messages that accept a deferred `claim` callback for optimistic seq checks
    deferred_claim_messages = ()
    # Fields of session/send it reads (the protocol declares them), handed on
    # to the user record of the turn the message opens
    message_fields = ()
    # Notice sources whose inbox messages always open their own turn.
    turn_only_sources = ()
    # Ask kinds that only accept replies through a component's private message:
    # kind → refusal text shown when a generic reply attempts to answer it
    private_ask_kinds = {}

    def attach(self, runtime):
        """The runtime it is service of, once its store is open."""
        self.runtime = runtime

    def messages(self):
        """Its messages: name → handler(request), which returns the reply or
        raises the runtime's Refused."""
        return {}

    def streaming_messages(self):
        """Its streaming watch messages: name → handler(conn, request, protocol,
        principal, send_event)."""
        return {}

    def prepare_deferred_wait(self, name, request, principal):
        """Optionally execute `name` and either return `('reply', dict)` or
        `('park', watch_sids, timeout_seconds, evaluate_fn, timeout_reply_fn)`."""
        return None

    def membership_lock(self):
        """Optional lock serializing session creation and workspace moves with service membership."""
        return None

    def status_rows(self, view):
        """Contribute local capability facts. Handshakes require an explicit Verify."""

    def begin(self):
        """At boot, before the repair of what a crash or a stop left."""

    def before_dispatch(self):
        """At boot, after repair completes and before the runtime dispatches queued turns."""

    def after_start(self):
        """At boot, after repair completes and the runtime starts dispatching."""

    def shutdown(self):
        """A clean stop, once running turns had their time."""

    def check_update(self, database, records):
        """Validate any work this service must resume after an offline home update."""

    def busy_with(self):
        """What of it keeps the server up: {reason: [ids]}, empty for nothing."""
        return {}

    def has_held_turns(self):
        """Whether a suspended turn will continue without a person's answer."""
        return False

    def observing(self, sid, record):
        """A tool suspended its turn until a committed event or deadline."""

    def session_busy(self, sid):
        """Whether this service has active non-turn work running for `sid`."""
        return False

    def session_built(self, sid, session):
        """A harness the server built for this session."""

    def tracked_receipt_sessions(self):
        """Sessions whose ordinary turn ends can emit durable receipt writes."""
        return ()

    def tracks_receipts(self, sid):
        """Whether `sid`'s ordinary turn ends can emit durable receipt writes."""
        return False

    def needs_turn_end_fields(self, sid, *, info=None):
        """Whether this service needs to finalize private fields on `sid`'s `turn_end`."""
        return False

    def prepare_turn_end_fields(self, sid, records, end_fields, *, info=None):
        """Return a read-only `finalize(db) -> dict` callback for `turn_end`, or None."""
        return None

    def turn_end_fields(self, sid, turn_records, end_fields, *, info=None, settings=None):
        """Return extra `turn_end` fields computed purely from in-memory turn records."""
        return None

    def prepare_receipt(self, sid, records, receipt, *, info=None, use_records=None,
                        has_queued_followup=False):
        """Return a database write to commit with a turn's terminal record, if needed."""
        return None

    def turn_ended(self, sid, outcome, *, records=None, receipt=None, info=None, prepared=...):
        """A turn of the session ended (its turn_end written) or parked on
        an ask (outcome "waiting"), its row settled. For a historical end,
        `records` is the branch through that turn's end. `receipt` is the
        terminal record whose prepared writes committed with it."""

    def messages_withdrawn(self, sid, withdrawn_ids):
        """Queued inbox messages were withdrawn from `sid`."""

    def session_released(self, sid):
        """A session runner fully released `sid` (`state.runner is None`, `state.leaving == 0`)."""

    def on_stop_commit(self, db, sid):
        """Optional SQLite mutation committed atomically inside a root stop transaction."""

    def on_stop_committed(self, sid):
        """Optional in-memory notification fired ONLY after a root stop transaction commits."""

    def handoff_sessions(self):
        """Children started with a task and no copied conversation."""
        return ()

    def descendants(self, sid):
        """Return descendant session ids below `sid` in BFS order."""
        return ()

    def parent_session(self, sid):
        """Return the active parent session id of `sid`, or None."""
        return None

    def parent_session_in_db(self, db, sid):
        """Return the parent session id of `sid` using an open SQLite `db`, or None."""
        return None

    def stop_session_work(self, sid, *, by="ancestor_stop"):
        """Stop background work owned by `sid`, returning handles to await."""
        return ()

    def wait_stopped_work(self, handles, deadline):
        """Await previously stopped background work up to monotonic `deadline`."""
        return True

    def after_tree_stop(self, sid, *, settled=True):
        """Finalize durable stop state for `sid` once all descendants have been reaped."""

    def reserve_delete(self, sid):
        """Optional context manager reserving resources BEFORE `held(sid)` / `SessionLock`."""
        return nullcontext()

    def refuse_delete(self, sid):
        """Why the session can't be deleted now, or None."""
        return None

    def refuse_worktree_cleanup(self, sid, *, principal=None):
        """Why the session's managed worktree can't be cleaned up now, or None."""
        return self.refuse_delete(sid)

    def answer_message(self, message, extra, principal, digest):
        """A component-owned timeline may consume a reply without scheduling a model."""
        return None

    def refuse_admit(self, sid=None, *, info=None, workspace=None):
        """Why a new message or session cannot be admitted to `sid`/`workspace` now, or None."""
        return None

    def refuse_fork(self, sid, *, info=None):
        """Why `sid` cannot be forked or spawn a child session now, or None."""
        return None

    def refuse_workspace_change(self, sid, new_workspace, *, current_workspace=None, info=None):
        """Why `sid` cannot switch its workspace to `new_workspace` now, or None."""
        return None

    def fork_effects(self, sid, left):
        """Concrete effects of the parent's later work when a user forks earlier."""
        return ""

    def refuse_rewind(self, sid):
        """Why the session's conversation can't be rewound now, or None."""
        return None

    def session_files(self, sid):
        """Its files of the session, to the trash with the session's log."""
        return []

    def session_deleted(self, sid):
        """The session was deleted: what it kept of it, let go of."""

    def meter_line(self):
        """The line the user's context meter shows a session's context kept
        under (the context component's setting), or None to say nothing."""
        return None

    def header_row_fields(self, sid, info=None):
        """Extra non-None fields to stamp into a session's log header `row`."""
        return {}

    def fork_header_row_fields(self, parent_sid, info):
        """Extra non-None fields inherited from `parent_sid` into a fork header `row`."""
        return {}

    def annotate(self, rows):
        """Add its fields to the session list's rows."""

    def suggested_model(self):
        """An available model when neither the caller nor settings supply a default."""
        return None

    def validate_model_selection(self, model, effort=None):
        """Validate `model`/`effort`; raise `Refused` on failure."""
        return None

    def validate_skills(self, workspace, skills):
        """Validate declarative `skills=[...]` against `workspace`; return canonical list or None."""
        return None

    def prepare_workspace(self, workspace, request_fields, *, principal=None):
        """Optionally prepare a workspace before session creation.

        Returns None or a `PreparedWorkspace`.
        """
        return None

    def session_read_fields(self, sid):
        """Extra fields to attach to a `session/read` reply."""
        return {}

    def settled(self, sid):
        """What is left of it once nothing more happens on its own."""
        return {}

    def stale_sessions(self):
        """Sessions whose derived rows need replay even with an up-to-date log cursor."""
        return ()

    def rebuild(self, db, sid, records):
        """Its rows of the session as the session's log says (design rule
        9), inside the store's transaction `db`: called at start for a
        session whose log is ahead of the database. `records`: the whole
        log, in the current format."""

    def reply(self, sid, ask, payload, *, model, registration_id=None):
        """The reply step, when a reply reaches a parked ask: (choice,
        verdict), or None to leave it to the box's choice alone."""
        return None

    def prepare_message(self, message, extra, *, principal=None):
        """Validate and prepare extra message content before inbox admission."""
        return None

    def rewrite_fork_records(self, parent_sid, child_sid, records):
        """Rewrite copied log records for `child_sid` before writing a fork log."""
        return records

    def session_forked(self, db, parent_sid, child_sid, copied_records, *, header_row=None):
        """Update service rows inside `add_session` for a newly forked session."""

    def after_fork(self, child_sid, copied_records):
        """Post-commit work after a fork is saved."""

    def before_trash(self, sid):
        """Preserve any service references before a session's files move to trash."""

    def message_label(self, entry):
        """Fallback display label for a user message with blank text, or None."""
        return None

    def message_restore(self, entry):
        """Extra fields restored on rewind/fork/user_messages, or None."""
        return None
