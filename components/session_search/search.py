"""Session search's three uses, over the index and the session list:

- `query` alone: the sessions whose records match, best first, each with
  how many of its records match and its best one; the session that asks
  after the others, since its own words match;
- `query` and `session`: that session's matching records, best first;
- `session` and `around`: the records near one, whole, read from the log,
  `count` on each side; `session` alone, its first records.

A record matches when it holds every word; when none does, the records
holding any of them are given instead, and the reply says which
(`matched_by`): a long query of a model's or a person's still finds its
nearest records.

A session's log keeps the parts of its conversation a rewind left behind
(core/timeline.py): a record found there is marked `left_behind`. A fork's
records copied from the session it came from aren't searched in the fork
(index.py): they are found in that session.

Each use returns the reply `session/search` gives (protocol/messages.py),
which the tool puts in words for ZERO (tool.py) and the command in lines
for a person. Every session the list holds is searched: running or done,
archived, the one asking; a deleted one isn't listed.
"""

import json
from functools import cache

from core import attribution, entries, replay, timeline
from components.session_search import SETTINGS
from components.session_search.index import call_identity, fts_query, log_stamp, named, search_records, searchable

# Session search's limits where none are given (a search made without a
# session's limits or the server's), as the settings declare them: how many
# sessions or records a search gives and how many on each side of `around`
# when the caller names no count, and the words of a match's snippet
DEFAULT_LIMITS = {s.name: s.default for s in SETTINGS}
# Where a session named alone is read from: its first record (a log's
# first, the session's settings, isn't searched, so the next comes)
FIRST_RECORD = 1
# A session's fields a reply gives
SESSION_FIELDS = ("id", "title", "workspace", "state", "mode", "archived",
                  "updated_at")


class SearchError(ValueError):
    """Why no search was made, in words ZERO and a person both read."""


def limit(limits, name):
    """One of session search's limits, as `limits` stand."""
    return (limits or {}).get(name, DEFAULT_LIMITS[name])


def read_header(sid, read_records):
    records = read_records(sid)
    return records[0] if records else None


def parent_cutoffs(asking, listed, read_records, handoffs=()):
    """Last inherited record in each ancestor, including a fork of a fork."""

    @cache
    def records(sid):
        return read_records(sid) if sid in listed else ()

    def header(sid):
        return read_header(sid, records)

    def saved_fork(sid):
        row = listed.get(sid) or {}
        return json.loads(row["forked_from"]) if row.get("forked_from") else None

    def is_open_handoff(sid):
        return sid in handoffs or saved_fork(sid) == {}

    def ancestor_parent(sid):
        row = listed[sid]
        saved = saved_fork(sid)
        head = header(sid)
        logged = (head.entry.get("forked_from") if head else None) or {}
        return row.get("parent") or (saved or logged).get("session")

    cutoffs = {}
    seen = set()
    sid = asking
    while sid in listed and sid not in seen:
        seen.add(sid)
        row = listed[sid]
        parent = row.get("parent")
        saved = saved_fork(sid)
        # A handoff leaves this edge open and still inherits any older fork limits.
        if is_open_handoff(sid):
            sid = parent
            continue
        head = header(sid)
        logged = (head.entry.get("forked_from") if head else None) or {}
        fork = saved or logged
        parent = parent or fork.get("session")
        if not fork:
            # Without a fork boundary, fail-close every remaining ancestor.
            cur = parent
            while cur in listed and cur not in seen:
                seen.add(cur)
                cutoffs.setdefault(cur, 0)
                cur = ancestor_parent(cur)
            break
        inherited = attribution.ancestor_cutoffs(sid, head, header, records, forked_from=fork)
        cutoff_ids = {**(logged.get("ancestor_cutoff_ids") or {}),
                      **(fork.get("ancestor_cutoff_ids") or {})}
        if ((source := logged.get("session")) and (point := entries.linked_to(head.entry, "forked_from"))
                and point != source):
            cutoff_ids.setdefault(source, point)
        saved_cutoffs = fork.get("ancestor_cutoffs") or {}
        for ancestor, cutoff in inherited.items():
            if cutoff != 0:
                original = records(ancestor)
                identity = cutoff_ids.get(ancestor) if saved_cutoffs.get(ancestor, cutoff) == cutoff else None
                if identity:
                    cutoff = next((r.seq for r in original if r.entry.id == identity), 0)
                elif original and timeline.matches_repair_header(original[0], ancestor):
                    # New sequence numbers alone cannot prove where the fork began.
                    cutoff = 0
            # A nearer fork can only tighten an ancestor cutoff, never widen it.
            if ancestor in cutoffs:
                cutoffs[ancestor] = min(cutoffs[ancestor], cutoff)
            else:
                cutoffs[ancestor] = cutoff
        # Walk above this fork: resume open handoffs, fail-close any missing non-handoff ancestor.
        cur = parent
        next_handoff = None
        while cur in listed and cur not in seen:
            if is_open_handoff(cur):
                next_handoff = cur
                break
            seen.add(cur)
            cutoffs.setdefault(cur, 0)
            cur = ancestor_parent(cur)
        if next_handoff is None:
            break
        sid = next_handoff
    return cutoffs


def find(index, sessions, logs, query=None, session=None, around=None,
         count=None, asking=None, limits=None, recover_discarded=True, handoffs=(), visible=None):
    """One search. `sessions`: the session list's rows; `logs`: the folder
    of their logs; `asking`: the session that searches, marked in the reply
    (None for a client); `limits`: the searching session's, or the server's
    settings, as they stand."""
    checked(query, session, around, count)
    rows = {row["id"]: row for row in sessions if visible is None or row["id"] in visible}
    if around is not None and session is None:
        raise SearchError("around needs session: the session the record is "
                          "in.")
    nearby = session is not None and (around is not None or query is None)
    log_paths = {} if nearby else {sid: logs / f"{sid}.jsonl" for sid in rows}
    cutoff_stamps = {}

    @cache
    def read_records(sid):
        if path := log_paths.get(sid):
            cutoff_stamps[sid] = log_stamp(path)
        return index.read_records(sid)

    cutoffs = parent_cutoffs(asking, rows, read_records, handoffs) if asking is not None else None

    def visible_sessions():
        return {sid: shown(row, asking) for sid, row in rows.items()
                if not cutoffs or cutoffs.get(sid) != 0}

    if nearby:
        target = one_session(visible_sessions(), session)
        # A session named alone is read from its start
        around = FIRST_RECORD if around is None else around
        if count is None:
            count = limit(limits, "session_search_each_side")
        return near(target, around, count, cutoffs, read_records, include_discarded=recover_discarded)
    if count is None:
        count = limit(limits, "session_search_count")
    snippet_words = limit(limits, "session_search_snippet_words")
    words = fts_query(query)
    if words is None:
        raise SearchError("query has no word to find." if query else
                          "query says what to find; session reads a "
                          "session, near a record with around.")
    with index.lock:
        if visible is None:
            index.catch_up(log_paths)
        else:
            index.catch_up(log_paths, partial=True)
        for ancestor, cutoff in (cutoffs or {}).items():
            # A repair between resolving the cutoff and indexing can reuse its sequence number.
            stamp = cutoff_stamps.get(ancestor)
            if cutoff and (not stamp or ancestor not in log_paths or stamp != log_stamp(log_paths[ancestor])):
                cutoffs[ancestor] = 0
        listed = visible_sessions()
        target = one_session(listed, session) if session is not None else None
        reply = matched(index, listed, target, words, count, asking,
                        snippet_words, cutoffs, include_discarded=recover_discarded)
        reply["matched_by"] = "every word"
        either = fts_query(query, any_word=True)
        if reply["record_count"] == 0 and either != words:
            reply = matched(index, listed, target, either, count, asking,
                            snippet_words, cutoffs, include_discarded=recover_discarded)
            reply["matched_by"] = "any word"
    reply["query"] = query
    marked(reply, index.read_records)
    return reply


def off_branch(records):
    """The seqs of a log's records off its current branch: the parts a
    rewind left behind."""
    on = {record.seq for record in timeline.branch(records)}
    return {record.seq for record in records} - on


def marked(reply, read_records):
    """Each record found on a part a rewind left behind marked so."""
    if "records" in reply:
        pairs = [(reply["session"]["id"], record) for record in reply["records"]]
    else:
        pairs = [(row["id"], row["best"]) for row in reply.get("sessions", [])
                 if row.get("best")]
    left = {}
    for sid, record in pairs:
        if sid not in left:
            left[sid] = off_branch(read_records(sid))
        if record.get("seq") in left[sid]:
            record["left_behind"] = True


def matched(index, listed, target, words, count, asking, snippet_words, cutoffs=None, *, include_discarded=True):
    """The records an FTS5 query matches: in one session, or by session;
    each match's snippet `snippet_words` long at most."""
    if target is not None:
        total, hits = index.session_hits(words, target["id"], count,
                                         snippet_words, cutoffs, include_discarded=include_discarded)
        return {"session": target, "record_count": total, "records": hits}
    return matching_sessions(index, listed, words, count, asking,
                             snippet_words, cutoffs, include_discarded=include_discarded)


def checked(query, session, around, count):
    for name, value, kind in (("query", query, str), ("session", session, str)):
        if value is not None and not isinstance(value, kind):
            raise SearchError(f"{name} is a string.")
    for name, value in (("around", around), ("count", count)):
        if value is not None and (
            not isinstance(value, int) or isinstance(value, bool)
        ):
            raise SearchError(f"{name} is a whole number.")
    if count is not None and count < 1:
        raise SearchError("count is 1 or more.")


def shown(row, asking):
    """A session as a reply gives it."""
    found = {name: row[name] for name in SESSION_FIELDS}
    found["archived"] = bool(found["archived"])
    if asking is not None:
        found["this_session"] = row["id"] == asking
    return found


def one_session(listed, session):
    """A session by its id or the start of it."""
    if session in listed:
        return listed[session]
    matches = [sid for sid in listed if sid.startswith(session)]
    if len(matches) == 1:
        return listed[matches[0]]
    if not matches:
        raise SearchError(f"No session's id starts with {session!r}.")
    raise SearchError(f"{len(matches)} sessions' ids start with {session!r}; "
                      "more of the id names one.")


def matching_sessions(index, listed, words, count, asking, snippet_words, cutoffs=None, *, include_discarded=True):
    """The sessions whose records match, best first, the one that asks
    after the others: the first `count`, each with its best match's
    snippet."""
    matches = index.sessions_matching(words, cutoffs, include_discarded=include_discarded)
    found = [(sid, n, rowid) for sid, n, rowid in matches if sid in listed]
    found.sort(key=lambda item: item[0] == asking)
    first = found[:count]
    hits = index.hits(words, [rowid for _, _, rowid in first if rowid is not None],
                      snippet_words, cutoffs, include_discarded=include_discarded)
    rows = [{**listed[sid], "record_count": n, "best": hits.get(rowid)}
            for sid, n, rowid in first]
    return {"session_count": len(found),
            "record_count": sum(n for _, n, _ in found), "sessions": rows}


def near(target, around, each_side, cutoffs, read_records, *, include_discarded=True):
    """All entries at the center and `each_side` visible log positions either side."""
    sid = target["id"]
    cutoffs = cutoffs or {}
    cutoff = cutoffs.get(sid)
    empty = {"session": target, "around": around, "records": [], "earlier_count": 0, "later_count": 0}
    if cutoff == 0:
        return empty
    whole = read_records(sid)
    left = off_branch(whole)

    @cache
    def allowed_ids(origin):
        end = cutoffs[origin]
        if end == 0:
            return frozenset()
        prefix = [record for record in read_records(origin) if record.seq <= end]
        if not include_discarded:
            prefix = timeline.branch(prefix)
        return frozenset(record.entry.id for record in prefix)

    @cache
    def origin_header(parent):
        head = read_header(parent, read_records)
        # A repaired header cannot identify which records its earlier log copied.
        if cutoffs and head and timeline.matches_repair_header(head, parent):
            return None
        return head

    def visible_records():
        origins = attribution.record_sessions(whole, sid, origin_header, all_records=bool(cutoffs))
        for root, origin in origins:
            if cutoff is not None and root.seq > cutoff:
                continue
            if not include_discarded and root.seq in left:
                continue
            if cutoffs:
                event = root.entry.get("interaction") or {}
                origin = (event.get("target") or {}).get("session") or origin
                if origin is None or (origin != sid and origin in cutoffs and root.entry.id not in allowed_ids(origin)):
                    continue
            for record in search_records(root):
                yield attribution.attributed(record, origin)

    records = []
    for record in replay.transcript(visible_records()):
        seq = record.seq
        found = searchable(record)
        if found is None or not found[2]:
            continue
        kind, tool_or_source, text = found
        event = entries.thaw(attribution.interaction(record, target["id"]))
        row = {"seq": seq, "kind": kind, "time": record.time, "text": text}
        if call_id := call_identity(record.entry):
            row["call_id"] = call_id
        if event is not None:
            row["interaction"] = event
            row["sender_name"] = attribution.sender_name(
                event["sender"], event.get("sender_session"),
            )
        row.update(named(kind, tool_or_source))
        if seq in left:
            row["left_behind"] = True
        records.append(row)
    if not records:
        return empty
    seqs = list(dict.fromkeys(row["seq"] for row in records))
    at = next((i for i, seq in enumerate(seqs) if seq >= around), len(seqs) - 1)
    first = seqs[max(0, at - each_side)]
    last = seqs[min(len(seqs) - 1, at + each_side)]
    start = next(index for index, row in enumerate(records) if row["seq"] == first)
    end = next((index for index, row in enumerate(records) if row["seq"] > last),
               len(records))
    return {"session": target, "around": around, "records": records[start:end],
            "earlier_count": start, "later_count": len(records) - end}
