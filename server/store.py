"""The runtime's state in SQLite: what is waiting and what is running.

History lives in the session logs (sessions/log.py), the truth (design rule
9); this holds the inbox, the session list and the asks waiting for a reply,
and the server services' tables (jobs/store.py). What of it the log says is
rebuilt from the log (server/rebuild.py): a session's row keeps the newest
record its rows are in step with (`log_seq`). The database is born with its
whole schema. Only the offline home updater advances a store format.

One writer, many readers (7.5.2: the database off its one connection and
lock). Every change is a function of the write connection, handed to the
database's writer thread through a capped queue (`write`): the writer takes
what is waiting, runs each change in a savepoint of its own (one that fails
is undone alone and its caller gets the error), and commits them in one
transaction. Each caller waits for that commit. WAL NORMAL keeps committed
rows across a process exit. A power loss can lose commits since the last
sync, and the session logs can rebuild rows from their durable boundaries.
Reads take a
connection from a pool and never wait on a write: SQLite's WAL lets them read
the last commit while the writer writes. `on_change` hears each committed
transaction, on the writer's thread: the server's live session list.
"""

import json
import os
import queue
import sqlite3
import threading
import time
import traceback
import weakref
from collections import deque
from collections.abc import Mapping
from contextlib import suppress
from datetime import datetime

import paths
from core import attribution, entries, timeline
from server.rebuild import labels_of, merge_fork_metadata

FILE_FORMAT = 18
# The most changes one transaction takes; the rest wait for the next one
BATCH_MOST = 256
# Changes waiting for the writer at most (design rule 12: every queue has a
# cap); a caller past it waits for room
QUEUE_MOST = 10_000
# Read connections at most, taken in turn from a pool: one a core, within
# reason
READERS_MOST = min(16, max(4, os.cpu_count() or 4))
# How long a connection waits for SQLite's own lock (another process's
# checkpoint, a tool reading the file) before it fails
BUSY_SECONDS = 10

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    source TEXT NOT NULL,
    -- What its next turn runs with; the user may change them
    model TEXT NOT NULL,
    mode TEXT NOT NULL,
    network TEXT NOT NULL DEFAULT 'on',
    -- The folder its commands run in; / is the whole machine
    workspace TEXT NOT NULL,
    confinement TEXT,
    -- idle, running, waiting, failed
    state TEXT NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    -- The newest record the user has seen, and when they last looked
    seen_seq INTEGER NOT NULL DEFAULT 0,
    seen_at REAL,
    -- The newest turn_end's seq: news while it is past seen_seq
    end_seq INTEGER NOT NULL DEFAULT 0,
    archived INTEGER NOT NULL DEFAULT 0,
    pinned INTEGER NOT NULL DEFAULT 0,
    sort_order TEXT,
    -- What the user set since the last turn started, as JSON: the next new
    -- turn logs it as a switch and clears it
    switch TEXT,
    -- The session a sub-session sits under (a fork, a subagent); NULL for
    -- any other
    parent TEXT,
    -- The fork point and ancestor cutoffs, as JSON. {} is a handoff without a copy.
    forked_from TEXT,
    -- Who started it: zero (a subagent), else the user (NULL before 0.6.7)
    started_by TEXT,
    -- The newest log record its rows are in step with: a log past it is
    -- rebuilt from at start (server/rebuild.py)
    log_seq INTEGER NOT NULL DEFAULT 0,
    -- Monotonic counter bumped per committed writer batch touching this session
    summary_revision INTEGER NOT NULL DEFAULT 0,
    -- Server-derived Actor that commissioned this session, as JSON
    commissioned_by TEXT,
    -- Durable confinement/budget pins and monotonic ancestor ceiling, as JSON
    pins TEXT
);
CREATE TABLE IF NOT EXISTS inbox (
    -- The order messages arrived in
    arrival INTEGER PRIMARY KEY AUTOINCREMENT,
    -- The sender's id: a message sent twice by the same caller is kept once
    id TEXT NOT NULL,
    owner_key TEXT NOT NULL DEFAULT '',
    session TEXT NOT NULL REFERENCES sessions(id),
    -- user, stop, or a notice's source (a job ended, checked in or was lost)
    kind TEXT NOT NULL,
    source TEXT NOT NULL,
    payload TEXT NOT NULL,
    -- queued, delivered (its turn is running), done
    status TEXT NOT NULL,
    created_at REAL NOT NULL,
    resume_count INTEGER NOT NULL DEFAULT 0,
    -- 1 when a clean stop cut its turn off: the resume uses no try
    clean_stop INTEGER NOT NULL DEFAULT 0,
    UNIQUE (owner_key, id)
);
CREATE INDEX IF NOT EXISTS inbox_open ON inbox (status, session, arrival);
CREATE TABLE IF NOT EXISTS asks (
    -- The question record's id in the session log, which is the truth
    id TEXT PRIMARY KEY,
    session TEXT NOT NULL REFERENCES sessions(id),
    call TEXT NOT NULL,
    -- The inbox id, caller scope, and starting pins of the turn that parked
    turn TEXT NOT NULL,
    turn_owner TEXT NOT NULL DEFAULT '',
    turn_pins TEXT,
    tool TEXT NOT NULL,
    command TEXT NOT NULL,
    -- The rule's words with the reason, as the models read them
    why TEXT NOT NULL,
    -- Its parts: the reason the user reads ('' for none), and what the ask
    -- is about where the rule says it
    reason TEXT NOT NULL DEFAULT '',
    about TEXT,
    -- open, approved, cancelled
    status TEXT NOT NULL,
    created_at REAL NOT NULL,
    closed_at REAL,
    -- The reply's inbox id and source
    reply TEXT,
    source TEXT,
    -- Its answers with the words the box shows for each, as JSON (an
    -- object, in order): what apps draw
    choice_labels TEXT,
    kind TEXT DEFAULT 'permission',
    storage_notice TEXT,
    requires_user INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS asks_open ON asks (session, status);
CREATE TABLE IF NOT EXISTS turn_receipts (
    id TEXT NOT NULL,
    session TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    PRIMARY KEY (session, id)
);
CREATE TABLE IF NOT EXISTS message_replies (
    -- A message that changes something, by (owner_key, id): run once,
    -- its reply kept for the same caller and id sent again (server/idempotency.py)
    owner_key TEXT NOT NULL DEFAULT '',
    id TEXT NOT NULL,
    message TEXT NOT NULL,
    -- A hash of the request less its protocol and token: the same id with
    -- another request is refused
    request_hash TEXT NOT NULL,
    -- running, done, or cut_off (a stop came before its reply)
    state TEXT NOT NULL,
    -- The reply, as JSON, once done
    reply TEXT,
    created_at REAL NOT NULL,
    PRIMARY KEY (owner_key, id)
);
CREATE INDEX IF NOT EXISTS message_replies_age ON message_replies (created_at);
"""
FOLLOW_UP = "json_extract(payload, '$.follow_up') IS NOT NULL"
# The stops not yet done sent to a turn: (session, the turn's message's
# arrival, its id twice, and its owner_key twice); a stop names its turn,
# or else is the next one's
STOP_OF_TURN = (
    "session = ? AND kind = 'stop' AND status != 'done' AND arrival > ? AND "
    "COALESCE(json_extract(payload, '$.turn'), ?) = ? AND "
    "COALESCE(json_extract(payload, '$.turn_owner'), ?) = ?"
)


def stops_done(db, session, arrival):
    """Inside a transaction: the stops sent to the turn of the message that
    arrived at `arrival` are done with it."""
    row = db.execute("SELECT id, owner_key FROM inbox WHERE arrival = ?", (arrival,)).fetchone()
    if row is not None:
        db.execute(
            f"UPDATE inbox SET status = 'done' WHERE {STOP_OF_TURN}",
            (session, arrival, row[0], row[0], row[1], row[1]),
        )


class ReplyUnavailable(ValueError):
    """Another submission or completion claimed the addressed question."""


class UnknownSession(Exception):
    pass


def install_change_triggers(db):
    """Record every session id touched inside a write transaction via TEMP
    triggers; rolled back automatically across savepoint rollbacks."""
    db.execute(
        "CREATE TEMP TABLE IF NOT EXISTS _touched_sessions (id TEXT PRIMARY KEY)"
    )
    # Waking a listener on a new message leaves the session summary untouched.
    db.execute("CREATE TEMP TABLE IF NOT EXISTS _new_messages (id TEXT PRIMARY KEY)")
    db.execute(
        "CREATE TEMP TRIGGER IF NOT EXISTS _inbox_insert AFTER INSERT ON inbox "
        "WHEN NEW.status='queued' BEGIN "
        "INSERT OR IGNORE INTO _new_messages VALUES (NEW.session); END"
    )
    tables = [
        row[0] for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name NOT LIKE 'sqlite_%'"
        )
    ]
    for table in tables:
        if table in ("inbox", "message_replies"):
            continue
        cols = {row[1] for row in db.execute(f'PRAGMA table_info("{table}")')}
        col = ("id" if table == "sessions"
               else "session" if "session" in cols else None)
        if col is None:
            continue
        db.execute(
            f'CREATE TEMP TRIGGER IF NOT EXISTS "_touch_{table}_ins" '
            f'AFTER INSERT ON "{table}" BEGIN '
            f'INSERT OR IGNORE INTO _touched_sessions (id) VALUES (NEW."{col}"); '
            f'END'
        )
        db.execute(
            f'CREATE TEMP TRIGGER IF NOT EXISTS "_touch_{table}_upd" '
            f'AFTER UPDATE ON "{table}" BEGIN '
            f'INSERT OR IGNORE INTO _touched_sessions (id) VALUES (OLD."{col}"); '
            f'INSERT OR IGNORE INTO _touched_sessions (id) VALUES (NEW."{col}"); '
            f'END'
        )
        db.execute(
            f'CREATE TEMP TRIGGER IF NOT EXISTS "_touch_{table}_del" '
            f'AFTER DELETE ON "{table}" BEGIN '
            f'INSERT OR IGNORE INTO _touched_sessions (id) VALUES (OLD."{col}"); '
            f'END'
        )


class Write:
    """One change waiting for the database's writer: a function of the write
    connection, then its result or its error once the commit is done."""

    __slots__ = ("change", "done", "result", "error")

    def __init__(self, change):
        self.change = change
        self.done = threading.Event()
        self.result = None
        self.error = None

    def answer(self):
        """Its result, once committed; its error raised in the caller."""
        self.done.wait()
        if self.error is not None:
            raise self.error
        return self.result


# What tells the writer to stop, in its queue after what is waiting
STOP = object()
DEADLINE_CHANGED = object()


class Writer:
    """The database's one write connection and the thread that owns it: it
    takes the changes waiting in its queue, up to BATCH_MOST, and commits
    them in one transaction, each in a savepoint of its own."""

    def __init__(self, db, changed, next_timeout):
        """Report commits and service the nearest observation deadline between batches."""
        self.db = db
        self.changed = changed
        self.next_timeout = next_timeout
        self.queue = queue.Queue(QUEUE_MOST)
        self.thread = threading.Thread(target=self.run, name="database-writer",
                                       daemon=True)
        self.thread.start()

    def put(self, write):
        self.queue.put(write)

    def on_its_thread(self):
        return threading.current_thread() is self.thread

    def run(self):
        while True:
            try:
                first = self.queue.get(timeout=self.next_timeout())
            except queue.Empty:
                continue
            if first is DEADLINE_CHANGED:
                continue
            if first is STOP:
                break
            batch, stop = [first], False
            while len(batch) < BATCH_MOST:
                try:
                    write = self.queue.get_nowait()
                except queue.Empty:
                    break
                if write is STOP:
                    stop = True
                    break
                if write is not DEADLINE_CHANGED:
                    batch.append(write)
            self.commit(batch)
            if stop:
                break
        self.db.close()

    def take_batch(self, batch):
        """Run each change in its savepoint, in one transaction left open:
        True if it may be committed, False once SQLite gave the transaction
        up (each write then has its error)."""
        db = self.db
        db.execute("BEGIN IMMEDIATE")
        for write in batch:
            db.execute("SAVEPOINT one_write")
            try:
                write.result = write.change(db)
            except BaseException as error:
                write.error = error
                if not db.in_transaction:
                    # SQLite undid the whole transaction (a full disk):
                    # nothing of the batch stays
                    for other in batch:
                        other.error = other.error or error
                        other.result = None
                    return False
                db.execute("ROLLBACK TO one_write")
            db.execute("RELEASE one_write")
        return True

    def commit(self, batch):
        db = self.db
        touched = frozenset()
        arrivals = frozenset()
        try:
            if self.take_batch(batch):
                arrivals = frozenset(row[0] for row in db.execute("SELECT id FROM _new_messages"))
                if arrivals:
                    db.execute("DELETE FROM _new_messages")
                touched = frozenset(
                    row[0] for row in db.execute(
                        "SELECT id FROM _touched_sessions WHERE id IS NOT NULL"
                    )
                )
                if touched:
                    db.execute(
                        "UPDATE sessions SET summary_revision = summary_revision + 1 "
                        "WHERE id IN (SELECT id FROM _touched_sessions)"
                    )
                    db.execute("DELETE FROM _touched_sessions")
                db.execute("COMMIT")
        except BaseException as error:
            if db.in_transaction:
                db.execute("ROLLBACK")
            touched = frozenset()
            for write in batch:
                write.error = write.error or error
                write.result = None
        if any(write.error is None for write in batch):
            # Told before the callers go on, as a change's caller would
            try:
                self.changed(touched, arrivals - touched)
            except Exception:
                # The change is committed; a listener's failure is the
                # listener's, not the callers'
                traceback.print_exc()
        for write in batch:
            write.done.set()

    def stop(self):
        if self.thread.is_alive():
            self.queue.put(STOP)
            if not self.on_its_thread():
                self.thread.join()


def connect(path):
    db = sqlite3.connect(path, check_same_thread=False, isolation_level=None,
                         timeout=BUSY_SECONDS)
    try:
        db.row_factory = sqlite3.Row
        # The log syncs state boundaries. SQLite syncs the WAL at checkpoint.
        db.execute("PRAGMA synchronous = NORMAL")
    except BaseException:
        with suppress(sqlite3.Error):
            db.close()
        raise
    return db


class Store:
    def __init__(self, path, schemas=(), *, turn_only_sources=(), prepared_home=None):
        """Check the existing home and database before acquiring a writable handle."""
        if prepared_home is not None:
            if prepared_home.db != path:
                raise ValueError("The admitted home belongs to a different database.")
            # No second journal scan under the startup lock. Check the actual
            # database again at the point of opening it for writes.
            paths.check_database(path, FILE_FORMAT)
        elif path.parent.name == "state":
            if path.name != "state.sqlite":
                paths.check_database(path, FILE_FORMAT)
            paths.prepare_home(path.parent.parent)
        else:
            paths.check_database(path, FILE_FORMAT)
            if path.parent == paths.home() or paths.format_file(path.parent).exists():
                paths.prepare_home(path.parent)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.turn_only_sources = tuple(turn_only_sources)
        db = connect(path)
        try:
            db.execute("PRAGMA journal_mode = WAL")
            db.execute("PRAGMA foreign_keys = ON")
            db.executescript(SCHEMA)
            for schema in schemas:
                db.executescript(schema)
            db.execute(f"PRAGMA user_version = {FILE_FORMAT}")
        except BaseException:
            db.close()
            raise
        install_change_triggers(db)
        self.on_change = None
        self.on_inbox = None
        # The writer reaches the store weakly, so a store let go of stops
        # its thread
        mine = weakref.ref(self)

        def changed(touched, arrivals):
            store = mine()
            if store is not None and store.on_change is not None:
                store.on_change(touched)
            if arrivals and store is not None and store.on_inbox is not None:
                store.on_inbox(arrivals)

        self.deadline_lock = threading.Lock()
        self.alarm = None

        def next_timeout():
            store = mine()
            if store is not None:
                return store._next_timeout()

        self.writer = Writer(db, changed, next_timeout)
        # The read connections, opened as they are first needed, up to
        # READERS_MOST; a reader waits for one only when all are in use
        self.readers = deque()
        self.readers_opened = 0
        self.readers_ready = threading.Condition()
        self.readers_closed = False
        self._close_connections = weakref.finalize(
            self, close_all, self.writer, self.readers, self.readers_ready,
        )

    @property
    def db(self):
        """The write connection, for a look from the writer's own thread
        (and tools that read a store at rest)."""
        return self.writer.db

    def write(self, change):
        """`change(db)` run by the database's writer inside a transaction,
        in a savepoint of its own; its result once committed, or its error
        raised here (the change undone). From inside a change, it runs at
        once, in the same transaction."""
        if self.writer.on_its_thread():
            return change(self.writer.db)
        write = Write(change)
        self.writer.put(write)
        return write.answer()

    def wake_at(self, deadline, notify=None):
        """Replace the next observation deadline. Like on_change, notify only signals work."""
        alarm = (deadline, notify) if deadline is not None else None
        with self.deadline_lock:
            if alarm == self.alarm:
                return
            self.alarm = alarm
        # A full queue already wakes the writer. It checks deadlines even under load.
        with suppress(queue.Full):
            self.writer.queue.put_nowait(DEADLINE_CHANGED)

    def _next_timeout(self):
        with self.deadline_lock:
            if self.alarm is None:
                return None
            deadline, notify = self.alarm
            remaining = deadline - time.time()
            if remaining > 0:
                return remaining
            self.alarm = None
        try:
            notify()
        except Exception:
            traceback.print_exc()
        return None

    def _borrow_reader(self):
        with self.readers_ready:
            while (not self.readers_closed and not self.readers
                   and self.readers_opened >= READERS_MOST):
                self.readers_ready.wait()
            if self.readers_closed:
                raise RuntimeError("The store is closed")
            if self.readers:
                return self.readers.pop()
            self.readers_opened += 1
        db = None
        try:
            db = connect(self.path)
            db.execute("PRAGMA query_only = ON")
        except BaseException:
            try:
                if db is not None:
                    with suppress(sqlite3.Error):
                        db.close()
            finally:
                with self.readers_ready:
                    self.readers_opened -= 1
                    self.readers_ready.notify()
            raise
        return db

    def _return_reader(self, db):
        with self.readers_ready:
            if not self.readers_closed:
                self.readers.append(db)
                self.readers_ready.notify()
                return
            self.readers_opened -= 1
        db.close()

    def read(self, query):
        """Run a query in one committed WAL snapshot, or in the writer's own transaction."""
        if self.writer.on_its_thread():
            return query(self.writer.db)
        db = self._borrow_reader()
        try:
            db.execute("BEGIN")
            try:
                return query(db)
            finally:
                db.rollback()
        finally:
            self._return_reader(db)

    def query(self, sql, *args):
        if self.writer.on_its_thread():
            # Inside a change: what the transaction sees so far
            return [dict(row) for row in self.writer.db.execute(sql, args)]
        db = self._borrow_reader()
        try:
            return [dict(row) for row in db.execute(sql, args)]
        finally:
            self._return_reader(db)

    def close(self):
        """Commit what waits, stop the writer, close every connection."""
        with self.readers_ready:
            if self.readers_closed:
                return
            self.readers_closed = True
            self.readers_opened -= len(self.readers)
            self.readers_ready.notify_all()
        self._close_connections()

    def inbox_row(self, msg_id, *, owner_key=""):
        """Look up an inbox row scoped to `(owner_key, msg_id)`."""
        rows = self.query(
            "SELECT * FROM inbox WHERE id = ? AND owner_key = ?", msg_id, owner_key,
        )
        if rows:
            return rows[0]
        if owner_key:
            bare = self.query(
                "SELECT * FROM inbox WHERE id = ? AND owner_key = ''", msg_id,
            )
            if bare:
                try:
                    raw_hash = json.loads(bare[0]["payload"]).get("request_hash")
                except ValueError:
                    raw_hash = None
                if isinstance(raw_hash, str) and not raw_hash.startswith("v3:"):
                    return bare[0]
        return None

    def admit(self, msg_id, session, kind, source, payload, new_session=None,
              claims=(), *, owner_key=""):
        """Put a message in the inbox. Returns (admitted, session id).

        `new_session`: the row of a session this message starts (title, source,
        model, mode, workspace, and a switch its first turn takes), created in
        the same transaction; a session id already taken raises
        sqlite3.IntegrityError, and nothing is written. A message whose id is
        already in the inbox for this `owner_key` isn't admitted again; its
        session is returned.
        `claims`: transactional callbacks `(db, session, payload)` run in the
        same transaction before the inbox row is inserted.
        """
        now = time.time()

        def change(db):
            seen = db.execute(
                "SELECT session FROM inbox WHERE id = ? AND owner_key = ?",
                (msg_id, owner_key),
            ).fetchone()
            if seen:
                return False, seen["session"]
            if owner_key:
                bare = db.execute(
                    "SELECT session, payload FROM inbox WHERE id = ? AND owner_key = ''",
                    (msg_id,),
                ).fetchone()
                if bare is not None:
                    try:
                        raw_hash = json.loads(bare["payload"]).get("request_hash")
                    except ValueError:
                        raw_hash = None
                    if isinstance(raw_hash, str) and not raw_hash.startswith("v3:"):
                        return False, bare["session"]
            if db.execute(
                "SELECT 1 FROM message_replies WHERE owner_key = ? AND id = ?",
                (owner_key, msg_id),
            ).fetchone():
                raise ValueError("message id already used")
            if new_session:
                commissioned = new_session.get("commissioned_by")
                if isinstance(commissioned, attribution.Actor):
                    commissioned = json.dumps(commissioned.to_dict())
                elif isinstance(commissioned, dict):
                    commissioned = json.dumps(commissioned)
                pins_data = new_session.get("pins")
                if isinstance(pins_data, dict):
                    pins_data = json.dumps(pins_data)
                forked_data = new_session.get("forked_from")
                if isinstance(forked_data, dict):
                    forked_data = json.dumps(forked_data)
                db.execute(
                    "INSERT INTO sessions (id, title, source, model, mode, network, "
                    "workspace, confinement, switch, parent, forked_from, started_by, "
                    "seen_seq, commissioned_by, pins, state, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'idle', ?, ?)",
                    (
                        session,
                        new_session["title"],
                        new_session["source"],
                        new_session["model"],
                        new_session["mode"],
                        new_session["network"],
                        new_session.get("workspace") or paths.default_workspace(),
                        new_session.get("confinement"),
                        new_session.get("switch"),
                        new_session.get("parent"),
                        forked_data,
                        new_session.get("started_by"),
                        new_session.get("seen_seq", 0),
                        commissioned,
                        pins_data,
                        new_session.get("created_at", now),
                        now,
                    ),
                )
            elif not db.execute(
                "SELECT 1 FROM sessions WHERE id = ?", (session,)
            ).fetchone():
                raise UnknownSession(session)
            target = payload.get("reply_to")
            if target is not None:
                open_ask = db.execute(
                    "SELECT 1 FROM asks WHERE session = ? AND id = ? "
                    "AND status = 'open'", (session, target),
                ).fetchone()
                waiting = db.execute(
                    "SELECT 1 FROM inbox WHERE session = ? AND status = 'queued' "
                    "AND json_extract(payload, '$.reply_to') = ? LIMIT 1",
                    (session, target),
                ).fetchone()
                if not open_ask or waiting:
                    raise ReplyUnavailable("the question already has a reply or closed")
            stored = dict(payload)
            for claim in claims:
                claim(db, session, stored)
            db.execute(
                "INSERT INTO inbox (id, owner_key, session, kind, source, payload, status, "
                "created_at) VALUES (?, ?, ?, ?, ?, ?, 'queued', ?)",
                (msg_id, owner_key, session, kind, source, json.dumps(stored), now),
            )
            return True, session

        return self.write(change)

    def begin(self, arrival, session):
        """A turn started on this message: the row delivered, the session running."""
        self._move(arrival, session, "delivered", "running")

    def finish(self, arrival, session, state, log_seq=None, *, receipt=None, receipt_writes=()):
        """Its turn ended: the row done, and the stops sent to it; the session
        idle or failed, its rows in step with the log up to `log_seq` (its
        turn_end's), when given. Commit its prepared receipt writes with it."""
        self._move(arrival, session, "done", state, log_seq,
                   receipt=receipt, receipt_writes=receipt_writes)

    def requeue(self, arrival, session):
        self._move(arrival, session, "queued", "idle")

    def resume(self, arrival, session, counted=True):
        """Count the try and queue it atomically, even if boot then cuts off.
        `counted` False: a clean stop's turn, whose mark the resume clears."""

        def change(db):
            db.execute(
                "UPDATE inbox SET resume_count = resume_count + ?, clean_stop = 0, "
                "status = 'queued', payload = json_set(payload, '$.resuming', 1) "
                "WHERE arrival = ?", (int(counted), arrival),
            )
            db.execute(
                "UPDATE sessions SET state = 'idle', updated_at = ? WHERE id = ?",
                (time.time(), session),
            )

        self.write(change)

    def _move(self, arrival, session, status, state, log_seq=None, *, receipt=None, receipt_writes=()):
        def change(db):
            db.execute(
                "UPDATE inbox SET status = ? WHERE arrival = ?", (status, arrival)
            )
            if status == "done":
                stops_done(db, session, arrival)
            db.execute(
                "UPDATE sessions SET state = ?, updated_at = ?, "
                "log_seq = COALESCE(?, log_seq) WHERE id = ?",
                (state, time.time(), log_seq, session),
            )
            apply_writes = True
            if receipt is not None:
                inserted = db.execute(
                    "INSERT OR IGNORE INTO turn_receipts (id, session) VALUES (?, ?)",
                    (receipt.entry.id, session),
                )
                apply_writes = bool(inserted.rowcount)
            if apply_writes:
                for write in receipt_writes:
                    write(db)

        self.write(change)

    # A notice starts a turn only while its session isn't parked on an ask (a
    # notice is never the reply)
    STARTS = (
        "status = 'queued' AND kind != 'stop' AND "
        "(json_extract(payload, '$.reply_to') IS NOT NULL OR "
        "(SELECT state != 'waiting' FROM sessions WHERE sessions.id = inbox.session))"
    )

    def next_queued(self, session):
        rows = self.query(
            f"SELECT * FROM inbox WHERE session = ? AND {self.STARTS} "
            "ORDER BY arrival LIMIT 1",
            session,
        )
        return rows[0] if rows else None

    def has_queued(self, session, *, db=None):
        """Whether the session has a message that can start a turn."""
        sql = f"SELECT 1 FROM inbox WHERE session = ? AND {self.STARTS} LIMIT 1"
        if db is not None:
            return db.execute(sql, (session,)).fetchone() is not None
        return bool(self.query(sql, session))

    def has_queued_input(self, session):
        """Whether any unlogged non-stop inbox message is queued for `session`."""
        return bool(self.query(
            "SELECT 1 FROM inbox WHERE session = ? AND status = 'queued' "
            "AND kind != 'stop' LIMIT 1",
            session,
        ))

    def has_queued_turn_after(self, session, inbox=None, *, db=None):
        """Whether another non-stop, non-reply queued message will start a turn after `inbox`."""
        sql = (
            "SELECT 1 FROM inbox "
            "WHERE session = ? AND status = 'queued' AND kind != 'stop' "
            "AND json_extract(payload, '$.reply_to') IS NULL "
            "AND (? IS NULL OR id != ?) "
            "LIMIT 1"
        )
        args = (session, inbox, inbox)
        if db is not None:
            return db.execute(sql, args).fetchone() is not None
        return bool(self.query(sql, *args))

    def waiting_sessions(self):
        """Sessions with messages that can start a turn, the longest waiting
        first."""
        rows = self.query(
            f"SELECT session FROM inbox WHERE {self.STARTS} "
            "GROUP BY session ORDER BY MIN(arrival)",
        )
        return [row["session"] for row in rows]

    def steers(self, session, after, notices_only=False):
        """Messages and notices that can join a running turn. `notices_only`:
        once the turn is stopped, its untaken messages go back to their sender."""
        user = "0" if notices_only else (
            f"(kind = 'user' AND NOT {FOLLOW_UP} AND "
            "json_extract(payload, '$.reply_to') IS NULL)")
        notice = "kind NOT IN ('user', 'stop')"
        if self.turn_only_sources:
            slots = ", ".join("?" for _ in self.turn_only_sources)
            notice += f" AND kind NOT IN ({slots})"
        rows = self.query(
            "SELECT * FROM inbox WHERE session = ? AND status = 'queued' AND "
            f"(({user} AND arrival > ?) OR ({notice})) ORDER BY arrival",
            session, after, *self.turn_only_sources,
        )
        found = []
        for row in rows:
            payload = json.loads(row["payload"])
            steer = {"text": payload["text"], "inbox": row["id"],
                     "source": row["source"], "arrival": row["arrival"]}
            # What it carries beside its text (a notice's sender's record,
            # its summary: jobs/store.py)
            for name in attribution.MESSAGE_FIELDS:
                if payload.get(name) is not None:
                    steer[name] = payload[name]
            if payload.get("completed_session"):
                steer["completed_session"] = payload["completed_session"]
            if payload.get("entries"):
                steer["entries"] = payload["entries"]
            if isinstance(payload.get("ceiling"), dict):
                steer["ceiling"] = payload["ceiling"]
            if isinstance(payload.get("require_registration_id"), str):
                steer["require_registration_id"] = payload["require_registration_id"]
            found.append(steer)
        return found

    def deliveries(self, session, ids, *, owner_key=None):
        if owner_key is not None:
            rows = self.query(
                "SELECT id, CASE WHEN json_extract(payload, '$.withdrawn') THEN "
                "'withdrawn' ELSE status END AS delivery FROM inbox WHERE session = ? "
                "AND owner_key = ? AND id IN (SELECT value FROM json_each(?))",
                session, owner_key, json.dumps(ids),
            )
            found = {r["id"]: r["delivery"] for r in rows}
            return found
        rows = self.query(
            "SELECT id, CASE WHEN json_extract(payload, '$.withdrawn') THEN "
            "'withdrawn' ELSE status END AS delivery FROM inbox WHERE session = ? "
            "AND id IN (SELECT value FROM json_each(?))", session, json.dumps(ids),
        )
        return {r["id"]: r["delivery"] for r in rows}

    @staticmethod
    def withdraw_queued(db, session, after, before):
        rows = db.execute(
            "SELECT * FROM inbox WHERE session = ? AND status = 'queued' AND "
            "kind = 'user' AND arrival > ? AND arrival < ? ORDER BY arrival",
            (session, after, before),
        ).fetchall()
        db.executemany(
            "UPDATE inbox SET status = 'done', "
            "payload = json_set(payload, '$.withdrawn', 1) WHERE arrival = ?",
            [(row["arrival"],) for row in rows],
        )
        result = []
        for row in rows:
            payload = json.loads(row["payload"])
            item = {
                "id": row["id"], "text": payload["text"], "source": row["source"],
                "follow_up": bool(payload.get("follow_up")),
            }
            if payload.get("attachments"):
                item["attachments"] = payload["attachments"]
            result.append(item)
        return result

    def withdraw_messages(self, session, after, before):
        """Finish withdrawal for a stop recovered from an older inbox."""
        return self.write(lambda db: self.withdraw_queued(db, session, after, before))

    def admit_stop(self, msg_id, session, source, row, *, actor=None,
                   decline_ask=None, fingerprint=None, legacy_fingerprint=None,
                   owner_key="", extra_writes=()):
        """Commit the stop and withdraw its pending steers and follow-ups together."""
        payload = {
            "turn": row["id"],
            "turn_owner": row.get("owner_key", ""),
            "admitted": True,
        }
        if actor is not None:
            payload["actor"] = actor
        if decline_ask is not None:
            payload["decline_ask"] = decline_ask
        if fingerprint is not None:
            payload["fingerprint"] = fingerprint

        def change(db):
            prior = db.execute(
                "SELECT session, kind, payload FROM inbox WHERE id = ? AND owner_key = ?",
                (msg_id, owner_key),
            ).fetchone()
            if prior is not None:
                if prior["session"] != session or prior["kind"] != "stop":
                    raise ValueError("message id already used")
                if fingerprint is not None:
                    prior_payload = json.loads(prior["payload"])
                    prior_fp = prior_payload.get("fingerprint")
                    if prior_fp is not None and prior_fp not in (fingerprint, legacy_fingerprint):
                        raise ValueError("message id already used")
                return []
            if db.execute(
                "SELECT 1 FROM message_replies WHERE owner_key = ? AND id = ?",
                (owner_key, msg_id),
            ).fetchone():
                raise ValueError("message id already used")
            receipt = db.execute(
                "INSERT INTO inbox (id, owner_key, session, kind, source, payload, status, "
                "created_at) VALUES (?, ?, ?, 'stop', ?, ?, 'queued', ?)",
                (msg_id, owner_key, session, source, json.dumps(payload), time.time()),
            )
            withdrawn = self.withdraw_queued(db, session, row["arrival"], receipt.lastrowid)
            db.execute(
                "UPDATE inbox SET payload = json_set(payload, '$.withdrawn', json(?)) "
                "WHERE arrival = ?",
                (json.dumps(withdrawn), receipt.lastrowid),
            )
            for write_fn in extra_writes:
                write_fn(db, session)
            return withdrawn

        return self.write(change)

    def record_root_stop(self, msg_id, session, source, *, actor=None,
                         fingerprint=None, legacy_fingerprint=None, owner_key="",
                         withdraw_queued=False, extra_writes=()):
        """Validate conflict, optionally withdraw queued turns, and persist root stop atomically."""
        payload = {}
        if actor is not None:
            payload["actor"] = actor
        if fingerprint is not None:
            payload["fingerprint"] = fingerprint

        def change(db):
            prior = db.execute(
                "SELECT session, kind, payload FROM inbox WHERE id = ? AND owner_key = ?",
                (msg_id, owner_key),
            ).fetchone()
            if prior is not None:
                if prior["session"] != session or prior["kind"] != "stop":
                    raise ValueError("message id already used")
                if fingerprint is not None:
                    prior_payload = json.loads(prior["payload"])
                    prior_fp = prior_payload.get("fingerprint")
                    if prior_fp is not None and prior_fp not in (fingerprint, legacy_fingerprint):
                        raise ValueError("message id already used")
                return False, []
            if db.execute(
                "SELECT 1 FROM message_replies WHERE owner_key = ? AND id = ?",
                (owner_key, msg_id),
            ).fetchone():
                raise ValueError("message id already used")
            withdrawn = []
            if withdraw_queued:
                # Withdraw all queued user turns as wire message objects matching withdraw_queued().
                withdrawn = self.withdraw_queued(db, session, -1, 1 << 62)
                # Also withdraw any other non-stop queued inbox rows cleanly.
                other_rows = db.execute(
                    "SELECT arrival, id FROM inbox "
                    "WHERE session = ? AND status = 'queued' AND kind != 'stop' "
                    "ORDER BY arrival",
                    (session,),
                ).fetchall()
                if other_rows:
                    db.executemany(
                        "UPDATE inbox SET status = 'done', "
                        "payload = json_set(payload, '$.withdrawn', 1) "
                        "WHERE arrival = ?",
                        [(r["arrival"],) for r in other_rows],
                    )
            if withdrawn:
                payload["withdrawn"] = withdrawn
            db.execute(
                "INSERT INTO inbox (id, owner_key, session, kind, source, payload, status, "
                "created_at) VALUES (?, ?, ?, 'stop', ?, ?, 'done', ?)",
                (msg_id, owner_key, session, source, json.dumps(payload), time.time()),
            )
            for write_fn in extra_writes:
                write_fn(db, session)
            return True, withdrawn

        return self.write(change)

    def record_stop(self, msg_id, session, source, *, actor=None, turn=None,
                    turn_owner=None, decline_ask=None, fingerprint=None,
                    legacy_fingerprint=None, result=None, owner_key=""):
        """Persist a durable stop receipt when no active root turn takes it."""
        payload = {}
        if turn is not None:
            payload["turn"] = turn
        if turn_owner is not None:
            payload["turn_owner"] = turn_owner
        if actor is not None:
            payload["actor"] = actor
        if decline_ask is not None:
            payload["decline_ask"] = decline_ask
        if fingerprint is not None:
            payload["fingerprint"] = fingerprint
        if result is not None:
            payload["result"] = result

        def change(db):
            prior = db.execute(
                "SELECT session, kind, payload FROM inbox WHERE id = ? AND owner_key = ?",
                (msg_id, owner_key),
            ).fetchone()
            if prior is not None:
                if prior["session"] != session or prior["kind"] != "stop":
                    raise ValueError("message id already used")
                if fingerprint is not None:
                    prior_payload = json.loads(prior["payload"])
                    prior_fp = prior_payload.get("fingerprint")
                    if prior_fp is not None and prior_fp not in (fingerprint, legacy_fingerprint):
                        raise ValueError("message id already used")
                return False
            if db.execute(
                "SELECT 1 FROM message_replies WHERE owner_key = ? AND id = ?",
                (owner_key, msg_id),
            ).fetchone():
                raise ValueError("message id already used")
            db.execute(
                "INSERT INTO inbox (id, owner_key, session, kind, source, payload, status, "
                "created_at) VALUES (?, ?, ?, 'stop', ?, ?, 'done', ?)",
                (msg_id, owner_key, session, source, json.dumps(payload), time.time()),
            )
            return True

        return self.write(change)

    def withdraw_and_record_stop(
        self, msg_id, session, source, arrival, *,
        actor=None, turn=None, turn_owner=None, decline_ask=None,
        fingerprint=None, legacy_fingerprint=None, owner_key="",
    ):
        """Withdraw a queued targeted turn and commit its stop receipt atomically."""
        base_payload = {}
        if turn is not None:
            base_payload["turn"] = turn
        if turn_owner is not None:
            base_payload["turn_owner"] = turn_owner
        if actor is not None:
            base_payload["actor"] = actor
        if decline_ask is not None:
            base_payload["decline_ask"] = decline_ask
        if fingerprint is not None:
            base_payload["fingerprint"] = fingerprint

        def change(db):
            prior = db.execute(
                "SELECT session, kind, payload FROM inbox WHERE id = ? AND owner_key = ?",
                (msg_id, owner_key),
            ).fetchone()
            if prior is not None:
                if prior["session"] != session or prior["kind"] != "stop":
                    raise ValueError("message id already used")
                prior_payload = json.loads(prior["payload"])
                prior_fp = prior_payload.get("fingerprint")
                if (
                    fingerprint is not None
                    and prior_fp is not None
                    and prior_fp not in (fingerprint, legacy_fingerprint)
                ):
                    raise ValueError("message id already used")
                saved = prior_payload.get("result")
                if isinstance(saved, dict):
                    return list(saved.get("withdrawn") or ()), saved
                return list(prior_payload.get("withdrawn") or ()), None
            if db.execute(
                "SELECT 1 FROM message_replies WHERE owner_key = ? AND id = ?",
                (owner_key, msg_id),
            ).fetchone():
                raise ValueError("message id already used")
            withdrawn = self.withdraw_queued(db, session, arrival - 1, arrival + 1)
            result = {
                "stopped": bool(withdrawn),
                "withdrawn": withdrawn,
                "stopped_descendants": [],
                "settled": True,
            }
            payload = {**base_payload, "withdrawn": withdrawn, "result": result}
            db.execute(
                "INSERT INTO inbox (id, owner_key, session, kind, source, payload, status, "
                "created_at) VALUES (?, ?, ?, 'stop', ?, ?, 'done', ?)",
                (msg_id, owner_key, session, source, json.dumps(payload), time.time()),
            )
            return withdrawn, result

        return self.write(change)

    def save_stop_result(self, msg_id, result, *, owner_key=None):
        """Store the finalized stop result dict in the stop row's payload JSON."""
        if owner_key is not None:
            self.write(lambda db: db.execute(
                "UPDATE inbox SET payload = json_set(payload, '$.result', json(?)) "
                "WHERE id = ? AND owner_key = ? AND kind = 'stop'",
                (json.dumps(result), msg_id, owner_key),
            ))
            return
        self.write(lambda db: db.execute(
            "UPDATE inbox SET payload = json_set(payload, '$.result', json(?)) "
            "WHERE id = ? AND kind = 'stop'",
            (json.dumps(result), msg_id),
        ))

    def mark_steer_done(self, msg_id, *, owner_key=None, arrival=None, session=None):
        """A steer is in the log; don't release the turn's claim."""
        if arrival is not None:
            self.write(lambda db: db.execute(
                "UPDATE inbox SET status = 'done' WHERE arrival = ?", (arrival,),
            ))
            return
        if owner_key is not None:
            self.write(lambda db: db.execute(
                "UPDATE inbox SET status = 'done' WHERE id = ? AND owner_key = ?",
                (msg_id, owner_key),
            ))
            return
        if session is not None:
            self.write(lambda db: db.execute(
                "UPDATE inbox SET status = 'done' WHERE id = ? AND session = ?",
                (msg_id, session),
            ))
            return
        self.write(lambda db: db.execute(
            "UPDATE inbox SET status = 'done' WHERE id = ?", (msg_id,)))

    def stops(self, session, row):
        rows = self.query(
            "SELECT * FROM inbox WHERE session = ? AND arrival > ? "
            "AND kind = 'stop' AND status != 'done' ORDER BY arrival",
            session, row["arrival"],
        )
        row_owner = row.get("owner_key", "")
        matched = []
        for candidate in rows:
            payload = json.loads(candidate["payload"])
            if payload.get("turn", row["id"]) != row["id"]:
                continue
            if payload.get("turn_owner", row_owner) != row_owner:
                continue
            matched.append(candidate)
        return matched

    def park(self, session, ask, turn, turn_owner="", turn_pins=None):
        """A turn parked on `ask` (its log record): the ask open, the session
        waiting, its rows in step with the log up to the ask. Kept once: the
        boot repair may write it again."""
        created_at = datetime.fromisoformat(ask.time).timestamp()
        entry = ask.entry
        call = entries.linked_to(entry, "asks_about") or ""
        pins_json = json.dumps(turn_pins) if isinstance(turn_pins, dict) else turn_pins

        def change(db):
            db.execute(
                "INSERT OR IGNORE INTO asks (id, session, call, turn, turn_owner, turn_pins, "
                "tool, command, why, reason, about, status, created_at, choice_labels, kind, "
                "storage_notice, requires_user) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?, ?, ?, ?)",
                (entry.id, session, call, turn, turn_owner, pins_json, entry.get("tool"),
                 str(entry.get("command")), entry.get("why"), entry.get("reason"),
                 entry.get("about"), created_at, labels_of(ask),
                 entry.get("kind", "permission"), entry.get("storage_notice"),
                 attribution.requires_user(entry)),
            )
            db.execute(
                "UPDATE sessions SET state = 'waiting', updated_at = ?, "
                "log_seq = ? WHERE id = ?", (time.time(), ask.seq, session),
            )

        self.write(change)

    def close_ask(self, ask, reply, yes, source, *, arrival=None):
        """Its reply is in the log: the ask closed, the reply's row done, the
        session running again."""
        now = time.time()

        def change(db):
            db.execute(
                "UPDATE asks SET status = CASE "
                "WHEN kind IS NOT NULL AND kind != 'permission' "
                "THEN 'answered' ELSE ? END, closed_at = ?, reply = ?, source = ? "
                "WHERE id = ?",
                ("approved" if yes else "cancelled", now, reply, source, ask),
            )
            if arrival is not None:
                db.execute("UPDATE inbox SET status = 'done' WHERE arrival = ?", (arrival,))
            else:
                db.execute(
                    "UPDATE inbox SET status = 'done' WHERE id = ? "
                    "AND session = (SELECT session FROM asks WHERE id = ?)",
                    (reply, ask),
                )
            db.execute(
                "UPDATE sessions SET state = 'running', updated_at = ? WHERE id = "
                "(SELECT session FROM asks WHERE id = ?)", (now, ask),
            )

        self.write(change)

    def mark_clean_stop(self, msg_id, *, arrival=None):
        if arrival is not None:
            self.write(lambda db: db.execute(
                "UPDATE inbox SET clean_stop = 1 WHERE arrival = ?", (arrival,)))
            return
        self.write(lambda db: db.execute(
            "UPDATE inbox SET clean_stop = 1 WHERE id = ?", (msg_id,)))

    def open_asks(self):
        return self.query("SELECT * FROM asks WHERE status = 'open'")

    def open_asks_for(self, sessions):
        """Open asks belonging to the named session ids."""
        sids = list(sessions)
        if not sids:
            return []
        return self.query(
            "SELECT * FROM asks WHERE status = 'open' "
            "AND session IN (SELECT value FROM json_each(?))",
            json.dumps(sids),
        )

    def open_ask(self, session):
        """The session's ask waiting for a reply, or None."""
        rows = self.query(
            "SELECT * FROM asks WHERE session = ? AND status = 'open' "
            "ORDER BY created_at DESC LIMIT 1", session,
        )
        return rows[0] if rows else None

    def asks_for(self, session, *, turn=None):
        """All asks (open and closed) for a session or turn, newest first."""
        if turn is not None:
            return self.query(
                "SELECT * FROM asks WHERE session = ? AND turn = ? "
                "ORDER BY COALESCE(closed_at, created_at) DESC",
                session, turn,
            )
        return self.query(
            "SELECT * FROM asks WHERE session = ? "
            "ORDER BY COALESCE(closed_at, created_at) DESC",
            session,
        )

    def set_state(self, session, state):
        self.write(lambda db: db.execute(
            "UPDATE sessions SET state = ?, updated_at = ? WHERE id = ?",
            (state, time.time(), session)))

    def queue_notice(self, db, msg_id, session, source, payload):
        """Queue a notice inside a service's own change (jobs/store.py), so
        its row and its notice commit together; kept once by its id."""
        db.execute(
            "INSERT OR IGNORE INTO inbox (id, session, kind, source, payload, "
            "status, created_at) VALUES (?, ?, ?, ?, ?, 'queued', ?)",
            (msg_id, session, source, source, json.dumps(payload), time.time()),
        )

    def save_turn_end(self, db, session, turn_end, *, owner_key=None):
        """Save the end fields with a service's commit ahead of the log write."""
        recorded_at = turn_end.get("time") or datetime.now().astimezone().isoformat(timespec="seconds")
        end = {**turn_end, "time": recorded_at}
        encoded = json.dumps(entries.thaw(end))
        if owner_key is not None:
            db.execute(
                "UPDATE inbox SET payload = json_set(payload, '$.turn_end', json(?)) "
                "WHERE id = ? AND owner_key = ? AND session = ? AND status IN ('queued', 'delivered')",
                (encoded, end["inbox"], owner_key, session),
            )
            return
        updated = db.execute(
            "UPDATE inbox SET payload = json_set(payload, '$.turn_end', json(?)) "
            "WHERE id = ? AND session = ? AND status = 'delivered'",
            (encoded, end["inbox"], session),
        )
        if not updated.rowcount:
            db.execute(
                "UPDATE inbox SET payload = json_set(payload, '$.turn_end', json(?)) "
                "WHERE arrival = ("
                "SELECT arrival FROM inbox WHERE id = ? AND session = ? AND status = 'queued' "
                "ORDER BY arrival LIMIT 1)",
                (encoded, end["inbox"], session),
            )

    def withdraw(self, msg_id):
        """A notice the model no longer needs: done, if no turn took it yet."""
        self.write(lambda db: db.execute(
            "UPDATE inbox SET status = 'done' WHERE id = ? AND status = 'queued'",
            (msg_id,)))

    def rebuild(self, session, rows, records, services=(), *, receipt=None,
                receipt_writes=(), record_receipt=True):
        """The session's rows as its log says (server/rebuild.py's
        KernelRows), and each service's (`services`: their `rebuild`), in one
        transaction. `receipt_writes` run only when the receipt is applied."""

        fork = entries.thaw(records[0].entry.get("forked_from")) if records else None
        if not isinstance(fork, dict):
            fork = {}
        repair_inbox = (records[0].entry.get("repair_inbox")
                        if records and timeline.matches_repair_header(records[0], session) else None)

        def change(db):
            existing = db.execute(
                "SELECT parent, forked_from, end_seq FROM sessions WHERE id = ?", (session,),
            ).fetchone()
            applied = True
            if receipt is not None:
                if record_receipt:
                    inserted = db.execute(
                        "INSERT OR IGNORE INTO turn_receipts (id, session) VALUES (?, ?)",
                        (receipt.entry.id, session),
                    )
                    applied = bool(inserted.rowcount)
                else:
                    inbox_id = receipt.entry.get("inbox")
                    inbox_row = (
                        db.execute(
                            "SELECT status FROM inbox WHERE session = ? AND id = ?",
                            (session, inbox_id),
                        ).fetchone()
                        if inbox_id is not None else None
                    )
                    has_open_ask = (
                        db.execute(
                            "SELECT 1 FROM asks WHERE session = ? AND turn = ? AND status = 'open' LIMIT 1",
                            (session, inbox_id),
                        ).fetchone() is not None
                        if inbox_id is not None else False
                    )
                    applied = (
                        (inbox_row is not None and inbox_row["status"] != "done")
                        or (existing is not None and existing["end_seq"] < receipt.seq)
                        or has_open_ask
                    )
            merged_fork = existing["forked_from"] if existing is not None else None
            if existing is not None and fork and existing["parent"] == fork.get("session"):
                if merged_fork is None:
                    merged_fork = json.dumps(fork)
                else:
                    enriched = merge_fork_metadata(json.loads(merged_fork), fork)
                    if enriched is not None:
                        merged_fork = json.dumps(enriched)
            db.execute(
                "UPDATE sessions SET state = ?, end_seq = ?, log_seq = ?, "
                "forked_from = ? WHERE id = ?",
                (rows.state, rows.end_seq, rows.log_seq, merged_fork, session),
            )
            preserved_pins = {
                row["id"]: row["turn_pins"]
                for row in db.execute(
                    "SELECT id, turn_pins FROM asks WHERE session = ? AND turn_pins IS NOT NULL",
                    (session,),
                ).fetchall()
            }
            if repair_inbox is None:
                db.execute("DELETE FROM asks WHERE session = ?", (session,))
            else:
                # The owning ask's durable row can outlive a lost header and turn prefix.
                owner = attribution.entry_owner_key(records[0].entry.get("repair_turn_end") or {})
                db.execute("DELETE FROM asks WHERE session = ? AND (turn != ? OR turn_owner != ?)",
                           (session, repair_inbox, owner))
                if (receipt is not None and receipt.seq == 2 and receipt.entry.get("inbox") == repair_inbox
                        and attribution.entry_owner_key(receipt.entry) == owner):
                    db.execute(
                        "UPDATE asks SET status = 'cancelled', closed_at = ? "
                        "WHERE session = ? AND turn = ? AND turn_owner = ? AND status = 'open'",
                        (datetime.fromisoformat(receipt.time).timestamp(), session, repair_inbox, owner),
                    )
            db.executemany(
                "INSERT INTO asks (id, session, call, turn, turn_owner, turn_pins, tool, command, why, "
                "reason, about, status, created_at, closed_at, reply, source, "
                "choice_labels, kind, storage_notice, requires_user) "
                "VALUES (:id, :session, :call, :turn, :turn_owner, :turn_pins, :tool, :command, :why, "
                ":reason, :about, :status, :created_at, :closed_at, :reply, "
                ":source, :choice_labels, :kind, :storage_notice, :requires_user)",
                [
                    {
                        **ask,
                        "session": session,
                        "turn_owner": ask.get("turn_owner", ""),
                        "turn_pins": preserved_pins.get(ask["id"]),
                    }
                    for ask in rows.asks
                ],
            )
            turn = rows.open_turn
            if turn:
                entry = turn.entry
                source = entry.get("source") or "unknown"
                kind = source if attribution.is_notice(entry) else "user"
                payload = {"text": attribution.delivered_text(entry), "handled_as":
                           "queued" if entry.get("queued") else "started"}
                if "require_registration_id" in (entry.fields or {}):
                    payload["require_registration_id"] = entries.thaw(
                        entry.get("require_registration_id"),
                    )
                # An existing follow-up must still sort after the turn it follows.
                turn_actor = entry.get("actor")
                turn_owner = (
                    ""
                    if not isinstance(turn_actor, Mapping) or attribution.is_user_actor(turn_actor)
                    else f"{turn_actor.get('kind')}:{turn_actor.get('id')}"
                )
                existing_turn = db.execute(
                    "SELECT 1 FROM inbox WHERE id = ? AND owner_key = ? AND session = ? LIMIT 1",
                    (entry.get("inbox"), turn_owner, session),
                ).fetchone()
                if existing_turn is None:
                    db.execute(
                        "INSERT INTO inbox (arrival, id, owner_key, session, kind, source, "
                        "payload, status, created_at) VALUES "
                        "((SELECT COALESCE(MIN(arrival), 0) - 1 FROM inbox), "
                        "?, ?, ?, ?, ?, ?, 'delivered', ?) "
                        "ON CONFLICT(owner_key, id) DO NOTHING",
                        (entry.get("inbox"), turn_owner, session, kind, source, json.dumps(payload),
                         datetime.fromisoformat(turn.time).timestamp()),
                    )
            scoped_inbox = getattr(rows, "inbox_scoped", None)
            if scoped_inbox:
                for (owner_scope, id), status in scoped_inbox.items():
                    db.execute(
                        "UPDATE inbox SET status = ? WHERE id = ? AND owner_key = ? AND session = ?",
                        (status, id, owner_scope, session),
                    )
                    found = db.execute(
                        "SELECT arrival FROM inbox WHERE id = ? AND owner_key = ? AND session = ?",
                        (id, owner_scope, session),
                    ).fetchone()
                    if status == "done" and found is not None:
                        stops_done(db, session, found[0])
            else:
                for id, status in rows.inbox.items():
                    db.execute(
                        "UPDATE inbox SET status = ? WHERE id = ? AND session = ?",
                        (status, id, session),
                    )
                    found = db.execute(
                        "SELECT arrival FROM inbox WHERE id = ? AND session = ?",
                        (id, session),
                    ).fetchone()
                    if status == "done" and found is not None:
                        stops_done(db, session, found[0])
            if receipt is not None:
                self.settle_receipt(db, session, receipt)
            for rebuild in services:
                rebuild(db, session, records)
            if applied:
                for write in receipt_writes:
                    write(db)
            return applied

        return self.write(change)

    @staticmethod
    def settle_receipt(db, session, receipt):
        """End the owning ask and retire submissions still waiting to answer it."""
        inbox = receipt.entry.get("inbox")
        db.execute(
            "UPDATE inbox SET status = 'done' WHERE session = ? AND status != 'done' "
            "AND json_extract(payload, '$.reply_to') IN "
            "(SELECT id FROM asks WHERE session = ? AND turn = ? AND status != 'open')",
            (session, session, inbox),
        )

    def unfinished_rows(self):
        """Rows not done, oldest first: what the boot repair looks at."""
        return self.query("SELECT * FROM inbox WHERE status != 'done' ORDER BY arrival")

    def rows(self, session):
        return self.query(
            "SELECT * FROM inbox WHERE session = ? ORDER BY arrival", session
        )

    def session(self, session):
        rows = self.query("SELECT * FROM sessions WHERE id = ?", session)
        return rows[0] if rows else None

    def session_ids(self):
        """Every session's id."""
        return {row["id"] for row in self.query("SELECT id FROM sessions")}

    def sessions(self):
        """Every session, the most recently active first."""
        return self.query(
            "SELECT * FROM sessions ORDER BY updated_at DESC, created_at DESC"
        )

    def sessions_by_ids(self, sessions):
        """Session rows for the named ids."""
        sids = list(sessions)
        if not sids:
            return []
        return self.query(
            "SELECT * FROM sessions WHERE id IN (SELECT value FROM json_each(?))",
            json.dumps(sids),
        )

    # Each message that changes something, run once by (owner_key, id)
    # (server/idempotency.py)

    def message_reply(self, msg_id, *, owner_key=None):
        """The (owner_key, id) row in message_replies (or by id when owner_key is None)."""
        if owner_key is None:
            rows = self.query(
                "SELECT * FROM message_replies WHERE id = ?",
                msg_id,
            )
            return rows[0] if rows else None
        rows = self.query(
            "SELECT * FROM message_replies WHERE owner_key = ? AND id = ?",
            owner_key, msg_id,
        )
        return rows[0] if rows else None

    def claim_reply(self, msg_id, message, request_hash, *, owner_key=""):
        """The (owner_key, id) claimed before its message runs; IntegrityError or ValueError if taken."""
        def change(db):
            if db.execute(
                "SELECT 1 FROM inbox WHERE owner_key = ? AND id = ?",
                (owner_key, msg_id),
            ).fetchone():
                raise ValueError("message id already used")
            db.execute(
                "INSERT INTO message_replies (owner_key, id, message, request_hash, state, "
                "created_at) VALUES (?, ?, ?, ?, 'running', ?)",
                (owner_key, msg_id, message, request_hash, time.time()),
            )

        self.write(change)

    @staticmethod
    def keep_reply_in_tx(db, msg_id, reply, *, owner_key="", message=None, request_hash=None):
        """Persist a completed reply inside the caller's existing SQLite transaction."""
        if message is not None and request_hash is not None:
            if db.execute(
                "SELECT 1 FROM inbox WHERE owner_key = ? AND id = ?",
                (owner_key, msg_id),
            ).fetchone():
                raise ValueError("message id already used")
            db.execute(
                "INSERT INTO message_replies (owner_key, id, message, request_hash, state, "
                "reply, created_at) VALUES (?, ?, ?, ?, 'done', ?, ?) "
                "ON CONFLICT(owner_key, id) DO UPDATE SET state = 'done', reply = excluded.reply",
                (owner_key, msg_id, message, request_hash, reply, time.time()),
            )
            return
        db.execute(
            "UPDATE message_replies SET state = 'done', reply = ? "
            "WHERE owner_key = ? AND id = ?",
            (reply, owner_key, msg_id),
        )

    def keep_reply(self, msg_id, reply, *, owner_key=""):
        """The id's message has run: its reply (JSON) kept."""
        self.write(lambda db: self.keep_reply_in_tx(
            db, msg_id, reply, owner_key=owner_key,
        ))

    def delete_reply(self, msg_id, *, owner_key=""):
        """Drop an uncommitted running claim when a pre-mutation check aborts."""
        self.write(lambda db: db.execute(
            "DELETE FROM message_replies WHERE owner_key = ? AND id = ? AND state = 'running'",
            (owner_key, msg_id),
        ))

    def cut_off_replies(self):
        """At a start: the ids a stop left running were cut off."""
        self.write(lambda db: db.execute(
            "UPDATE message_replies SET state = 'cut_off' "
            "WHERE state = 'running'"))

    def forget_replies(self, before):
        """The replies kept since before `before` (a time) let go of."""
        self.write(lambda db: db.execute(
            "DELETE FROM message_replies WHERE created_at < ?", (before,)))

    # What the user has seen, and housekeeping

    def mark_ended(self, session, seq):
        """A turn ended at this record: news until the user sees it."""
        self.write(lambda db: db.execute(
            "UPDATE sessions SET end_seq = MAX(end_seq, ?) WHERE id = ?",
            (seq, session)))

    def mark_seen(self, session, seq):
        """The user has seen the session up to `seq`, and worked in it now."""
        self.write(lambda db: db.execute(
            "UPDATE sessions SET seen_seq = MAX(seen_seq, ?), seen_at = ? "
            "WHERE id = ?", (seq, time.time(), session)))

    def last_seen(self):
        """The session the user last worked in, not archived; or None."""
        rows = self.query(
            "SELECT id FROM sessions WHERE seen_at IS NOT NULL AND archived = 0 "
            "ORDER BY seen_at DESC LIMIT 1"
        )
        return rows[0]["id"] if rows else None

    def add_session(self, session, row, rows_beside=None):
        """A session made without a message, idle (a fork, a subagent, a log
        adopted): its title, source, model, mode, workspace, a switch its
        first turn takes, its parent, who started it, the newest record the
        user has seen, and when it was made (now, unless `row` says).
        `rows_beside(db, session)`: its maker's rows of it (a subagent's row
        and task), written in the same transaction, so none is ever there
        without the others. A session id already taken raises
        sqlite3.IntegrityError, and nothing is written."""
        now = time.time()
        made = row.get("created_at") or now
        fork = row.get("forked_from")

        def change(db):
            commissioned = row.get("commissioned_by")
            if isinstance(commissioned, attribution.Actor):
                commissioned = json.dumps(commissioned.to_dict())
            elif isinstance(commissioned, dict):
                commissioned = json.dumps(commissioned)
            pins_data = row.get("pins")
            if isinstance(pins_data, dict):
                pins_data = json.dumps(pins_data)
            db.execute(
                "INSERT INTO sessions (id, title, source, model, mode, network, workspace, "
                "confinement, switch, parent, forked_from, started_by, commissioned_by, "
                "pins, seen_seq, state, created_at, "
                "updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'idle', ?, ?)",
                (session, row["title"], row["source"], row["model"], row["mode"],
                 row["network"], row["workspace"], row.get("confinement"), row.get("switch"), row.get("parent"),
                 json.dumps(entries.thaw(fork)) if fork is not None else None,
                 row.get("started_by"), commissioned, pins_data, row.get("seen_seq", 0), made,
                 max(made, row.get("updated_at") or made)),
            )
            if rows_beside is not None:
                rows_beside(db, session)

        self.write(change)

    def update_session(self, session, *, extra_write=None, **fields):
        names = ", ".join(f"{name} = ?" for name in fields)

        def change(db):
            db.execute(
                f"UPDATE sessions SET {names} WHERE id = ?",
                (*fields.values(), session),
            )
            if extra_write is not None:
                extra_write(db)

        self.write(change)

    def touch_sessions(self, sessions):
        """Mark named sessions as changed for list cache refresh and watchers."""
        targets = sorted({sid for sid in sessions if sid})
        if not targets:
            return

        def change(db):
            db.executemany(
                "INSERT OR IGNORE INTO _touched_sessions (id) VALUES (?)",
                [(sid,) for sid in targets],
            )

        self.write(change)

    def forget(self, session, tables=()):
        """Every row of the session, its log already moved to the trash.
        `tables`: the server services' with a session column (Service.tables)."""

        def change(db):
            for table in ("asks", *tables, "inbox"):
                db.execute(f"DELETE FROM {table} WHERE session = ?", (session,))
            db.execute("DELETE FROM sessions WHERE id = ?", (session,))

        self.write(change)


def close_all(writer, readers, readers_ready):
    """The writer stopped once what waits is committed, and every read
    connection closed (a store closed, or let go of)."""
    writer.stop()
    with readers_ready:
        idle = tuple(readers)
        readers.clear()
    for db in idle:
        db.close()
