"""The state database's columns that name a time end in `_at`, a
count says so, a number names its unit. Old databases remain untouched."""

import sqlite3
import threading
import time
from types import SimpleNamespace

import pytest

from components.jobs.service import JobsService
from server import store as store_module
from server.store import Store

# The tables as 0.6.2.8 made them, a row in each
BEFORE_0_6_2_8_1 = """
CREATE TABLE sessions (
    id TEXT PRIMARY KEY, title TEXT NOT NULL, source TEXT NOT NULL,
    model TEXT NOT NULL, mode TEXT NOT NULL,
    network TEXT NOT NULL DEFAULT 'on', workspace TEXT NOT NULL,
    state TEXT NOT NULL, created REAL NOT NULL, updated REAL NOT NULL,
    seen_seq INTEGER NOT NULL DEFAULT 0, seen_at REAL,
    end_seq INTEGER NOT NULL DEFAULT 0, archived INTEGER NOT NULL DEFAULT 0,
    switch TEXT
);
CREATE TABLE inbox (
    arrival INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE,
    session TEXT NOT NULL REFERENCES sessions(id), kind TEXT NOT NULL,
    source TEXT NOT NULL, payload TEXT NOT NULL, status TEXT NOT NULL,
    created REAL NOT NULL, resumes INTEGER NOT NULL DEFAULT 0,
    clean_stop INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX inbox_open ON inbox (status, session, arrival);
CREATE TABLE asks (
    id TEXT PRIMARY KEY, session TEXT NOT NULL REFERENCES sessions(id),
    call TEXT NOT NULL, turn TEXT NOT NULL, tool TEXT NOT NULL,
    command TEXT NOT NULL, why TEXT NOT NULL, status TEXT NOT NULL,
    created REAL NOT NULL, closed REAL, reply TEXT, source TEXT
);
CREATE INDEX asks_open ON asks (session, status);
CREATE TABLE jobs (
    id TEXT PRIMARY KEY, session TEXT NOT NULL REFERENCES sessions(id),
    command TEXT NOT NULL, pid INTEGER NOT NULL, pid_start TEXT,
    state TEXT NOT NULL, code INTEGER, started REAL NOT NULL, ended REAL,
    due REAL, checkin REAL NOT NULL, checkins INTEGER NOT NULL DEFAULT 0,
    read INTEGER NOT NULL DEFAULT 0, stopped_by TEXT
);
CREATE INDEX jobs_running ON jobs (state, session);
INSERT INTO sessions (id, title, source, model, mode, workspace, state,
    created, updated) VALUES ('s1', 'A', 'cli', 'm', 'ask', '/w', 'idle',
    100.0, 200.0);
INSERT INTO inbox (id, session, kind, source, payload, status, created,
    resumes) VALUES ('m1', 's1', 'user', 'cli', '{}', 'done', 150.0, 2);
INSERT INTO asks (id, session, call, turn, tool, command, why, status,
    created, closed) VALUES ('a1', 's1', 'c1', 'm1', 'run_command', 'ls', 'why',
    'approved', 160.0, 170.0);
INSERT INTO jobs (id, session, command, pid, state, code, started, ended,
    due, checkin, checkins, read) VALUES ('job-1', 's1', 'sleep 1', 42,
    'ended', 0, 300.0, 360.0, 400.0, 330.0, 1, 512);
"""


def made_before(path):
    db = sqlite3.connect(path)
    db.executescript(BEFORE_0_6_2_8_1)
    db.commit()
    db.close()


def opened(path):
    service = JobsService()
    return Store(path, [service.schema])


def columns(store, table):
    return [row["name"] for row in store.query(f"PRAGMA table_info({table})")]


def test_a_database_from_before_is_refused_without_creating_wal_or_backups(tmp_path):
    path = tmp_path / "state.sqlite"
    made_before(path)
    before = path.read_bytes()
    with pytest.raises(ValueError, match="zero update"):
        opened(path)
    assert list(tmp_path.iterdir()) == [path]
    assert path.read_bytes() == before


def test_a_new_database_is_born_with_the_names_now_and_keeps_no_copy(tmp_path):
    path = tmp_path / "state.sqlite"
    store = opened(path)
    assert "created_at" in columns(store, "sessions")
    assert "next_checkin_at" in columns(store, "jobs")
    assert not list(tmp_path.glob("*.before-renames-*"))


def test_state_writer_and_readers_use_wal_normal(tmp_path):
    path = tmp_path / "state.sqlite"
    store = opened(path)
    try:
        assert store.write(lambda db: db.execute(
            "PRAGMA synchronous",
        ).fetchone()[0]) == 1
        assert store.query("PRAGMA synchronous") == [{"synchronous": 1}]
        assert store.query("PRAGMA journal_mode") == [{"journal_mode": "wal"}]
    finally:
        store.close()


def test_stop_and_withdrawals_roll_back_together(tmp_path, monkeypatch):
    store = Store(tmp_path / "state.sqlite")
    try:
        store.admit("turn", "s", "user", "cli", {"text": "Work"}, new_session={
            "title": "Work", "source": "cli", "model": "fixture", "mode": "workspace", "network": "on",
        })
        [turn] = store.rows("s")
        store.begin(turn["arrival"], "s")
        store.admit("next", "s", "user", "cli",
                    {"text": "Follow up", "follow_up": True})
        withdraw = store.withdraw_queued

        def fail_after_withdraw(db, *args):
            withdraw(db, *args)
            raise OSError("write failed within the transaction")

        with monkeypatch.context() as failure:
            failure.setattr(store, "withdraw_queued", fail_after_withdraw)
            with pytest.raises(OSError, match="write failed"):
                store.admit_stop("stop", "s", "cli", turn)
        assert store.deliveries("s", ["stop", "next"]) == {"next": "queued"}
        assert store.admit_stop("stop", "s", "cli", turn) == [{
            "id": "next", "text": "Follow up", "source": "cli", "follow_up": True,
        }]
        assert store.deliveries("s", ["stop", "next"]) == {
            "stop": "queued", "next": "withdrawn",
        }
    finally:
        store.close()


class FailingCommit:
    """The store's connection, whose next COMMIT fails as a full disk's
    would."""

    def __init__(self, db):
        self.db = db
        self.fail = True

    def execute(self, sql, *args):
        if sql == "COMMIT" and self.fail:
            self.fail = False
            raise sqlite3.OperationalError("database or disk is full")
        return self.db.execute(sql, *args)

    def __getattr__(self, name):
        return getattr(self.db, name)


def marks(tmp_path):
    store = Store(tmp_path / "state.sqlite")
    store.write(lambda db: db.execute("CREATE TABLE marks (name TEXT)"))
    return store


def mark(name):
    return lambda db: db.execute("INSERT INTO marks VALUES (?)", (name,))


def names(store):
    return sorted(row["name"] for row in store.query("SELECT name FROM marks"))


def test_a_failed_commit_leaves_no_transaction_open(tmp_path):
    store = marks(tmp_path)
    store.writer.db = FailingCommit(store.writer.db)
    with pytest.raises(sqlite3.OperationalError):
        store.write(mark("a"))
    assert not store.writer.db.in_transaction
    # The next transaction starts, rather than "within a transaction"
    store.write(mark("b"))
    assert names(store) == ["b"]


def test_a_listener_that_fails_doesnt_fail_the_committed_change(tmp_path, capsys):
    store = marks(tmp_path)

    def broken(touched):
        raise RuntimeError("a listener's bug")

    store.on_change = broken
    store.write(mark("a"))
    assert names(store) == ["a"]
    assert "a listener's bug" in capsys.readouterr().err


# One writer, many readers (7.5.2)


def held_writer(store):
    """The writer held inside a change until the returned event is set; the
    change that holds it, its thread."""
    inside, go = threading.Event(), threading.Event()

    def hold(db):
        db.execute("INSERT INTO marks VALUES ('held')")
        inside.set()
        go.wait(10)

    thread = threading.Thread(target=store.write, args=(hold,))
    thread.start()
    assert inside.wait(5)
    return go, thread


def test_changes_waiting_together_commit_in_one_transaction(tmp_path):
    store = marks(tmp_path)
    commits = []
    store.on_change = lambda touched: commits.append(touched)
    go, holder = held_writer(store)
    writers = [threading.Thread(target=store.write, args=(mark(str(n)),))
               for n in range(20)]
    for thread in writers:
        thread.start()
    # Each waits in the queue while the writer is held
    while store.writer.queue.qsize() < 20:
        time.sleep(0.01)
    go.set()
    holder.join(5)
    for thread in writers:
        thread.join(5)
    assert names(store) == sorted([*map(str, range(20)), "held"])
    # The held change's transaction, then the twenty in one
    assert len(commits) == 2


def test_a_change_that_fails_is_undone_alone(tmp_path):
    store = marks(tmp_path)
    go, holder = held_writer(store)
    failed = []

    def broken(db):
        db.execute("INSERT INTO marks VALUES ('broken')")
        raise ValueError("a change's bug")

    def send_broken():
        try:
            store.write(broken)
        except ValueError as error:
            failed.append(error)

    threads = [threading.Thread(target=store.write, args=(mark("before"),)),
               threading.Thread(target=send_broken),
               threading.Thread(target=store.write, args=(mark("after"),))]
    for thread in threads:
        thread.start()
        while store.writer.queue.qsize() < threads.index(thread) + 1:
            time.sleep(0.01)
    go.set()
    for thread in (holder, *threads):
        thread.join(5)
    assert [str(e) for e in failed] == ["a change's bug"]
    assert names(store) == ["after", "before", "held"]


def test_a_read_never_waits_for_a_write(tmp_path):
    store = marks(tmp_path)
    store.write(mark("a"))
    go, holder = held_writer(store)
    try:
        started = time.monotonic()
        # The last commit, read while the writer is inside its transaction
        assert names(store) == ["a"]
        assert time.monotonic() - started < 1
    finally:
        go.set()
        holder.join(5)
    assert names(store) == ["a", "held"]


def test_a_write_from_inside_a_change_joins_its_transaction(tmp_path):
    store = marks(tmp_path)

    def outer(db):
        db.execute("INSERT INTO marks VALUES ('outer')")
        store.write(mark("inner"))
        return [row["name"] for row in store.query("SELECT name FROM marks")]

    assert sorted(store.write(outer)) == ["inner", "outer"]


def test_reads_take_a_connection_of_a_capped_pool(tmp_path, monkeypatch):
    monkeypatch.setattr(store_module, "READERS_MOST", 2)
    store = marks(tmp_path)
    taken = [store._borrow_reader(), store._borrow_reader()]
    got = []
    waiting = threading.Thread(target=lambda: got.append(names(store)))
    waiting.start()
    waiting.join(0.2)
    # A third read waits for one of the two back
    assert waiting.is_alive() and store.readers_opened == 2
    store._return_reader(taken.pop())
    waiting.join(5)
    assert got == [[]]
    store._return_reader(taken.pop())
    store.close()


@pytest.mark.parametrize("stage", ["connect", "query_only"])
def test_failed_reader_opens_release_each_reserved_slot(tmp_path, monkeypatch, stage):
    store = marks(tmp_path)
    connect = store_module.connect
    failed_connections = []
    failing = True

    def reject_query_only(sql):
        assert sql == "PRAGMA query_only = ON"
        raise sqlite3.OperationalError("transient reader failure")

    def connect_reader(path):
        if not failing:
            return connect(path)
        if stage == "connect":
            raise sqlite3.OperationalError("transient reader failure")
        db = connect(path)
        failed_connections.append(db)
        return SimpleNamespace(execute=reject_query_only, close=db.close)

    monkeypatch.setattr(store_module, "connect", connect_reader)
    try:
        for _ in range(store_module.READERS_MOST + 2):
            with pytest.raises(sqlite3.OperationalError, match="transient reader failure"):
                store.query("SELECT 1")
            assert store.readers_opened == 0
        for db in failed_connections:
            with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
                db.execute("SELECT 1")
        failing = False
        assert store.read(lambda db: db.execute("SELECT 1").fetchone()[0]) == 1
        assert store.readers_opened == 1
    finally:
        store.close()


def test_readers_waiting_for_the_last_slot_recover_after_an_open_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(store_module, "READERS_MOST", 1)
    store = marks(tmp_path)
    opening = threading.Event()
    fail_open = threading.Event()
    all_waiting = threading.Event()
    waiting_threads = set()
    connect = store_module.connect
    wait = store.readers_ready.wait

    def connect_reader(path):
        if not opening.is_set():
            opening.set()
            assert fail_open.wait(5)
            raise sqlite3.OperationalError("transient reader failure")
        return connect(path)

    def wait_for_reader():
        waiting_threads.add(threading.current_thread())
        if len(waiting_threads) == 2:
            all_waiting.set()
        return wait()

    outcomes = [None, None, None]

    def read(index):
        try:
            outcomes[index] = names(store)
        except sqlite3.OperationalError as error:
            outcomes[index] = str(error)

    threads = [threading.Thread(target=read, args=(index,), daemon=True) for index in range(3)]
    monkeypatch.setattr(store_module, "connect", connect_reader)
    monkeypatch.setattr(store.readers_ready, "wait", wait_for_reader)
    try:
        threads[0].start()
        assert opening.wait(5)
        for thread in threads[1:]:
            thread.start()
        assert all_waiting.wait(5)
        fail_open.set()
        for thread in threads:
            thread.join(5)
        assert all(not thread.is_alive() for thread in threads)
        assert outcomes == ["transient reader failure", [], []]
        assert store.readers_opened == 1
    finally:
        fail_open.set()
        store.close()


def test_a_read_connection_refuses_a_write(tmp_path):
    store = marks(tmp_path)
    with pytest.raises(sqlite3.OperationalError):
        store.query("INSERT INTO marks VALUES ('x')")


def test_a_store_closed_commits_what_waits_and_stops_its_writer(tmp_path):
    store = marks(tmp_path)
    store.write(mark("a"))
    names(store)
    store.close()
    assert not store.writer.thread.is_alive()
    again = Store(tmp_path / "state.sqlite")
    assert names(again) == ["a"]


def test_temp_triggers_report_only_touched_session_ids(tmp_path):
    from components.subagents.service import SubagentsService

    jobs = JobsService()
    subagents = SubagentsService()
    store = Store(
        tmp_path / "state.sqlite",
        [jobs.schema, subagents.schema],
    )
    events = []
    store.on_change = lambda touched: events.append(touched)
    try:
        store.admit("m1", "s1", "user", "cli", {"text": "one"}, new_session={
            "title": "One", "source": "cli", "model": "m", "mode": "workspace", "network": "on",
        })
        assert events[-1] == frozenset({"s1"})
        # Inbox-only writes and message_replies emit an empty set
        events.clear()
        store.admit("m2", "s1", "user", "cli", {"text": "two"})
        assert events[-1] == frozenset()
        store.claim_reply("req-1", "session/rename", "hash-1")
        assert events[-1] == frozenset()
        store.keep_reply("req-1", '{"ok": true}')
        assert events[-1] == frozenset()
        # Asks, jobs, and subagents touch their owning session
        store.write(lambda db: db.execute(
            "INSERT INTO asks (id, session, call, turn, tool, command, why, "
            "status, created_at) VALUES ('a1', 's1', 'c1', 'm1', 'run_command', "
            "'ls', 'why', 'open', 1.0)"
        ))
        assert events[-1] == frozenset({"s1"})
        store.write(lambda db: db.execute(
            "INSERT INTO jobs (id, session, command, pid, state, started_at, "
            "next_checkin_at) VALUES ('j1', 's1', 'sleep 1', 1, 'running', 1.0, 2.0)"
        ))
        assert events[-1] == frozenset({"s1"})
        store.write(lambda db: db.execute(
            "INSERT INTO subagents (session, parent, context, depth, "
            "started_at) "
            "VALUES ('s1', 'p', 'fresh', 1, 1.0)"
        ))
        assert events[-1] == frozenset({"s1"})
        # Rolled-back write does not leak its touched session id into the next commit
        events.clear()

        def failing(db):
            db.execute("UPDATE sessions SET title = 'Nope' WHERE id = 's1'")
            raise ValueError("undo this")

        with pytest.raises(ValueError, match="undo this"):
            store.write(failing)
        assert events == []
        store.claim_reply("req-2", "session/rename", "hash-2")
        assert events[-1] == frozenset()
    finally:
        store.close()


def test_deadlines_wake_an_idle_writer_and_coalesce_during_writes(tmp_path):
    store = marks(tmp_path)
    fired = threading.Event()
    stale = threading.Event()
    try:
        store.wake_at(time.time() + 60, stale.set)
        store.wake_at(time.time() + 0.04, fired.set)
        assert fired.wait(2)
        fired.clear()
        go, holder = held_writer(store)
        try:
            store.wake_at(time.time(), stale.set)
            store.wake_at(None)
            store.wake_at(time.time(), fired.set)
        finally:
            go.set()
            holder.join(5)
        assert fired.wait(2)
        store.write(mark("after"))
        assert names(store) == ["after", "held"]
        assert not stale.is_set()
        store.wake_at(time.time() + 60, stale.set)
    finally:
        store.close()
    assert not store.writer.thread.is_alive()
    assert not stale.is_set()
