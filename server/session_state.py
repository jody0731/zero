"""What the server keeps of one session while it runs, the session's own.

7.5.2, parallel by design: each session owns its state, behind its own lock,
which nothing of another session takes; the runtime keeps only the table of
them, behind one door held for a lookup and a count, never for a query, a
commit or a turn (server/runtime.py). A session's lock may wait on its own
row's commit (an admission, a turn's end), which only that session's other
parts wait for.
"""

import threading


class SessionState:
    def __init__(self, lock):
        # This session's lock: whether a turn of it runs, and which
        self.lock = lock
        # The thread holding the session as its runner (its turns' runner, a
        # compaction, a rewind, a delete), or None
        self.runner = None
        # Its threads past their last turn with their last word still to say
        # (`settled`, then a dispatch)
        self.leaving = 0
        # The turn running: (its Control, its inbox row), or None
        self.running = None
        self.withdrawn_before_start = None
        # Left to the next start's repair: another server holds its lock, or
        # its log or its database failed
        self.blocked = False
        # The harness built for it, kept while the server runs
        self.harness = None
        # The exact file stamp of the last fully checked log
        self.checked_log_stamp = None
        # Per-field revisions keep edits made while a new harness is building.
        self.switch_revision = 0
        self.switch_revisions = {}
        # Orders subscriptions, signals and records without reading draft text.
        self.watch_lock = threading.Lock()
        # Its watching connections, token → Watcher, replaced whole.
        self.watchers = {}
        # A fast first turn can finish before its submitting client subscribes.
        self.first_watch_token = object()
        self.opening_events = None
        # The current buffer, detached when a record is published.
        self.draft = None
        self.draft_generation = 0
        self.last_record_seq = None
        # Its context meter as its watchers last got it
        self.meter = None
        # Active ancestor tree-stop counter (protected by runtime.tree_stop_state_lock)
        self.tree_stop_count = 0
        # Policy/budget/confinement pins changed since the cached harness was built
        self.pins_dirty = False
        # Monotonic revision bumped under state.lock on every pins mutation
        self.pins_revision = 0
        # Snapshot of raw pins active for an in-flight / parked turn
        self.active_turn_pins = None
        # Snapshot of active running/parked turn mode, network, model, effort, and OAuth registration
        self.active_turn_mode = None
        self.active_turn_network = None
        self.active_turn_model = None
        self.active_turn_effort = None
        self.active_turn_registration_id = None

    def block(self):
        self.blocked = True
        self.checked_log_stamp = None

    def clear_harness(self):
        self.harness = None
        self.checked_log_stamp = None
        self.pins_dirty = False
