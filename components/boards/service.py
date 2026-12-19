"""Sequenced board posts, independent of agent inboxes and model dispatch."""

import hashlib
import json
import re
import uuid

from core import attribution
from core.tools import Result
from server import agent_scope
from server.idempotency import caller_scope
from server.services import Refused, Service


SCHEMA = """
CREATE TABLE IF NOT EXISTS boards (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    owner TEXT NOT NULL,
    request TEXT NOT NULL,
    seq INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS board_members (
    board TEXT NOT NULL REFERENCES boards(id),
    member TEXT NOT NULL,
    session TEXT NOT NULL,
    seq INTEGER NOT NULL,
    PRIMARY KEY(board, member)
);
CREATE INDEX IF NOT EXISTS member_boards ON board_members(member);
CREATE TABLE IF NOT EXISTS board_posts (
    board TEXT NOT NULL REFERENCES boards(id),
    seq INTEGER NOT NULL,
    author TEXT NOT NULL,
    message_id TEXT NOT NULL,
    text TEXT NOT NULL,
    mentions TEXT NOT NULL,
    PRIMARY KEY(board, seq),
    UNIQUE(board, author, message_id)
);
"""

MENTION = re.compile(r"(?<![\w@])@([\w-]+)")


def author(member):
    kind, _, name = member.partition(":")
    if kind == "agent":
        return name
    return member or "user"


def feed_id(member):
    """Human clients join both kinds of session against session/list by id."""
    return author(member).removeprefix("workscheme:")


def post_fields(row, identify=author):
    return {
        "board_id": row["board"], "seq": row["seq"], "author": identify(row["author"]),
        "text": row["text"], "mentions": json.loads(row["mentions"]),
    }


# Commissioning a run gives read access to the boards it opens. Only membership
# authorizes posting and sharing a board with another agent.
READABLE = """
    SELECT board FROM board_members WHERE member=?
    UNION
    SELECT b.id FROM boards b JOIN sessions s ON b.owner='workscheme:' || s.id
    WHERE json_extract(s.pins,'$.agent.owner')=?
"""


# Archiving a run changes discovery. Explicit reads still use READABLE.
ACTIVE = "b.owner NOT IN (SELECT 'workscheme:' || id FROM sessions WHERE archived)"


def membership(db, scope, board_id):
    if not board_id or not db.execute(
        "SELECT 1 FROM board_members WHERE board=? AND member=?", (board_id, scope),
    ).fetchone():
        raise Refused("This board is outside the caller's memberships.")


def add_member(db, board_id, scope, seq):
    # The writer publishes commit wakeups for each touched session, including
    # the board id itself for observers with no agent of their own.
    session = author(scope) if scope.partition(":")[0] == "agent" else board_id
    db.execute("INSERT OR IGNORE INTO board_members VALUES (?,?,?,?)", (board_id, scope, session, seq))


def summary(db, board_id, identify=author):
    name, seq = db.execute("SELECT name,seq FROM boards WHERE id=?", (board_id,)).fetchone()
    members = db.execute("SELECT member FROM board_members WHERE board=? ORDER BY member", (board_id,))
    return {"board_id": board_id, "name": name, "members": [identify(row[0]) for row in members], "seq": seq}


class SessionBoards:
    def __init__(self, service, sid, session):
        self.service = service
        self.scope = agent_scope.agent(sid)
        self.session = session

    def attached(self):
        return bool(self.service.runtime.store.query(
            "SELECT 1 FROM board_members WHERE member=? LIMIT 1", self.scope,
        ))

    def call(self, action, *, attached=False, **options):
        try:
            if action == "open":
                agents = self.session.tool_context.get("session_subagents")
                if agents is None or not agents.can_start():
                    raise Refused("Opening boards requires subagents.")
            if attached and options.get("board_id") is None:
                boards = self.service.memberships(self.scope)
                if len(boards) == 1:
                    options["board_id"] = boards[0]["board_id"]
                elif action == "post":
                    raise Refused("Choose a board_id from board_read before posting.")
            value = self.service.command(self.scope, action, **options)
            return Result(json.dumps(value, ensure_ascii=False))
        except Refused as error:
            return Result(str(error), failed=True)


class Boards(Service):
    name = "boards"
    schema = SCHEMA
    tables = ("board_members",)

    principal_messages = ("board/command", "board/feed")

    def messages(self):
        return {"board/command": self.board, "board/feed": self.feed}

    def annotate(self, rows):
        """Project membership and post advances without polling board contents."""
        if not rows:
            return
        members = [prefix + row["id"] for row in rows for prefix in ("agent:", "workscheme:")]
        activity = self.runtime.store.query(
            """SELECT member, SUM(1 + seq) AS revision FROM board_members
               WHERE member IN (SELECT value FROM json_each(?)) GROUP BY member""",
            json.dumps(members),
        )
        indexed = {feed_id(item["member"]): item["revision"] for item in activity}
        for row in rows:
            if row["id"] in indexed:
                row["board_revision"] = indexed[row["id"]]

    def run_boards(self, scope, sid):
        """Compact references only, under the same read authority as a page of posts."""
        return self.runtime.store.query(
            f"""SELECT b.id AS board_id, b.name, b.seq FROM boards b
                WHERE b.owner=? AND b.id IN ({READABLE}) ORDER BY b.rowid""",
            f"workscheme:{sid}", scope, scope,
        )

    def feed(self, request, principal):
        """The human can watch a tree's boards without joining or speaking as an agent."""
        if not attribution.is_user_actor(principal.actor):
            raise Refused("Board inspection is available to the human user.")
        sid = request.get("session")
        before = request.get("before_seq")
        limit = request.get("limit", 40)
        selected = request.get("board_id")
        if not isinstance(sid, str) or not sid:
            raise Refused("Choose a session to inspect.")
        if before is not None and (type(before) is not int or not 0 < before < 2**63):
            raise Refused("before_seq must be a positive sequence number.")
        if type(limit) is not int or not 1 <= limit <= 100:
            raise Refused("limit must be between 1 and 100.")

        def snapshot(db):
            active = db.execute(
                agent_scope.BRANCH + f"""
                   SELECT DISTINCT b.id FROM board_members m JOIN boards b ON b.id=m.board
                   WHERE m.member IN (
                       SELECT 'agent:' || id FROM family UNION SELECT 'workscheme:' || id FROM family
                   ) AND (b.id=? OR {ACTIVE}) ORDER BY b.id""", (sid, selected),
            )
            boards = [summary(db, row[0], feed_id) for row in active]
            current = next((item for item in boards if item["board_id"] == selected), None)
            if selected is not None and current is None:
                raise Refused("Choose a board attached to this agent tree.")
            feed = {"ok": True, "boards": boards, "posts": [], "has_earlier": False, "can_post": False}
            if not boards:
                return feed
            board_id = (current or boards[0])["board_id"]
            feed["board_id"] = board_id
            feed["can_post"] = db.execute(
                "SELECT 1 FROM board_members WHERE board=? AND member=''", (board_id,),
            ).fetchone() is not None
            rows = db.execute(
                "SELECT * FROM board_posts WHERE board=? AND seq<? ORDER BY seq DESC LIMIT ?",
                (board_id, before or 2**63 - 1, limit + 1),
            ).fetchall()
            feed["posts"] = [post_fields(row, feed_id) for row in reversed(rows[:limit])]
            feed["has_earlier"] = len(rows) > limit
            return feed

        return self.runtime.store.read(snapshot)

    def board(self, request, principal):
        options = {name: request[name] for name in (
            "board_id", "name", "members", "since_seq", "limit",
        ) if name in request}
        return {"ok": True, "board": self.command(
            caller_scope(principal), request.get("action"), message=request.get("text"),
            key=request.get("id"), **options,
        )}

    def session_built(self, sid, session):
        session.tool_context["session_boards"] = SessionBoards(self, sid, session)

    def memberships(self, scope):
        """Active boards this agent actually joined. Observing a run confers no membership."""
        return self.runtime.store.query(
            f"SELECT b.id AS board_id, b.name FROM boards b JOIN board_members m ON b.id=m.board "
            f"WHERE m.member=? AND {ACTIVE} ORDER BY b.id", scope,
        )

    def peers(self, scope):
        return {row["session"] for row in self.runtime.store.query(
            "SELECT DISTINCT peer.session FROM board_members m JOIN boards b ON b.id=m.board "
            "JOIN board_members peer ON peer.board=m.board AND peer.member='agent:' || peer.session "
            f"WHERE m.member=? AND peer.member<>m.member AND {ACTIVE}", scope,
        )}

    def join(self, db, scope, sid, board_ids):
        """Atomically attach a new agent to boards shared by its starter."""
        for board_id in board_ids:
            membership(db, scope, board_id)
            seq, = db.execute("SELECT seq FROM boards WHERE id=?", (board_id,)).fetchone()
            add_member(db, board_id, agent_scope.agent(sid), seq)

    def command(self, scope, action, *, board_id=None, name="main", members=None, message=None,
                since_seq=0, limit=100, key=None):
        store = self.runtime.store
        if action == "read":
            return store.read(lambda db: self.read(db, scope, board_id, since_seq=since_seq, limit=limit))
        key = key or uuid.uuid4().hex
        if action == "open":
            if not isinstance(name, str) or not name.strip():
                raise Refused("A board needs a name.")
            targets = agent_scope.ids(members, "members")
            request = json.dumps([name, targets])
            encoded = json.dumps([scope, key]).encode()
            board_id = "board-" + hashlib.sha256(encoded).hexdigest()[:24]

            def create(db):
                previous = db.execute("SELECT request FROM boards WHERE id=?", (board_id,)).fetchone()
                if previous is not None:
                    if request != previous[0]:
                        raise Refused("Board request id already used with different arguments.")
                    return summary(db, board_id)
                agent_scope.require(store, scope, targets)
                db.execute("INSERT INTO boards(id,name,owner,request) VALUES (?,?,?,?)",
                           (board_id, name, scope, request))
                add_member(db, board_id, scope, 0)
                # Wake run observers in the same commit, including before the step receipt.
                if scope.startswith("workscheme:"):
                    store.touch_sessions([feed_id(scope)])
                for target in targets:
                    add_member(db, board_id, agent_scope.agent(target), 0)
                return summary(db, board_id)

            return store.write(create)
        if action != "post":
            raise Refused("Board actions are open, post and read.")
        if not isinstance(message, str) or not message.strip():
            raise Refused("A board post needs a message.")
        mentions = list(dict.fromkeys(MENTION.findall(message)))

        def append(db):
            membership(db, scope, board_id)
            previous = db.execute(
                "SELECT * FROM board_posts WHERE board=? AND author=? AND message_id=?",
                (board_id, scope, key),
            ).fetchone()
            if previous is not None:
                if previous["text"] != message:
                    raise Refused("Board post id already used for a different message.")
                return post_fields(previous)
            seq, = db.execute("UPDATE boards SET seq=seq+1 WHERE id=? RETURNING seq", (board_id,)).fetchone()
            posted = db.execute(
                "INSERT INTO board_posts VALUES (?,?,?,?,?,?) RETURNING *",
                (board_id, seq, scope, key, message, json.dumps(mentions)),
            ).fetchone()
            db.execute("UPDATE board_members SET seq=? WHERE board=?", (seq, board_id))
            # A run watches the board id. Its own session summary also changes.
            store.touch_sessions(feed_id(row[0]) for row in db.execute(
                "SELECT member FROM board_members WHERE board=? AND member LIKE 'workscheme:%'", (board_id,),
            ))
            return post_fields(posted)

        return store.write(append)

    def read(self, db, scope, board_id, *, since_seq=0, limit=100, mentions=None):
        """Read posts and the high-water mark in the caller's committed snapshot."""
        if type(since_seq) is not int or not 0 <= since_seq < 2**63:
            raise Refused("since_seq must be a nonnegative sequence number.")
        if type(limit) is not int or not 1 <= limit <= 500:
            raise Refused("limit must be between 1 and 500.")
        if board_id is None:
            rows = db.execute(
                f"SELECT b.id FROM boards b WHERE b.id IN ({READABLE}) AND {ACTIVE} ORDER BY b.id LIMIT ?",
                (scope, scope, limit),
            )
            return {"boards": [summary(db, row[0]) for row in rows]}
        if not db.execute(f"SELECT 1 FROM ({READABLE}) WHERE board=?", (scope, scope, board_id)).fetchone():
            raise Refused("This board is outside the caller's memberships and commissioned runs.")
        match = ""
        arguments = [board_id, since_seq]
        if mentions:
            handles = agent_scope.ids([mentions] if isinstance(mentions, str) else mentions, "mentions")
            match = (
                " AND EXISTS (SELECT 1 FROM json_each(mentions) WHERE value IN "
                "(SELECT value FROM json_each(?)))"
            )
            arguments.append(json.dumps(["all", *(name.removeprefix("@") for name in handles)]))
        rows = db.execute(
            "SELECT * FROM board_posts WHERE board=? AND seq>?" + match + " ORDER BY seq LIMIT ?",
            (*arguments, limit + 1),
        ).fetchall()
        return {
            **summary(db, board_id), "posts": [post_fields(row) for row in rows[:limit]],
            "has_more": len(rows) > limit,
        }
