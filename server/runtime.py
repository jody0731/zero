"""The runtime as a library: messages in, turns run, records out.

A message is admitted into the inbox before its sender hears back. Each session
with queued messages gets a runner thread that runs its turns one at a time,
oldest first; different sessions run side by side. The harness writes every
turn's history to the session log. The server's server (server/server.py) is a
thin shell around this; tests drive it directly.

The order of writes, so a crash anywhere leaves something the boot repair can
finish: admit (the inbox row) → ack; the `user` record → the row delivered and
the session running; the `turn_end` record → the row done and the session idle
or failed. A turn that parks on an ask: the `ask` record → its `asks` row
and the session waiting, the turn's row still delivered; the session's next
message is the reply: the `answer` record → the ask closed and the reply's row
done. A background job's end, check-in or loss is a `job` message written with
its row (jobs/service.py): an idle session starts a turn on it, a running
turn takes it in as a steer, a parked one keeps it until the ask is answered.

Each session has a workspace, a folder fixed when the session is made; none
means `/`, the whole machine. Every record a session's log appends is
handed to the session's watchers in memory, so a watch reads the log only once,
for its catch-up. busy_with() says what keeps the server up; a parked ask doesn't.
A runner past its last turn still has its last word to say (`settled`, then a
dispatch that starts a turn on a message admitted meanwhile), so the runtime
isn't at rest until it has: `wait` and the idle close count it (`leaving`).
A clean stop marks the turns it cuts off, so they resume without using a try:
only a crash uses one (Pi's "a close is not a crash").

From Pi: a message sent while a turn runs either steers it or
waits as a follow-up until the turn answers, and `admit` says which became of
it; a stop gives the turn's untaken steers and follow-ups back to their sender;
`continue` takes a turn that ended without an answer on with a harness note;
`settled` tells a session's watchers that nothing more will happen on its own.
The server keeps what the user has seen of each session, and the list's
listeners hear each change to it (session_actions.py).

The runtime names no component: the assembly hands in how a session is
made, the modes, and the services (server/services.py), which add their
tables, messages, reply step and share of each session.

Parallel by design (7.5.2): each session owns its state, behind its own lock
(server/session_state.py): admission, its runner's next message, its turn's
end, a stop. A message to one session never waits on another's. The runtime
keeps the table of them behind one door (`door`), held only for a lookup or
a count (what runs, what is leaving, what is being admitted), never for a
query, a commit, a thread's start or a service; a session's lock is taken
before the door, never after. Dispatch starts the runner of the session a
message came to, not a look through every session's inbox.
"""

from collections import deque
from contextlib import ExitStack, contextmanager
import json
from pathlib import Path
import threading
import time
import weakref
import traceback

import paths as zero_paths
import settings
import confinement as pin_rules
from core import attribution, entries, timeline
from server import replies
from server.admission import (
    Admission, CONTINUE, Message, WHEN_BUSY, picked, sent_before,
)
from server.rebuild import FAILED, check_modes, header_row
from server.services import Refused
from server.session_actions import SessionActions, title
from server.session_state import SessionState
from server.store import Store
from server.turn_runner import MAX_RESUMES, TurnRunner, switch_note
from server.watchers import BEHIND, DELETED, WATCH_QUEUE_MAX, Watcher, WatcherHub
from sessions.lock import Busy, SessionLock
from sessions.log import DamagedLog, Log

WAIT_LOOK_SECONDS = 0.05


class TreeStopGate:
    """Writer-preferring reader-writer gate for ancestor tree stops vs child/job starts."""

    def __init__(self):
        self._condition = threading.Condition()
        self._shared_count = 0
        self._shared_by_thread = {}
        self._exclusive_active = False
        self._exclusive_owner = None
        self._waiting_exclusive_count = 0

    @contextmanager
    def shared(self):
        ident = threading.get_ident()
        with self._condition:
            if self._exclusive_owner == ident:
                yield_as_owner = True
            else:
                yield_as_owner = False
                owned = self._shared_by_thread.get(ident, 0)
                if owned == 0:
                    while self._exclusive_active or self._waiting_exclusive_count > 0:
                        self._condition.wait()
                self._shared_count += 1
                self._shared_by_thread[ident] = owned + 1
        if yield_as_owner:
            yield
            return
        try:
            yield
        finally:
            with self._condition:
                self._shared_count -= 1
                remaining = self._shared_by_thread[ident] - 1
                if remaining > 0:
                    self._shared_by_thread[ident] = remaining
                else:
                    self._shared_by_thread.pop(ident, None)
                if self._shared_count == 0:
                    self._condition.notify_all()

    @contextmanager
    def exclusive(self):
        ident = threading.get_ident()
        with self._condition:
            self._waiting_exclusive_count += 1
            try:
                while self._exclusive_active or self._shared_count > 0:
                    self._condition.wait()
                self._exclusive_active = True
                self._exclusive_owner = ident
            except BaseException:
                self._waiting_exclusive_count -= 1
                if not self._exclusive_active and self._waiting_exclusive_count == 0:
                    self._condition.notify_all()
                raise
            self._waiting_exclusive_count -= 1
        try:
            yield
        finally:
            with self._condition:
                self._exclusive_active = False
                self._exclusive_owner = None
                self._condition.notify_all()


class Runtime(SessionActions):
    def __init__(self, paths, make_session, modes, services=(), model=None,
                 mode=None, config=None, default_model=None, *, networks=(), prepared_home=None):
        """`make_session(sid, info, log=None, ask=PARK)` builds a harness.
        `modes`: every mode, least to most permissive, as its row
        (protocol/messages.py's row.mode) or its name; a session's asks
        go to the clients following it (they park). `services`: the components'
        (server/services.py), attached once the store is open.
        `config()`: config.toml's settings as they stand (settings.Config), read
        for each new session: its mode and model unless the message names them.
        `model` and `mode` win over the config's. `default_model`: the model
        where neither the message nor the config names one."""
        # The server entry already did this under the same admission lock.
        if prepared_home is None:
            prepared_home = paths.make()
        self.paths = paths
        # Each mode as apps read it (name, about, in_cycle): a name alone is
        # a mode with nothing said of it, which a key steps to
        self.mode_rows = tuple(
            dict(m) if isinstance(m, dict)
            else {"name": m, "about": "", "in_cycle": True} for m in modes)
        self.modes = tuple(m["name"] for m in self.mode_rows)
        self.network_rows = tuple(networks)
        if mode and mode not in self.modes:
            raise ValueError(f"unknown mode {mode!r}; modes: {self.modes}")
        self.store = Store(
            paths.db, [service.schema for service in services if service.schema],
            prepared_home=prepared_home,
            turn_only_sources=tuple(
                source for service in services for source in service.turn_only_sources
            ),
        )
        self.config = config or (lambda: settings.DEFAULTS)
        self.make_session = make_session
        self._model = model
        self.default_model = default_model
        self._mode = mode
        # Each session's own state while the server runs: id → SessionState
        self.states = {}
        # How a session's lock is made (a probe times them)
        self.make_lock = threading.Lock
        # The door to the table and the counts below; `activity` hears each
        # count change
        self.door = threading.Lock()
        self.activity = threading.Condition(self.door)
        # Writer-preferring gate ordering ancestor tree stops vs child/job starts and wakes.
        # Acyclic lock DAG: tree_stop_gate -> state.lock -> Writer -> tree_stop_state_lock.
        self.tree_stop_gate = TreeStopGate()
        # Leaf lock guarding active stopping counts; never held across Writer or I/O.
        self.tree_stop_state_lock = threading.Lock()
        self._stopping_counts = {}
        self._stopping_descendant_counts = {}
        # Sessions held by a runner now, and threads of theirs past their
        # last turn still to say their last word (settled, then a dispatch
        # that may start a turn on a message admitted meanwhile): nothing is
        # at rest until both are none
        self.runner_count = 0
        self.leaving_count = 0
        # Admissions under way, and how many runners and admissions there
        # ever were: a look at what is busy made in two steps sees one that
        # came between (close_if_idle)
        self.admitting = 0
        self.runners_held = 0
        self.admissions = 0
        self.accepting = True
        self.started = False
        # The session list's listeners wait for its version to move
        self.watcher_hub = WatcherHub(self)
        self.list_cache_version = None
        self.list_cache_rows = {}
        self.list_cache_lock = threading.Lock()
        self.list_build_lock = threading.Lock()
        self.admission = Admission(self)
        self.turn_runner = TurnRunner(self)
        self.store.on_change = self.notify_list_changed
        self.store.on_inbox = self.watcher_hub._notify_waiters
        # The components' services by name and the messages they add.
        self.services = {}
        self.messages = {}
        self.streaming_messages = {}
        self.volatile_replies = set()
        self.principal_messages = ()
        self.deferred_wait_messages = {}
        self.deferred_claim_messages = ()
        self.features = ()
        for service in services:
            service.attach(self)
            self.services[service.name] = service
            self.messages.update(service.messages())
            self.streaming_messages.update(service.streaming_messages())
            self.volatile_replies.update(service.volatile_replies)
            self.principal_messages += tuple(service.principal_messages)
            for msg_name in service.deferred_wait_messages:
                self.deferred_wait_messages[msg_name] = service
            self.deferred_claim_messages += tuple(service.deferred_claim_messages)
            self.features += tuple(
                f for f in service.features if f not in self.features
            )

    @property
    def model(self):
        """A new session's model, where its first message names none."""
        return self._model or self.config()["model"] or self.default_model or next(
            (model for service in self.services.values() if (model := service.suggested_model())), None,
        )

    @property
    def mode(self):
        return self._mode or self.config()["mode"]

    @property
    def network(self):
        return self.config().get("network", settings.DEFAULTS["network"])

    def initial_mode(self, mode, *, unattended=False):
        if mode is None:
            mode = "workspace" if unattended else self.mode
        return self.check_mode(mode)

    def tracked_receipt_sessions(self):
        found = set()
        for service in self.services.values():
            found.update(service.tracked_receipt_sessions())
        return found

    def tracks_receipts(self, sid):
        return any(service.tracks_receipts(sid)
                   for service in self.services.values())

    def check_mode(self, mode):
        """The mode, if the server has it; Refused if not."""
        if mode not in self.modes:
            raise Refused(f"unknown mode {mode!r}; modes: {self.modes}")
        return mode

    def state(self, sid):
        """The session's own state, made on its first use."""
        found = self.states.get(sid)
        if found is not None:
            return found
        with self.door:
            found = self.states.get(sid)
            if found is None:
                found = self.states[sid] = SessionState(self.make_lock())
            return found

    def all_states(self):
        """(id, state) for every session the server keeps, as they are now."""
        with self.door:
            return list(self.states.items())

    # What runs and what is kept, as one look across the sessions: for the
    # tests, the evals and the probes; the runtime reads each session's own

    @property
    def runners(self):
        return {sid: s.runner for sid, s in self.all_states() if s.runner is not None}

    @property
    def running(self):
        return {sid: s.running for sid, s in self.all_states()
                if s.running is not None}

    @property
    def live(self):
        return {sid: s.harness for sid, s in self.all_states()
                if s.harness is not None}

    @property
    def watchers(self):
        return {sid: dict(s.watchers) for sid, s in self.all_states() if s.watchers}

    @property
    def blocked(self):
        return {sid for sid, s in self.all_states() if s.blocked}

    @property
    def leaving(self):
        return {sid: s.leaving for sid, s in self.all_states() if s.leaving}

    def hold_runner(self, state, thread, while_accepting=False):
        """`state.lock` held: `thread` is the session's runner, so no other
        turn of it starts; counted, so a look at what is busy made in two
        steps sees one that came between (close_if_idle). `while_accepting`:
        not once the idle close has begun (False then)."""
        with self.activity:
            if while_accepting and not self.accepting:
                return False
            self.runner_count += 1
            self.runners_held += 1
        state.runner = thread
        return True

    def let_go(self, state, leaving):
        """`state.lock` held: its runner lets go of the session; `leaving`,
        with its last word still to say (said_last_word)."""
        if leaving:
            state.leaving += 1
        state.runner = None
        with self.activity:
            self.runner_count -= 1
            if leaving:
                self.leaving_count += 1
            self.activity.notify_all()

    def said_last_word(self, sid, state):
        with state.lock:
            state.leaving -= 1
        # Release observers see the session as available while shutdown still
        # owes this thread a live store.
        try:
            self.session_released(sid)
        finally:
            with self.activity:
                self.leaving_count -= 1
                self.activity.notify_all()

    def session_released(self, sid):
        self.watcher_hub._notify_waiters((sid,))
        for service in self.services.values():
            service.session_released(sid)

    @contextmanager
    def admitting_change(self):
        """Fence publication, including an entire admission between idle checks."""
        with self.door:
            if not self.accepting:
                raise Refused("ZERO is shutting down. Retry after it reconnects.")
            self.admitting += 1
            self.admissions += 1
        try:
            yield
        finally:
            with self.door:
                self.admitting -= 1

    def busy_now(self):
        """`door` held: a runner holds a session, says its last word, or a
        message is being admitted."""
        return bool(self.runner_count or self.leaving_count or self.admitting)

    @property
    def list_version(self):
        return self.watcher_hub.list_version

    def notify_list_changed(self, changed_sids=()):
        return self.watcher_hub.notify_list_changed(changed_sids)

    def wait_list(self, version, timeout):
        return self.watcher_hub.wait_list(version, timeout)

    def wake(self, sid=None):
        """Dispatch an admitted notice to its session, or look for waiting ones."""
        if self.started:
            self.dispatch(sid)

    def ensure_promoted_fork_log(self, sid):
        """Promote any committed `.fork.tmp` file for `sid` idempotently before reads."""
        if not sid:
            return
        staged = self.paths.sessions / f".{sid}.fork.tmp"
        if not staged.exists():
            return
        final = self.paths.sessions / f"{sid}.jsonl"
        if final.exists() or self.store.session(sid) is None:
            return
        try:
            zero_paths.promote_file(staged, final)
        except FileNotFoundError:
            pass

    def log(self, sid, lock=None):
        """A session's log; what it appends reaches the session's watchers."""
        self.ensure_promoted_fork_log(sid)
        log = Log(self.paths.sessions / f"{sid}.jsonl", lock=lock)
        writer = weakref.ref(log)
        log.on_append = lambda record: self.appended(sid, record, writer())
        return log

    def stage_session_log(self, sid, *, header_kwargs, extra_entries=()):
        """Atomically stage a new session's log header + entries and promote to `<sid>.jsonl`."""
        final_path = self.paths.sessions / f"{sid}.jsonl"
        staged_path = self.paths.sessions / f".{sid}.jsonl.tmp"
        try:
            staged_log = Log(staged_path)
            records = [staged_log.append("session", **header_kwargs)]
            for entry in extra_entries:
                records.append(staged_log.append(entry))
            zero_paths.promote_file(staged_path, final_path)
            return records
        except BaseException:
            staged_path.unlink(missing_ok=True)
            raise

    def read_log(self, sid):
        """Use the harness's log cache where this runtime already has one."""
        state = self.states.get(sid)
        harness = state.harness if state is not None else None
        return harness.log if harness is not None else self.log(sid)

    def read_records(self, sid):
        return self.read_log(sid).records()

    def read_header(self, sid):
        try:
            return self.read_log(sid).first_record()
        except timeline.UNOPENABLE_LOG_ERRORS:
            return None

    def inspect_session_header(self, sid):
        """Read `sid`'s log header strictly; block or refuse unopenable logs."""
        state = self.state(sid)
        try:
            return self.read_log(sid).first_record()
        except timeline.UNOPENABLE_LOG_ERRORS as exc:
            state.block()
            raise Refused(str(exc)) from None
        except (OSError, ValueError, TypeError, KeyError, RecursionError) as exc:
            raise Refused(str(exc)) from None

    def read_branch(self, sid, *, log=None):
        records = (log or self.read_log(sid)).branch()
        check_modes(records)
        return records

    def read_verified_records(self, sid):
        log = self.read_log(sid)
        try:
            try:
                return log.records()
            except DamagedLog:
                return log.read_prefix().records
        except timeline.UNOPENABLE_LOG_ERRORS:
            return ()

    @property
    def private_ask_kinds(self):
        kinds = {}
        for service in self.services.values():
            kinds.update(service.private_ask_kinds)
        return kinds

    def appended(self, sid, record, log):
        state = self.state(sid)
        harness = state.harness
        if harness is not None:
            if harness.log is log:
                if not state.blocked:
                    state.checked_log_stamp = log.checked_stamp
            else:
                # A side writer appended through a separate Log instance.
                harness.log.last_seq = None
        if entries.has(record.entry, "turn_end"):
            self.store.mark_ended(sid, record.seq)
        # Publishing the record detaches the draft, leaving its queued tail.
        self.publish(sid, {"record": record})
        self.meter(sid, log)

    def meter(self, sid, log=None):
        return self.watcher_hub.meter(sid, log)

    def draft(self, sid, step, draft):
        return self.watcher_hub.draft(sid, step, draft)

    def current_draft(self, sid):
        return self.watcher_hub.current_draft(sid)

    def session_lock(self, sid):
        return SessionLock(self.paths.locks / f"{sid}.lock")

    def meter_line(self):
        """The line the user's context meter shows, as the services say it
        (the context component's setting); None: the model's window."""
        for service in self.services.values():
            line = service.meter_line()
            if line is not None:
                return line
        return None

    def message_fields(self):
        """What a message carries beside its text onto its user record:
        core's (attribution.MESSAGE_FIELDS) and those the services read."""
        names = list(attribution.MESSAGE_FIELDS)
        for service in self.services.values():
            names += [n for n in service.message_fields if n not in names]
        return names

    def validate_model_selection(self, model, effort=None):
        """Validate `model`/`effort` across services; raise `Refused`."""
        for service in self.services.values():
            service.validate_model_selection(model, effort)

    def validate_skills(self, workspace, skills):
        """Validate declarative `skills=[...]` against `workspace`; return canonical list or None."""
        if skills is None:
            return None
        skills_service = self.services.get("skills")
        if skills_service is not None:
            return skills_service.validate_skills(workspace, skills)
        if not isinstance(skills, (list, tuple)):
            raise Refused("skills must be a list of installed skill names.")
        if skills:
            raise Refused("Skills service is unavailable.")
        return []

    def prepare_workspace(self, workspace, request_fields, *, principal=None):
        """Run service workspace preparation hooks, rolling back prior hooks on error."""
        current = workspace
        pins_patch = {}
        writers = []
        after_commits = []
        rollbacks = []
        reuse_session = None
        try:
            for service in self.services.values():
                prepared = service.prepare_workspace(
                    current, request_fields, principal=principal,
                )
                if prepared is None:
                    continue
                if prepared.reuse_session is not None:
                    reuse_session = prepared.reuse_session
                    for undo in reversed(rollbacks):
                        undo()
                    return current, {}, (), (), (), reuse_session
                if prepared.workspace is not None:
                    current = prepared.workspace
                if prepared.pins_patch:
                    pins_patch = pin_rules.merge_pins(pins_patch, prepared.pins_patch)
                if prepared.row_writer is not None:
                    writers.append(prepared.row_writer)
                if prepared.after_commit is not None:
                    after_commits.append(prepared.after_commit)
                if prepared.rollback is not None:
                    rollbacks.append(prepared.rollback)
        except BaseException:
            for undo in reversed(rollbacks):
                undo()
            raise
        return (
            current,
            pins_patch,
            tuple(writers),
            tuple(after_commits),
            tuple(rollbacks),
            reuse_session,
        )

    def refuse_admit_reason(self, sid=None, *, info=None, workspace=None):
        """Return the first refusal reason blocking admission on `sid`/`workspace`, or None."""
        for service in self.services.values():
            if why := service.refuse_admit(sid, info=info, workspace=workspace):
                return why
        return None

    def check_refuse_admit(self, sid=None, *, info=None, workspace=None):
        """Raise Refused if any service blocks admitting to `sid` or `workspace`."""
        if why := self.refuse_admit_reason(sid, info=info, workspace=workspace):
            raise Refused(why)

    def check_refuse_fork(self, sid, *, info=None):
        """Raise Refused if any service blocks forking or spawning a child of `sid`."""
        for service in self.services.values():
            if why := service.refuse_fork(sid, info=info):
                raise Refused(why)

    def check_refuse_workspace_change(
        self, sid, new_workspace, *, current_workspace=None, info=None,
    ):
        """Raise Refused if any service blocks changing `sid`'s workspace."""
        for service in self.services.values():
            if why := service.refuse_workspace_change(
                sid,
                new_workspace,
                current_workspace=current_workspace,
                info=info,
            ):
                raise Refused(why)

    def session_read_fields(self, sid):
        """Collect extra service fields for a `session/read` reply."""
        extra = {}
        for service in self.services.values():
            fields = service.session_read_fields(sid)
            if fields:
                extra.update(fields)
        return extra

    def prepare_message(self, message, extra, *, principal=None):
        prepared = []
        for service in self.services.values():
            item = service.prepare_message(message, extra, principal=principal)
            if item is not None:
                prepared.append(item)
        return prepared

    def message_label(self, entry):
        for service in self.services.values():
            label = service.message_label(entry)
            if label:
                return label
        return ""

    def message_restore(self, entry):
        restored = {}
        for service in self.services.values():
            item = service.message_restore(entry)
            if item:
                restored.update(item)
        return restored

    def admit(self, message, extra=None, *, legacy_send=False, principal=None, claims=()):
        return self.admission.admit(
            message, extra, legacy_send=legacy_send, principal=principal, claims=claims,
        )

    @contextmanager
    def membership_guard(self):
        """Acquire every service membership lock in deterministic service-name order."""
        locks = [
            lock
            for _, service in sorted(self.services.items())
            if (lock := service.membership_lock()) is not None
        ]
        with ExitStack() as stack:
            for lock in locks:
                stack.enter_context(lock)
            yield

    def forbidden_writable_roots(self, mode, confinement=None):
        return self.paths.control if mode != "full" or confinement else ()

    def mark_tree_stopping(self, sids, *, descendants=()):
        """Increment stopping counts for `sids` and `descendants` under the leaf lock."""
        pairs = [(sid, self.state(sid)) for sid in sids]
        descendant_ids = tuple(descendants)
        with self.tree_stop_state_lock:
            for sid, state in pairs:
                state.tree_stop_count += 1
                self._stopping_counts[sid] = self._stopping_counts.get(sid, 0) + 1
            for sid in descendant_ids:
                self._stopping_descendant_counts[sid] = (
                    self._stopping_descendant_counts.get(sid, 0) + 1
                )

    def unmark_tree_stopping(self, sids, *, descendants=()):
        """Decrement stopping counts for `sids` and `descendants` under the leaf lock."""
        pairs = [(sid, self.state(sid)) for sid in sids]
        descendant_ids = tuple(descendants)
        with self.tree_stop_state_lock:
            for sid, state in pairs:
                state.tree_stop_count = max(0, state.tree_stop_count - 1)
                remaining = self._stopping_counts.get(sid, 0) - 1
                if remaining > 0:
                    self._stopping_counts[sid] = remaining
                else:
                    self._stopping_counts.pop(sid, None)
            for sid in descendant_ids:
                remaining = self._stopping_descendant_counts.get(sid, 0) - 1
                if remaining > 0:
                    self._stopping_descendant_counts[sid] = remaining
                else:
                    self._stopping_descendant_counts.pop(sid, None)

    def stopping_session_ids(self):
        """Snapshot currently stopping session ids under the leaf state lock."""
        with self.tree_stop_state_lock:
            return frozenset(self._stopping_counts)

    def stopping_descendant_ids(self):
        """Snapshot currently stopping descendant session ids under the leaf state lock."""
        with self.tree_stop_state_lock:
            return frozenset(self._stopping_descendant_counts)

    def is_stopping_tree_locked(self, sid):
        """Whether `sid` or any ancestor is stopping (safe with or without `tree_stop_gate`)."""
        return self.is_stopping_tree(sid)

    def descendant_sessions(self, sid):
        """Return every descendant session id below `sid`, deduplicated in transitive BFS order."""
        found = []
        seen = {sid}
        pending = deque([sid])
        while pending:
            current = pending.popleft()
            for service in self.services.values():
                for child in service.descendants(current):
                    if child not in seen:
                        seen.add(child)
                        found.append(child)
                        pending.append(child)
        return found

    def stop_session_work(self, sid, *, by="ancestor_stop"):
        """Stop background work owned by `sid` across all services."""
        stopped = []
        for service in self.services.values():
            handles = service.stop_session_work(sid, by=by)
            if handles:
                stopped.append((service, handles))
        return stopped

    def after_tree_stop(self, tree_ids, *, settled):
        """Finalize stopped work from the leaves up, including nested runs."""
        for sid in reversed(tree_ids):
            for service in self.services.values():
                service.after_tree_stop(sid, settled=settled)

    def stop_commit_writers(self, sid):
        """Return service DB writers that commit stop intent atomically with a root stop."""
        return tuple(service.on_stop_commit for service in self.services.values())

    def notify_stop_committed(self, sid):
        """Notify services in-memory ONLY after a root stop transaction has committed."""
        for service in self.services.values():
            service.on_stop_committed(sid)

    def notify_withdrawn(self, sid, withdrawn_ids):
        """Notify services that queued inbox turns were withdrawn from `sid`."""
        if not withdrawn_ids:
            return
        for service in self.services.values():
            service.messages_withdrawn(sid, withdrawn_ids)

    def _matches_stopping_set(self, sid, stopping, *, db=None):
        """Whether `sid` or any ancestor belongs to `stopping`."""
        if not stopping:
            return False
        curr = sid
        seen = set()
        while curr and curr not in seen:
            seen.add(curr)
            if curr in stopping:
                return True
            parent = None
            if db is not None:
                try:
                    found = db.execute(
                        "SELECT parent FROM subagents WHERE session = ?", (curr,),
                    ).fetchone()
                    if found is not None:
                        parent = found["parent"]
                except Exception:
                    parent = None
                if parent is None:
                    for service in self.services.values():
                        parent = service.parent_session_in_db(db, curr)
                        if parent is not None:
                            break
                if parent is None:
                    row = db.execute(
                        "SELECT parent, started_by FROM sessions WHERE id = ?", (curr,),
                    ).fetchone()
                    if row is not None and row["started_by"] == "zero":
                        parent = row["parent"]
            else:
                for service in self.services.values():
                    parent = service.parent_session(curr)
                    if parent is not None:
                        break
                if parent is None:
                    row = self.store.session(curr)
                    if row is not None and row.get("started_by") == "zero":
                        parent = row.get("parent")
            curr = parent
        return False

    def is_stopping_tree(self, sid, *, db=None):
        """Whether `sid` or any ancestor has an active tree stop in flight.

        Uses only the leaf `tree_stop_state_lock` (never `tree_stop_gate`), so
        SQLite `Writer` callbacks can pass their open `db` safely without deadlock.
        """
        return self._matches_stopping_set(sid, self.stopping_session_ids(), db=db)

    def is_stopping_descendant(self, sid, *, db=None):
        """Whether `sid` or any ancestor is marked as a stopping descendant.

        Excludes the tree-stop root so a root session does not drop or withdraw
        its own turns while its descendants are stopping.
        """
        return self._matches_stopping_set(sid, self.stopping_descendant_ids(), db=db)

    def stop_descendants_for_timeout(
        self, sid, *, expected_control=None, stop_detail=None, settle_timeout_seconds=5.0,
    ):
        """Atomically stop `sid`'s descendants (and own jobs if subagent) on timeout."""
        return self.admission.stop_descendants_for_timeout(
            sid,
            expected_control=expected_control,
            stop_detail=stop_detail,
            settle_timeout_seconds=settle_timeout_seconds,
        )

    def check_expected_seq(self, sid, expected_seq):
        """With `state.lock` held: verify `expected_seq` against queued inbox then log."""
        if expected_seq is None:
            return None
        if type(expected_seq) is not int or expected_seq < 0:
            raise Refused("expected_seq must be a nonnegative integer")
        # Read queued inbox BEFORE log cursor: runners append to the log before
        # transitioning inbox rows under state.lock, so this order cannot observe
        # an old cursor with an already-emptied queue.
        has_queued = self.store.has_queued_input(sid)
        log = self.read_log(sid)
        last = log.last_record()
        current_seq = last.seq if last is not None else 0
        if current_seq != expected_seq or has_queued:
            events = []
            if current_seq > expected_seq:
                records, _ = self.history(sid, after=expected_seq, limit=None)
                events = [
                    wire for rec, origin in self.record_sessions(sid, records)
                    if (wire := replies.record(rec, session=origin)) is not None
                ]
            return {
                "status": "seq_advanced",
                "current_seq": current_seq,
                "events": events,
            }
        return None

    def check_reply(self, sid, message, expected, *, principal=None):
        return self.admission.check_reply(sid, message, expected, principal=principal)

    def admit_to_session(self, message, sid, new, payload, legacy_send,
                         claims=(), *, principal=None,
                         fork_context=None, on_commit=None,
                         on_admit_under_lock=None,
                         validate_continuation_selection=None):
        return self.admission.admit_to_session(
            message, sid, new, payload, legacy_send, claims=claims,
            principal=principal,
            fork_context=fork_context, on_commit=on_commit,
            on_admit_under_lock=on_admit_under_lock,
            validate_continuation_selection=validate_continuation_selection,
        )

    def handled_as(self, sid, state, message, legacy_send=False, *, pins_verified=False):
        return self.admission.handled_as(sid, state, message, legacy_send, pins_verified=pins_verified)

    def continue_turn(self, sid, msg_id, source, *, expected_seq=None, principal=None):
        return self.admission.continue_turn(
            sid, msg_id, source, expected_seq=expected_seq, principal=principal,
        )

    def start(self):
        """Bring the database in step with the logs, finish what a crash or a
        stop left, then run what is queued."""
        if self.started:
            self.dispatch()
            return
        session_info = self.rebuild_ahead()
        # The services next: jobs a crash cut off are told, so their notices
        # are repaired and run like any queued message
        for service in self.services.values():
            service.begin()
        sessions = dict.fromkeys(row["session"] for row in self.store.unfinished_rows())
        for sid in sessions:
            state = self.states.get(sid)
            if state is not None and state.blocked:
                continue
            lock = self.session_lock(sid)
            try:
                self.turn_runner.check_turn_log(sid)
                lock.acquire()
                try:
                    for row in self.store.rows(sid):
                        if row["status"] != "done":
                            self.repair(row, lock, info=session_info.get(sid))
                finally:
                    lock.release()
            except timeline.UNOPENABLE_LOG_ERRORS:
                continue
            except Exception as error:
                self.state(sid).block()
                print(f"Skipping boot repair for {sid}: {error}")
                if not isinstance(error, (Busy, OSError)):
                    traceback.print_exc()
        for service in self.services.values():
            service.before_dispatch()
        self.started = True
        self.dispatch()
        for service in self.services.values():
            service.after_start()

    def adopt_logs(self):
        return self.turn_runner.adopt_logs()

    def rebuild_ahead(self):
        return self.turn_runner.rebuild_ahead()

    def repair(self, row, lock=None, *, info=None):
        return self.turn_runner.repair(row, lock, info=info)

    def _repair(self, row, lock, *, info=None):
        return self.turn_runner._repair(row, lock, info=info)

    def repair_end(self, log, pending, row, outcome, detail=None, stopped=False, *,
                   error=None, info=None, actor=None):
        return self.turn_runner.repair_end(
            log, pending, row, outcome, detail, stopped, error=error, info=info, actor=actor,
        )

    def dispatch(self, sid=None):
        return self.turn_runner.dispatch(sid)

    def start_runner(self, sid):
        return self.turn_runner.start_runner(sid)

    def runner(self, sid, state):
        return self.turn_runner.runner(sid, state)

    def run_queued(self, sid, state, lock):
        return self.turn_runner.run_queued(sid, state, lock)

    def run_turn(self, sid, row, lock=None):
        return self.turn_runner.run_turn(sid, row, lock)

    def _run_turn(self, sid, row, lock, control):
        return self.turn_runner._run_turn(sid, row, lock, control)

    def end_for_missing_workspace(self, sid, row, log, records, begun, text, workspace,
                                  *, child_entries=(), registration_id=None, info=None):
        return self.turn_runner.end_for_missing_workspace(
            sid, row, log, records, begun, text, workspace,
            child_entries=child_entries, registration_id=registration_id, info=info,
        )

    def finish_turn(self, sid, session, turn, row, *, registration_id=None, info=None):
        return self.turn_runner.finish_turn(sid, session, turn, row,
                                            registration_id=registration_id, info=info)

    def take_reply(self, sid, row, ask, turn_id, log, control, *, turn_owner=None):
        return self.turn_runner.take_reply(
            sid, row, ask, turn_id, log, control, turn_owner=turn_owner,
        )

    def reply_step(self, sid, ask, payload, *, model, registration_id=None):
        return self.turn_runner.reply_step(
            sid, ask, payload, model=model, registration_id=registration_id,
        )

    def header_row_for(self, sid, info):
        """Build a session log header's `row`, including service-owned fields."""
        row = header_row(info)
        for service in self.services.values():
            extra = service.header_row_fields(sid, info)
            if extra:
                row.update(extra)
        return row

    def fork_header_row_for(self, parent_sid, info, *, extra_fields=None):
        """Build a fork header's `row` from `info`, parent-inherited fields, and `extra_fields`."""
        row = header_row(info)
        for service in self.services.values():
            extra = service.fork_header_row_fields(parent_sid, info)
            if extra:
                row.update(extra)
        if extra_fields:
            row.update(extra_fields)
        return row

    def harness_for_turn(
        self, sid, log, records, begun, *, info, switch_revisions=None,
        pins_revision=None,
    ):
        return self.turn_runner.harness_for_turn(
            sid, log, records, begun, info=info, switch_revisions=switch_revisions,
            pins_revision=pins_revision,
        )

    def harness(self, sid, log=None, info=None):
        return self.turn_runner.harness(sid, log, info)

    def preview_session(self, row):
        """Build a separate opening without publishing a turn or replacing a running harness."""
        sid = row["id"]
        info = {**row, "_resuming": True, "_preview": True}
        session = self.make_session(sid, info)
        session.tool_context["preview"] = True
        self.turn_runner.configure_session(sid, session, info)
        self.session_built(sid, session)
        return session

    def session_built(self, sid, session):
        """Each service's share of a harness built for this session (the jobs:
        its tools start jobs through the server)."""
        for service in self.services.values():
            service.session_built(sid, session)

    def needs_turn_end_fields(self, sid, *, info=None):
        return any(
            service.needs_turn_end_fields(sid, info=info)
            for service in self.services.values()
        )

    def prepare_turn_end_fields(self, sid, records, end_fields, *, info=None):
        finalizers = []
        for service in self.services.values():
            finalize = service.prepare_turn_end_fields(sid, records, end_fields, info=info)
            if finalize is not None:
                finalizers.append(finalize)
        return finalizers

    def turn_ended(self, sid, outcome, *, records=None, receipt=None, info=None, prepared=None):
        """Each service told that a turn of the session ended or parked (a
        subagent's report to its parent). A service that fails here leaves
        the turn as it ended."""
        for name, service in self.services.items():
            try:
                if prepared is None:
                    service.turn_ended(
                        sid, outcome, records=records, receipt=receipt, info=info,
                    )
                else:
                    service.turn_ended(
                        sid, outcome, records=records, receipt=receipt, info=info,
                        prepared=prepared.get(name),
                    )
            except Exception:
                traceback.print_exc()

    def turn_busy(self, sid):
        """Whether a turn of the session runs, or a queued message would
        start one."""
        state = self.state(sid)
        with state.lock:
            return state.runner is not None or self.store.has_queued(sid)

    def stop_turn(self, sid, msg_id, source, **target):
        return self.admission.stop_turn(sid, msg_id, source, **target)

    def subscribe(self, sid, *, after=0, draft_deltas=False, connection=None):
        return self.watcher_hub.subscribe(sid, after=after, draft_deltas=draft_deltas, connection=connection)

    def unsubscribe(self, sid, token):
        return self.watcher_hub.unsubscribe(sid, token)

    def publish(self, sid, event, *, turn_seq=None):
        return self.watcher_hub.publish(sid, event, turn_seq=turn_seq)

    def close_watchers(self, reason):
        return self.watcher_hub.close_watchers(reason)

    def forget_state(self, sid):
        return self.watcher_hub.forget(sid)

    def settled(self, sid):
        """None while a turn runs or a queued message would start one; else
        what is left: the open ask's question, if any, and what the services
        leave (running jobs) (Pi's `agent_settled`)."""
        state = self.state(sid)
        with state.lock:
            if state.runner is not None or self.store.has_queued(sid):
                return None
        ask = self.store.open_ask(sid)
        if ask and ask.get("kind") == "observation":
            return None
        left = {"ask": None if ask is None else replies.ask_row(ask)}
        for service in self.services.values():
            left.update(service.settled(sid))
        return left

    def append_between_turns(self, sid, refused, type, **fields):
        return self.turn_runner.append_between_turns(sid, refused, type, **fields)

    def prepare_side_writer(self, sid, *, timeout=10.0):
        self.turn_runner.prepare_side_writer(sid, timeout=timeout)

    def append_side_record(self, sid, entry, *, timeout=10.0, expected_seq=None,
                           before_append=None):
        return self.turn_runner.append_side_record(
            sid, entry, timeout=timeout, expected_seq=expected_seq,
            before_append=before_append,
        )

    def run_on_session(self, sid, name, fn, *, if_busy=None, precheck=None):
        return self.turn_runner.run_on_session(
            sid, name, fn, if_busy=if_busy, precheck=precheck,
        )

    def _run_on_session(self, sid, state, fn):
        return self.turn_runner._run_on_session(sid, state, fn)

    def busy_with(self):
        """What keeps the server up besides its clients: turns running, resuming
        or saying their last word, messages that can start one, running jobs. A
        parked ask waits on disk and keeps nothing up."""
        states = self.all_states()
        turns = sorted(sid for sid, s in states if s.runner is not None or s.leaving)
        blocked = {sid for sid, s in states if s.blocked}
        queued = [s for s in self.store.waiting_sessions() if s not in blocked]
        reasons = {"turns": turns, "queued": sorted(set(queued) - set(turns))}
        for service in self.services.values():
            reasons.update(service.busy_with())
        return {name: value for name, value in reasons.items() if value}

    def queued_unblocked(self):
        """Sessions with a message that can start a turn, less those left to
        the next start's repair."""
        return set(self.store.waiting_sessions()) - self.blocked

    def wait(self, timeout=None):
        """True once no turn is running or about to start and nothing is queued
        (or stopping)."""
        deadline = None if timeout is None else time.monotonic() + timeout

        def left():
            return None if deadline is None else max(0.0, deadline - time.monotonic())

        while True:
            with self.activity:
                if not self.activity.wait_for(
                        lambda: not (self.runner_count or self.leaving_count or
                                     any(s.has_held_turns() for s in self.services.values())),
                        left()):
                    return False
            if not self.accepting or not self.queued_unblocked():
                return True
            # A message no runner has taken yet: one is on its way, or none
            # comes before the deadline
            with self.activity:
                pause = WAIT_LOOK_SECONDS if deadline is None else min(
                    WAIT_LOOK_SECONDS, left())
                if not pause:
                    return False
                self.activity.wait(pause)

    def close_if_idle(self):
        """Take no new messages, but only if nothing is busy: True if the
        server may go. The inbox and the services are looked at outside the
        door (design rule 12), between two looks at what runs: what a
        service has at work is started by a turn or a message, which the
        second look sees by its counts, running or come and gone. The inbox
        is read once more under the door, at rest, for a notice a service
        committed between the two."""
        with self.door:
            if self.busy_now():
                return False
            held, admitted = self.runners_held, self.admissions
        if self.queued_unblocked():
            return False
        if any(v for service in self.services.values()
               for v in service.busy_with().values()):
            return False
        blocked = self.blocked
        with self.door:
            if (self.busy_now() or self.runners_held != held
                    or self.admissions != admitted):
                return False
            if set(self.store.waiting_sessions()) - blocked:
                return False
            self.accepting = False
            return True

    def stop(self, timeout=10):
        """Take no new messages; give running turns up to `timeout` to end.

        True if they did. A turn still running resumes at the next start,
        without using a try: this is a clean stop, not a crash.
        """
        with self.door:
            self.accepting = False
        with self.activity:
            drained = self.activity.wait_for(
                lambda: not (self.runner_count or self.leaving_count), timeout,
            )
        for _, state in self.all_states():
            running = state.running
            if running is not None:
                self.store.mark_clean_stop(
                    running[1]["id"], arrival=running[1]["arrival"],
                )
        # Then the services: each job's loss is written before it is killed
        for service in self.services.values():
            service.shutdown()
        return drained
