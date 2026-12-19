"""The subagents' table in the server's one database (server/store.py).

A subagent's row and its task's notice commit in one transaction, so a
crash can't leave a subagent with no task or a task with no row. Its
session's row is the kernel's (`parent`, `started_by` zero).
"""

import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS subagents (
    -- The subagent's own session
    session TEXT PRIMARY KEY REFERENCES sessions(id),
    -- The session that started it
    parent TEXT NOT NULL,
    -- fresh or fork, with the exact source boundary in the session header
    context TEXT NOT NULL,
    -- Its level below the session the user started: 1, 2, ...
    depth INTEGER NOT NULL,
    -- The parent's record its start_subagent ran in: a report to a part a
    -- rewind left behind says so
    started_from_seq INTEGER,
    started_at REAL NOT NULL,
    -- Recorded origin for subagents commissioned by a shell workflow.
    started_through TEXT
);
CREATE INDEX IF NOT EXISTS subagents_parent ON subagents (parent);
"""
WORKFLOW = "workflow"


class SubagentStore:
    """The subagents' rows, over the server's store."""

    def __init__(self, store):
        self.store = store

    def add(self, db, row, notice):
        """Inside the transaction that makes its session (`db`): a
        subagent's row and its task's notice, (inbox id, session, source,
        payload)."""
        started_at = row.get("started_at")
        if started_at is None:
            started_at = time.time()
        db.execute(
            "INSERT INTO subagents (session, parent, context, depth, "
            "started_from_seq, started_at, started_through) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (row["session"], row["parent"], row["context"], row["depth"],
             row["started_from_seq"],
             started_at, row.get("started_through")),
        )
        self.store.queue_notice(db, *notice)

    def subagent(self, session):
        rows = self.store.query("SELECT * FROM subagents WHERE session = ?",
                                session)
        return rows[0] if rows else None

    def children(self, session):
        """The subagents a session started, the oldest first."""
        return self.store.query(
            "SELECT * FROM subagents WHERE parent = ? ORDER BY started_at",
            session,
        )

    def notice(self, msg_id, session, source, payload):
        """A notice into a session's inbox, kept once by its id."""
        self.store.write(lambda db: self.store.queue_notice(
            db, msg_id, session, source, payload,
        ))
