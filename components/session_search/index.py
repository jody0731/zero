"""The index of every session's log: SQLite's full-text search (FTS5), in a
file of its own beside the server's database.

The logs stay the one truth. The index is made from them and can always be
made again, so one that is missing, broken or of another layout is. It is
caught up at each search from each changed log's verified logical records,
so a running session's newest records are found
and a line still being written waits for the next search. A log written anew
(an upgrade replaces the file) is read again from its start; a session no
longer listed (deleted) leaves the index. Only the logs the session list
names are read: an upgrade's backup beside a log is no session.

What a record holds for the search (`searchable`): the user's words, a
notice's text, ZERO's replies (not its thinking), each call with its result
as ZERO saw it, and a compaction's handoff. The system message, notes and
steps aren't searched.

Words match by FTS5's unicode61 tokenizer: a word whole, case and accents
aside.
"""

import json
import re
import sqlite3
import threading
from dataclasses import replace
from pathlib import Path

from core import attribution, entries, replay, timeline

# The index's layout: an index of another is made again
LAYOUT_VERSION = 6
# The search's own tool: its calls' results repeat records found elsewhere,
# and a later search would find its own earlier ones first
SEARCH_TOOLS = {"session_search", "search_sessions"}
SCHEMA = """
CREATE TABLE logs (
    session TEXT PRIMARY KEY,
    -- The log file read, its device and inode: an upgrade writes a new one
    file_id TEXT NOT NULL,
    stamp TEXT NOT NULL,
    record_count INTEGER NOT NULL,
    last_entry_id TEXT
);
CREATE TABLE discarded (
    session TEXT NOT NULL, first INTEGER NOT NULL, last INTEGER NOT NULL,
    PRIMARY KEY (session, first, last)
);
CREATE TABLE answers (
    session TEXT NOT NULL, inbox TEXT NOT NULL, PRIMARY KEY (session, inbox)
);
CREATE VIRTUAL TABLE records USING fts5(
    text,
    session UNINDEXED,
    seq UNINDEXED,
    call_id UNINDEXED,
    -- user, notice, reply, call or handoff (KINDS)
    kind UNINDEXED,
    -- A call's tool, a notice's source; empty for the rest
    tool_or_source UNINDEXED,
    time UNINDEXED,
    interaction UNINDEXED,
    tokenize = 'unicode61 remove_diacritics 2'
);
"""
NOT_DISCARDED = (
    " AND NOT EXISTS (SELECT 1 FROM discarded WHERE session = records.session "
    "AND records.seq BETWEEN first AND last) "
)
WITHIN_CUTOFFS = (
    " AND NOT EXISTS (SELECT 1 FROM json_each(?) WHERE key = records.session "
    "AND (value <= 0 OR records.seq > value)) "
)
KINDS = ("user", "notice", "reply", "call", "handoff")
# How a match is marked in a snippet (not **, which a reply's Markdown
# holds); its words are the search's (session_search_snippet_words; FTS5
# allows 64)
MARKS = ("«", "»")
# How a record ranks: FTS5's bm25, a call (its command and output) weighed at
# half, so the user's words and ZERO's replies come before the output they
# talk about, which a command's output, saying a word again and again, can
# otherwise bury. Measured on real searches in ZERO's logs: one of seven had
# its answer sixth, behind five commands; first at half; the rest unchanged
CALL_WEIGHT = 0.5
RANK = f"bm25(records) * (CASE kind WHEN 'call' THEN {CALL_WEIGHT} ELSE 1.0 END)"
# The most matches a search's first look ranks (7.5.2: a common word across
# thousands of sessions); the rest are counted by session, not ranked
FIRST_LOOK_RECORDS = 5000
# A query's pieces: "a phrase" (maybe a prefix) or a run of anything else
QUERY_PIECE = re.compile(r'"[^"]*"\*?|[^\s"]+')
OPERATORS = ("OR", "AND", "NOT")


class Unreadable(ValueError):
    """A query FTS5 can't read, with FTS5's own words."""


def visibility(cutoffs=None, *, include_discarded=True):
    """Apply branch visibility before ranking, snippets and counts."""
    visible = "" if include_discarded else NOT_DISCARDED
    if cutoffs:
        return visible + WITHIN_CUTOFFS, (json.dumps(cutoffs),)
    return visible, ()


def searchable(record):
    """What a log record holds for the search: (kind, its tool or source,
    text), or None for a record with nothing searched."""
    entry = record.entry
    if not entries.has(entry, "searchable"):
        return None
    if entries.has(entry, "user_message"):
        return "user", "", entries.text(entry)
    if entries.has(entry, "notice"):
        return "notice", entry.get("source", ""), attribution.delivered_text(entry)
    if entries.has(entry, "answer"):
        text = entries.text(entry)
        return ("user", "", text) if text else None
    if entries.has(entry, "tool_result"):
        tool = entry.get("tool", "")
        if tool in SEARCH_TOOLS:
            return None
        text = f"{tool} {arguments_text(entry.get('arguments'))}\n"
        return "call", tool, text + (entries.project(entry) or "")
    if entries.has(entry, "compaction_handoff"):
        summary = replay.boundary_summary(entry)
        return ("handoff", "", summary) if summary else None
    text = entries.project(entry)
    return ("reply", "", text) if text and text.strip() else None


def search_records(record):
    """Project each result carried by a terminal record at its log position."""
    if not entries.has(record.entry, "turn_end"):
        yield record
        return
    for result in timeline.result_entries(record.entry):
        yield replace(record, entry=replace(result, created_at=result.created_at or record.time))


def call_identity(entry):
    if entries.has(entry, "tool_result"):
        return entries.linked_to(entry, "answers") or entry.get("call")
    return None


def arguments_text(arguments):
    """A call's arguments as their values' text (a command, a path, a
    file's content), not JSON with its escapes; as given when not JSON."""
    try:
        values = json.loads(arguments or "{}")
    except (TypeError, json.JSONDecodeError):
        return str(arguments or "")
    if not isinstance(values, dict):
        return str(arguments)
    return "\n".join(str(value) for value in values.values())


def fts_query(text, any_word=False):
    """Words as FTS5 reads them, or None for no word. Each bare word is
    quoted, so a symbol in it can't break FTS5's grammar; "a phrase" stays
    one, a piece ending in * matches a word's start, and OR, AND and NOT
    (in capitals) are FTS5's own. `any_word`: every word joined by OR."""
    pieces = []
    for piece in QUERY_PIECE.findall(text or ""):
        if piece in OPERATORS:
            if not any_word:
                pieces.append(piece)
            continue
        prefix = piece.endswith("*")
        words = piece[:-1] if prefix else piece
        if len(words) >= 2 and words.startswith('"') and words.endswith('"'):
            words = words[1:-1]
        if not words.strip():
            continue
        quoted = '"' + words.replace('"', '""') + '"'
        pieces.append(quoted + ("*" if prefix else ""))
    if any_word:
        pieces = [p for i, p in enumerate(pieces) if p not in pieces[:i]]
        return " OR ".join(pieces) or None
    # An operator needs a word on each side
    tidy = []
    for piece in pieces:
        if piece in OPERATORS and (not tidy or tidy[-1] in OPERATORS):
            continue
        tidy.append(piece)
    while tidy and tidy[-1] in OPERATORS:
        tidy.pop()
    return " ".join(tidy) or None


def file_id(stat):
    return f"{stat.st_dev}:{stat.st_ino}"


def log_stamp(path):
    """File identity and change stamp for a log read."""
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return file_id(stat), f"{stat.st_size}:{stat.st_mtime_ns}:{stat.st_ctime_ns}"


class Index:
    """The index at `path`, made on first use. One server holds it; a lock
    keeps its threads (each session's, the server's) one at a time."""

    def __init__(self, path, read_records):
        self.path = Path(path)
        self.read_records = read_records
        self.lock = threading.Lock()
        self.db = None

    # ------------------------------------------------------------- opening

    def open(self):
        if self.db is None:
            try:
                self.db = self._connect()
            except sqlite3.DatabaseError:
                # Broken: made again, the logs being the truth
                self._remove()
                self.db = self._connect()
        return self.db

    def _connect(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, check_same_thread=False,
                             isolation_level=None)
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version != LAYOUT_VERSION:
            tables = db.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
            if tables:
                # Another layout: made again from the logs
                db.close()
                self._remove()
                db = sqlite3.connect(self.path, check_same_thread=False,
                                     isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA journal_mode = WAL")
        db.execute("PRAGMA synchronous = NORMAL")
        if version != LAYOUT_VERSION:
            db.executescript(SCHEMA)
            db.execute(f"PRAGMA user_version = {LAYOUT_VERSION}")
        return db

    def _remove(self):
        if self.db is not None:
            self.db.close()
            self.db = None
        for suffix in ("", "-journal", "-wal", "-shm"):
            Path(f"{self.path}{suffix}").unlink(missing_ok=True)

    def close(self):
        with self.lock:
            if self.db is not None:
                self.db.close()
                self.db = None

    # ---------------------------------------------------------- catching up

    def catch_up(self, logs, *, partial=False):
        """Read on in each log; `logs`: {session: its log's path}, every
        session the index holds from now on."""
        db = self.open()
        known = {row["session"]: row for row in db.execute("SELECT * FROM logs")}
        db.execute("BEGIN")
        try:
            if not partial:
                for sid in set(known) - set(logs):
                    self._drop(db, sid)
            for sid, path in logs.items():
                self._read_on(db, sid, Path(path), known.get(sid))
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise

    def _drop(self, db, sid):
        db.execute("DELETE FROM answers WHERE session = ?", (sid,))
        db.execute("DELETE FROM discarded WHERE session = ?", (sid,))
        db.execute("DELETE FROM records WHERE session = ?", (sid,))
        db.execute("DELETE FROM logs WHERE session = ?", (sid,))

    def _read_on(self, db, sid, path, row):
        observed = log_stamp(path)
        if observed is None:
            # Named but not written yet (a new session), or gone
            if row is not None:
                self._drop(db, sid)
            return
        identity, stamp = observed
        same_file = row is not None and row["file_id"] == identity
        if same_file and row["stamp"] == stamp:
            return
        records = self.read_records(sid)
        start = row["record_count"] if same_file else 0
        if row is not None and (not same_file or start > len(records)
                or (start and row["last_entry_id"] != records[start - 1].entry.id)):
            self._drop(db, sid)
            start = 0
        # A fork's log opens with the records it copied from the session it
        # came from, all written at once: found there, not again here
        copied_to = attribution.copied_through(records[0] if records else None)
        for record in records[start:]:
            entry = record.entry
            if entries.has(entry, "rewind") and entry.get("left_from") is not None:
                db.execute("INSERT OR IGNORE INTO discarded VALUES (?, ?, ?)",
                           (sid, entry.get("left_from"), entry.get("left_to")))
            if copied_to and record.seq <= copied_to:
                continue
            inbox = entry.get("inbox")
            if inbox and entries.has(entry, "answer"):
                db.execute("INSERT OR IGNORE INTO answers VALUES (?, ?)", (sid, inbox))
            if inbox and entry.get("steer") and db.execute(
                "SELECT 1 FROM answers WHERE session = ? AND inbox = ?", (sid, inbox),
            ).fetchone():
                continue
            for projected in search_records(record):
                found = searchable(projected)
                if found is None or not found[2]:
                    continue
                kind, tool_or_source, text = found
                event = entries.thaw(attribution.interaction(projected, sid))
                db.execute(
                    "INSERT INTO records (text, session, seq, call_id, kind, tool_or_source,"
                    " time, interaction) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (text, sid, projected.seq, call_identity(projected.entry), kind, tool_or_source,
                     projected.time, json.dumps(event)),
                )
        db.execute(
            "INSERT OR REPLACE INTO logs (session, file_id, stamp, record_count, last_entry_id) "
            "VALUES (?, ?, ?, ?, ?)",
            (sid, identity, stamp, len(records), records[-1].entry.id if records else None),
        )

    # ------------------------------------------------------------ searching

    def _match(self, sql, query, *values):
        try:
            return self.open().execute(sql, (query, *values)).fetchall()
        except sqlite3.OperationalError as error:
            raise Unreadable(str(error)) from None

    def sessions_matching(self, query, cutoffs=None, *, include_discarded=True):
        """[(session, its matching records' count, its best record's rowid)],
        best first, for an FTS5 query. Only the best FIRST_LOOK_RECORDS
        matches are ranked; a session whose matches all rank below them
        comes last, its count kept and its best rowid None."""
        visible, args = visibility(cutoffs, include_discarded=include_discarded)
        rows = self._match(
            "SELECT rowid, session FROM records WHERE records MATCH ? "
            f"{visible} ORDER BY {RANK} LIMIT ?", query, *args, FIRST_LOOK_RECORDS,
        )
        counts = {row["session"]: row["n"] for row in self._match(
            "SELECT session, count(*) AS n FROM records WHERE records MATCH ? "
            f"{visible} GROUP BY session", query, *args,
        )}
        best = {}
        for row in rows:
            best.setdefault(row["session"], row["rowid"])
        ranked = [(sid, counts.get(sid, 1), rowid) for sid, rowid in best.items()]
        return ranked + [(sid, n, None) for sid, n in counts.items()
                         if sid not in best]

    def hits(self, query, rowids, snippet_words, cutoffs=None, *, include_discarded=True):
        """The records with these rowids, each with its snippet
        (`snippet_words` long at most), by rowid."""
        if not rowids:
            return {}
        marks = ", ".join("?" * len(rowids))
        visible, args = visibility(cutoffs, include_discarded=include_discarded)
        rows = self._match(
            f"SELECT rowid, {self._fields(snippet_words)} FROM records "
            f"WHERE records MATCH ? AND rowid IN ({marks}){visible}", query, *rowids, *args,
        )
        return {row["rowid"]: hit(row) for row in rows}

    def session_hits(self, query, sid, count, snippet_words, cutoffs=None, *, include_discarded=True):
        """(how many of a session's records match, the best `count` of them,
        each with its snippet, `snippet_words` long at most)."""
        if cutoffs and cutoffs.get(sid) == 0:
            return 0, []
        visible, args = visibility(cutoffs, include_discarded=include_discarded)
        total = self._match(
            "SELECT count(*) AS n FROM records WHERE records MATCH ? AND session = ?"
            + visible, query, sid, *args,
        )[0]["n"]
        rows = self._match(
            f"SELECT rowid, {self._fields(snippet_words)} FROM records "
            f"WHERE records MATCH ? AND session = ? {visible} ORDER BY {RANK} LIMIT ?",
            query, sid, *args, count,
        )
        return total, [hit(row) for row in rows]

    @staticmethod
    def _fields(snippet_words):
        # A whole number from the settings, never the caller's text
        return (
            "session, seq, call_id, kind, tool_or_source, time, interaction, "
            f"snippet(records, 0, '{MARKS[0]}', '{MARKS[1]}', '…', "
            f"{int(snippet_words)}) "
            "AS snippet"
        )


def hit(row):
    """A matching record as a search's reply gives it."""
    found = {"seq": row["seq"], "kind": row["kind"], "time": row["time"],
             "snippet": row["snippet"]}
    if row["call_id"] is not None:
        found["call_id"] = row["call_id"]
    event = json.loads(row["interaction"])
    if event is not None:
        found["interaction"] = event
        found["sender_name"] = attribution.sender_name(
            event["sender"], event.get("sender_session"),
        )
    found.update(named(row["kind"], row["tool_or_source"]))
    return found


def named(kind, tool_or_source):
    """A call's tool or a notice's source, under its own name."""
    if kind == "call":
        return {"tool": tool_or_source}
    if kind == "notice":
        return {"source": tool_or_source}
    return {}
