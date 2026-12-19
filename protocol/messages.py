"""Every message a caller may send the server: the one door into ZERO.

Every app goes through it: the full screen, the plain commands (each mirrors
one message), other agents (through `zero mcp serve`) and apps to come, in any
language. A client sends one JSON object on one line and gets one line back:

    {"message": "server/hello", "protocol": 14}
        → {"ok": true, "protocol": 14, "version": "0.7.9.3", "pid": 1234, ...}
    {"message": "session/submit", "protocol": 14, "id": "<uuid>", "text": "...",
     "source": "cli", "workspace": "/a/folder", "when_busy": "steer"}
        → {"ok": true, "admitted": true, "session": "<id>",
           "handled_as": "started" | "steered" | "queued" | "reply"}
    anything wrong → {"ok": false, "error": "..."}

Messages are named noun/verb, as a tree (`session/stop`, `job/stop`,
`model/server/connect`); the commands have the same names
(`zero session stop ID`). Each message is whole in one request: it carries
all it needs, its protocol among it, and the server keeps nothing between two
of them. Each message that changes something carries an `id` the sender
picks, and the server runs an id once: sent again, the first reply comes back
(`replayed`), so a retry after a dropped connection is safe. MESSAGES below
holds each one's fields and reply as JSON Schema, the rows and records its
replies carry as named types (ROWS, RECORD, ENTRY); protocol/schema.json,
which ships, is written from it (protocol/schema.py), so an app in any
language is built against that file.

Where the server's Unix socket can tell who connects, it proves its peer;
where it can't, a request proves the user with `token`, the text of the token
file (`zero server start --json` names it, and the socket).

Two messages stay open and stream events, one JSON object a line:
`session/watch` (the records after a seq, then each new one; among them
`withdrawn`, what a stop gave back; `settled`, nothing more happens on its
own, also sent after the catch-up when it holds already; and `draft`, the
model's reply as it streams in, whole so far, ten a second at most, never
logged), and `session/list` with `watch` (the opening `sessions` snapshot,
then incremental `upsert`/`remove` diffs as sessions change, or a full
`sessions` resync if a slow watcher falls past the diff ring buffer). Each
ends with a `bye` and its reason when the server
closes it ("stopped": stay down until the user types; "restart": a newer
build, reconnect at once; "behind": the client read too slowly and the
events waiting for it passed their cap, so it watches again from its last
seq, the log holding them all; "deleted", a session's watch only: the
session was deleted; "idle": the server left idle, and a watch sent with
`keeps_server_up` false didn't hold it: the next request starts one).

A component's messages (job/…, grant/…, model/…) are described here and
handled in the component's own server part, as a tool is described in core's
registry and runs in its own folder; a client imports this protocol.
"""

import copy
import json
from pathlib import Path

# The variable a command started through the jobs service finds its session id in.
SESSION_ID_ENV = "ZERO_SESSION_ID"
AUTHORIZATION_REFUSED = "authorization_refused"
REQUIRES_USER = "requires_user"

STRING = {"type": "string"}
INTEGER = {"type": "integer"}
NUMBER = {"type": "number"}
BOOLEAN = {"type": "boolean"}
OBJECT = {"type": "object"}
ANY = {}
STRINGS = {"type": "array", "items": STRING}


def maybe(schema):
    """The schema, or null."""
    return {"anyOf": [schema, {"type": "null"}]}


def one_of(*values):
    return {"enum": list(values)}


def shape(about, properties, open_to_more=False):
    """An object of these fields. `open_to_more`: it carries more that an
    app may skip (a log's record); else the server sends exactly these
    (schema.json still lets a reply grow within a protocol)."""
    found = {"type": "object", "description": about, "properties": properties}
    if open_to_more:
        found["additionalProperties"] = True
    return found


def row(name):
    """A reference to one of ROWS, as schema.json names it."""
    return {"$ref": f"#/$defs/row.{name}"}


def rows(name, about):
    return {"type": "array", "items": row(name), "description": about}


def open_rows(about):
    """Rows built from files and outside answers, not the store: what
    their description names, and more an app may skip."""
    return {"type": "array", "items": {"type": "object",
                                       "additionalProperties": True},
            "description": about}


SESSION = {**STRING, "description": "a session's id"}
# A message id the sender picks; the server runs each id once, so a retry
# after a dropped connection is safe
MESSAGE_ID = {**STRING, "minLength": 1, "maxLength": 200,
              "description": "picked by the sender, new for each message; "
                             "the same id sent again gets the first reply "
                             "and runs nothing"}
SOURCE = {**STRING, "description": "who sends it: a client's own name"}
# What every request may carry besides its message's own fields
PROTOCOL_FIELD = {**INTEGER, "description": "protocol spoken by the client"}
TOKEN_FIELD = {**STRING, "description": "the user's token, the token file's "
               "text: needed where the socket can't tell who connects; a "
               "wrong one is refused"}
# A relay's client: ZERO's HTTP door names the process its HTTP client is,
# where the kernel says, so the server holds it to what it would hold it to
# on the socket (a ZERO command's limits)
RELAYED_FOR_PID = {**INTEGER, "minimum": 2, "description": "the process a "
                   "relay sends this for, where it can tell: the server "
                   "checks it as it checks a socket's own peer; heeded only "
                   "from the user's own client"}
RELAYED_FIELD = {**BOOLEAN, "description": "true when a relay (ZERO's HTTP "
                 "door) forwards this request for an HTTP client; heeded "
                 "only from the user's own client"}
ACTOR = shape("who sent a message or commissioned a session", {
    "kind": one_of("user", "caller", "workscheme"),
    "id": STRING,
    "label": STRING,
})
MODE_RANK = {"readOnly": 0, "workspace": 1, "full": 2}
MODES = tuple(MODE_RANK)
NETWORK_RANK = {"off": 0, "on": 1}
NETWORKS = tuple(NETWORK_RANK)
NETWORK = one_of(*NETWORKS)
CALLER_CEILING = {
    **shape(
        "authenticated caller confinement ceiling (max_mode, max_network)",
        {
            "max_mode": maybe(one_of(*MODES)),
            "max_network": maybe(NETWORK),
        },
    ),
    "additionalProperties": False,
}
EVERY_REQUEST = {"protocol": PROTOCOL_FIELD, "token": TOKEN_FIELD,
                 "relayed_for_pid": RELAYED_FOR_PID,
                 "relayed": RELAYED_FIELD,
                 "actor": ACTOR,
                 "ceiling": CALLER_CEILING}
# A watch that leaves the server free to go when idle (a web page left open
# shouldn't keep it up all day): ended with a `bye` of "idle" when it goes
KEEPS_SERVER_UP = {**BOOLEAN, "description": "false: this watch doesn't keep "
                   "the server up; when the server leaves idle the watch ends "
                   "with bye \"idle\" (default true)"}
# What every reply to a message that changes something may say beside its
# own fields
REPLAYED = {**BOOLEAN, "description": "this id was sent before: the first "
            "reply again, and nothing ran"}
UNKNOWN_FIELDS = {**STRINGS, "description": "the request's fields this "
                  "server's protocol doesn't have, left out"}


# The user's meter of a session's context (core/timeline.py's context_meter):
# null before its first model call
CONTEXT_METER = maybe({
    "type": "object",
    "properties": {"tokens": INTEGER, "line": maybe(INTEGER),
                   "cached_share": maybe(NUMBER)},
    "description": "the context's tokens as the latest call saw them or a "
                   "compaction left them, the line it is kept under, and the "
                   "share of that call's prompt the cache served",
})

# What an ask's answers are, each with the words its box shows
CHOICE_LABELS = {
    "type": "object", "additionalProperties": STRING,
    "description": "each of `choices` (in its order) with the words the "
                   "ask's box shows for it",
}

# The kernel's own rows (component `protocol.json` files add theirs and extend
# these via `rows` / `row_extensions`): schema.json names them row.<name>
ROWS = {
    "capability": shape("A status row and the destination that owns its settings", {
        "id": STRING, "name": STRING, "state": one_of("live", "off", "fault"),
        "detail": STRING, "page": one_of("general", "health", "advanced", "mcp", "pairing"),
        "target": STRING,
    }),
    "network": shape("one setting for a session's network access", {"name": NETWORK, "about": STRING}),
    "ask": shape("a question waiting for the user's answer", {
        "kind": {"type": "string", "enum": ["permission", "question"]},
        "id": {**STRING, "description": "the ask's id: session/send's "
               "reply_to"},
        "tool": STRING,
        "command": {**STRING, "description": "the call as the ask shows it"},
        "why": {**STRING, "description": "the rule's words with the reason, "
                "as the models read them"},
        "reason": {**STRING, "description": "the reason the user reads ('' "
                   "for none)"},
        "about": {**maybe(STRING), "description": "what the ask is about, "
                  "where its rule says it"},
        "created_at": NUMBER,
        "choices": {**STRINGS, "description": "answer options accepted by session/send"},
        "choice_labels": CHOICE_LABELS,
    }),
    "session": shape("a session as the list shows it", {
        "id": SESSION,
        "title": STRING,
        "source": {**STRING, "description": "who started it: a client's "
                   "name"},
        "model": STRING, "mode": STRING, "network": NETWORK,
        "workspace": {**STRING, "description": "the folder its commands run "
                      "in; / is the whole machine"},
        "state": one_of("idle", "running", "waiting", "failed"),
        "created_at": NUMBER, "updated_at": NUMBER,
        "pinned": BOOLEAN,
        "sort_order": {**STRING, "description": "stable ordering key within the original tree, descending"},
        "pin_order": {**STRING, "description": "independent shortcut key for pinned sessions, descending"},
        "archived": BOOLEAN,
        "parent": {**maybe(SESSION), "description": "the session it sits "
                   "under (a fork, a subagent)"},
        "started_by": {**maybe(one_of("zero", "user")), "description":
                       "zero for a subagent, else the user (null: from "
                       "before 0.6.7)"},
        "unseen": {**BOOLEAN, "description": "a turn ended that the user "
                   "hasn't seen"},
        "pending": {**STRINGS, "description": "what a set changed that a "
                    "running or waiting turn still holds from before"},
        "ask": maybe(row("ask")),
        "summary_revision": {**INTEGER, "minimum": 0, "description": "monotonic "
                             "counter incremented on each committed change touching this session"},
        "frame": {**STRING, "description": "the active instructions for this agent"},
        "commissioned_by": {**maybe(ACTOR), "description": "the actor that "
                            "commissioned this session"},
    }),
}

ENTRY_REF = {"$ref": "#/$defs/entry"}
ENTRY_TYPE = {**STRING, "pattern": r"^[^/\s]+/[^/\s]+$"}
ENTRY_ID = {**STRING, "pattern": r"\S"}
ENTRY_ORIGIN = one_of("user", "system", "model", "tool")
ENTRY_TIME = {**STRING, "format": "date-time"}
ENTRY = {
    "type": "object",
    "description": "A conversation entry. Nested entries inherit origin and time.",
    "required": ["type"],
    "additionalProperties": False,
    "if": {"properties": {"type": {"const": "tools/result"}}},
    "then": {"properties": {"fields": {"properties": {
        "closed": {"enum": ["unknown", "not_started"],
                   "description": "Whether a recovery closure knows the tool never started."},
    }}}},
    "properties": {
        "type": ENTRY_TYPE,
        "id": maybe(ENTRY_ID),
        "origin": maybe(ENTRY_ORIGIN),
        "created_at": maybe(ENTRY_TIME),
        "links": maybe({"type": "array", "items": {
            "type": "object", "required": ["relation", "target_id"],
            "additionalProperties": False,
            "properties": {"relation": ENTRY_ID, "target_id": ENTRY_ID},
        }}),
        "fields": maybe(OBJECT),
        "entries": maybe({"type": "array", "items": ENTRY_REF}),
    },
}
TIMELINE_ENTRY = {
    "allOf": [ENTRY_REF, {
        "type": "object", "required": ["id", "origin", "created_at"],
        "properties": {"id": ENTRY_ID, "origin": ENTRY_ORIGIN,
                       "created_at": ENTRY_TIME},
        "additionalProperties": True,
    }],
}

# Wire record: a native timeline Entry with its log position and
# server-computed display hints (zero flat Protocol 4-7 fields at top level).
RECORD_FIELDS = {
    "seq": {**INTEGER, "description": "its place in the session's log"},
    "time": {**STRING, "description": "when it was written (ISO 8601, with "
             "its offset)"},
    "entry": {"$ref": "#/$defs/entry.timeline"},
    "parent": {**INTEGER, "description": "the seq a rewind returns to"},
    "audience": {**STRING, "description": "model: internal context, not "
                 "shown in a person's conversation"},
    "sender_name": STRING,
    "notice_source": {**STRING, "description": "what sent this notice; "
                      "it is not a person's message"},
    "call_summaries": {"type": "object", "additionalProperties": STRING,
                       "description": "each of its tool calls by id, as "
                       "an ask shows it"},
}
PUBLIC_REPLY = {
    "type": "object", "required": ["answer", "why", "next"],
    "additionalProperties": False,
    "properties": {"answer": STRING, "why": STRING, "next": {
        "type": "object", "required": ["user", "zero"],
        "additionalProperties": False, "properties": {"user": STRING, "zero": STRING},
    }},
}
RECORD = {
    "type": "object",
    "description": "a record of a session's log as a native timeline Entry",
    "properties": RECORD_FIELDS,
    "required": ["seq", "time", "entry"],
}
RECORD_ROWS = {"type": "array", "items": RECORD, "description": "the log's "
               "records"}
SESSION_LIST_STREAM = {
    "description": "opening snapshot, incremental diffs, or bye",
    "oneOf": [
        {
            "type": "object",
            "properties": {"sessions": rows("session", "the whole list")},
            "required": ["sessions"],
            "additionalProperties": False,
        },
        {
            "type": "object",
            "properties": {
                "upsert": rows("session", "sessions added or changed"),
                "remove": {**STRINGS, "description": "session ids removed "
                           "or filtered out"},
            },
            "minProperties": 1,
            "additionalProperties": False,
        },
        {
            "type": "object",
            "properties": {"bye": STRING},
            "required": ["bye"],
            "additionalProperties": False,
        },
    ],
}

EXPECTED_SEQ = {**INTEGER, "minimum": 0,
                "description": "optimistic concurrency sequence check; aborts with "
                               "status seq_advanced if the session advanced"}
SEQ_ADVANCED_REPLY = {
    "status": one_of("seq_advanced"),
    "current_seq": INTEGER,
    "events": RECORD_ROWS,
}
ADMITTED = {
    "admitted": {**BOOLEAN, "description": "false: this id was sent before "
                 "and its message is already in"},
    "session": SESSION,
    "handled_as": one_of("started", "steered", "queued", "reply"),
    **SEQ_ADVANCED_REPLY,
}
CHOICES = ("yes", "session", "project", "saved", "no")
# What a session's next turn runs with (extended by component `protocol.json`).
CONFINEMENT = one_of("read-only", "workspace-only")
CONFINED_SESSION = {
    "mode": STRING, "network": NETWORK, "model": STRING, "workspace": STRING,
    "thinking_effort": STRING, "confinement": CONFINEMENT,
}
CONFINED_PINS = CONFINED_SESSION.keys() - {"network"}
RUNS_WITH = shape("what a session's next turn runs with", {
    "mode": STRING, "network": NETWORK, "model": STRING, "workspace": STRING, "confinement": CONFINEMENT,
})
ASK_POLICY = one_of("park_for_user", "return_to_caller")
TURN_USAGE = maybe(shape("Token and elapsed-time usage for the latest settled turn", {
    "weighted_tokens": NUMBER,
    "input_tokens": INTEGER,
    "cached_tokens": INTEGER,
    "output_tokens": INTEGER,
    "elapsed_seconds": NUMBER,
}))
PENDING_ASK = maybe(shape("Structured approval ask returned to caller under return_to_caller", {
    "tool": STRING,
    "call_id": maybe(STRING),
    "command": STRING,
    "why": STRING,
    "reason": STRING,
    "about": maybe(STRING),
    "kind": STRING,
    "requires_user": BOOLEAN,
    "choices": STRINGS,
}, open_to_more=True))
EFFECTIVE_PINS = shape("Effective runtime settings and durable policy pins for a session", {
    "model": maybe(STRING),
    "thinking_effort": maybe(STRING),
    "effort": maybe(STRING),
    "model_pin": maybe(STRING),
    "mode": maybe(STRING),
    "network": maybe(NETWORK),
    "workspace": maybe(STRING),
    "confinement": maybe(CONFINEMENT),
    "ask_policy": ASK_POLICY,
    "budget_weighted_tokens": maybe(INTEGER),
    "timeout_seconds": maybe(NUMBER),
    "writable_paths": maybe(STRINGS),
    "skills": STRINGS,
}, open_to_more=True)
POLICY_REQUEST_FIELDS = {
    "effort": maybe(STRING),
    "ask_policy": maybe(ASK_POLICY),
    "skills": maybe(STRINGS),
}
FORK_REQUEST_FIELDS = {
    "fork_session_id": maybe(SESSION),
    "fork_seq": maybe({**INTEGER, "minimum": 1}),
}
SETTING = shape("one setting and its current value", {
    "name": STRING, "group": STRING, "label": STRING, "default": ANY,
    "kind": one_of("boolean", "choice", "effort", "int", "mode", "model",
                   "number", "service", "string"),
    "choices": STRINGS, "minimum": NUMBER, "maximum": maybe(NUMBER),
    "unset_means": maybe(STRING), "shown": BOOLEAN,
    "needs": {"type": "array", "items": {**STRINGS, "minItems": 2, "maxItems": 2}},
    "runs_on": maybe(STRING), "value": ANY,
})
SETTING["required"] = list(SETTING["properties"])
# What keeps the server up, by kind: the sessions or jobs each names
BUSY_WITH = {"type": "object", "additionalProperties": STRINGS,
             "description": "what keeps the server up, by kind (turns, "
                            "queued, jobs), each the ids it names"}
# What is left once a session settles: its open ask, and what still runs
# on its own, by kind
SETTLED = {
    "type": "object",
    "properties": {"ask": maybe(row("ask"))},
    "additionalProperties": {"anyOf": [STRINGS, STRING, {"type": "null"}]},
    "description": "nothing more happens on its own: the open ask, and what "
                   "still runs on its own by kind, as each part names it "
                   "(job and subagent ids)",
}


def message(about, fields=None, required=(), reply=None, stream=None,
            changes=False, *, timeout_seconds=30, stamp_source=False):
    """One message: what it does, its fields (name → schema), which of them
    it must carry, its reply's fields (besides "ok"), for a message that
    stays open the events it streams, whether it changes something (then it
    carries an `id`, which the server runs once), its client timeout, and
    whether the client stamps its own source on outgoing requests."""
    fields = dict(fields or {})
    required = tuple(required)
    reply = dict(reply or {})
    if changes:
        fields = {"id": MESSAGE_ID, **fields}
        required = ("id", *(name for name in required if name != "id"))
        reply = {**reply, "replayed": REPLAYED}
    reply["unknown_fields"] = UNKNOWN_FIELDS
    return {
        "about": about, "fields": fields, "required": required,
        "reply": reply, "stream": stream, "changes": changes,
        "timeout_seconds": timeout_seconds, "stamp_source": stamp_source,
    }


# Extra JSON Schema `$defs` contributed by component `protocol.json` files.
DEFS = {}

# The kernel messages; component messages and extensions load from
# `components/*/protocol.json` below without importing any component code.
MESSAGES = {
    "server/authorize": message(
        "Verify the caller's control-door access without reading session state.",
        {},
    ),
    "server/hello": message(
        "The server's versions and what keeps it busy; a client's first look.",
        {"protocol": PROTOCOL_FIELD},
        reply={
            "protocol": {**INTEGER, "description": "the protocol this reply "
                         "is in: the client's, or the server's own when the "
                         "client's is newer"},
            "server_protocol": {**INTEGER, "description": "the newest "
                                "protocol the server speaks"},
            "version": {**STRING, "description": "ZERO's release the server "
                        "runs"},
            "build": STRING, "development": BOOLEAN, "pid": INTEGER,
            "started_at": NUMBER, "busy_with": BUSY_WITH,
            "last_session": maybe(SESSION),
            "mode": maybe(STRING), "network": NETWORK, "model": maybe(STRING),
            "thinking_effort": maybe(STRING),
            "modes": {"type": "array", "items": row("mode"),
                      "description": "the modes, least to most permissive"},
            "networks": rows("network", "the network settings, least to most permissive"),
            "default_model": maybe(STRING),
            "default_workspace": STRING,
            "commands": {"type": "object", "additionalProperties": STRING},
            "init_request": STRING,
            "features": {**STRINGS, "description": "optional capabilities this "
                         "server supports within the current protocol"},
        },
    ),
    "server/status": message(
        "The effective capabilities for the current session or defaults. Verify makes free endpoint checks.",
        {"source": SOURCE, "session": SESSION, "draft": RUNS_WITH, "verify": BOOLEAN, "engine": STRING,
         "terminal": {"type": "boolean", "description": "Return the user-facing table instead of the row objects."}},
        required=("source",), stamp_source=True, timeout_seconds=30,
        reply={"core": rows("capability", "Essential for work"),
               "extensions": rows("capability", "Optional or connected"),
               "verified": BOOLEAN, "terminal": STRING},
    ),
    "server/health": message(
        "Run the isolated local doctor. Only diagnostics is the shareable bundle.",
        {"source": SOURCE, "workspace": STRING}, required=("source",), stamp_source=True,
        timeout_seconds=50,
        reply={
            "checks": {"type": "array", "items": {
                "type": "object", "additionalProperties": False, "properties": {
                    "capability_id": STRING, "title": STRING,
                    "status": one_of("ok", "note", "blocked"), "detail": STRING,
                    "remedy_id": maybe(STRING), "remedy": maybe(STRING),
                    "measurements": {"type": "object", "additionalProperties": {
                        "type": ["integer", "boolean", "string"]}},
                },
            }},
            "diagnostics": STRING,
        },
    ),
    "server/about": message(
        "The running engine, installation and license texts.",
        {"source": SOURCE}, required=("source",), stamp_source=True,
        reply={"version": STRING, "build": STRING, "engine": STRING, "home": STRING,
               "owners": {"type": "object", "properties": {"cli": BOOLEAN, "desktop": BOOLEAN}},
               "development": BOOLEAN, "license": STRING, "notices": STRING},
    ),
    "server/stop": message(
        "Stop the server; while anything runs it says what, unless forced. "
        "A restart is refused to a client of an older protocol or release.",
        {"force": BOOLEAN, "reason": one_of("stopped", "restart"),
         "version": {**STRING, "description": "the client's release: a "
                     "restart asked by an older one is refused"}},
        reply={"stopping": BOOLEAN, "busy_with": BUSY_WITH},
        changes=True,
    ),
    "session/start": message(
        "Create an idle session, optionally with pinned offline confinement.",
        {"title": STRING, "source": SOURCE, **CONFINED_SESSION,
         **POLICY_REQUEST_FIELDS, **FORK_REQUEST_FIELDS},
        required=("title", "source"),
        reply={"session": SESSION},
        changes=True,
    ),
    "session/send": message(
        "Start a session or send with a legacy client. While a question is "
        "open, this message requires its reply_to id.",
        {
            "title": {**STRING, "description": "initial title for a new session"},
            "text": STRING, "session": maybe(SESSION),
            "mode": maybe(STRING), "network": maybe(NETWORK), "model": maybe(STRING), "source": SOURCE,
            "reply_to": {**maybe(STRING), "description": "the open ask's id: "
                         "this text answers it"},
            "workspace": {**maybe(STRING), "description": "a new session's "
                          "folder"},
            "when_busy": one_of("steer", "queue"),
            "choice": {**STRING, "description": "one of the open ask's "
                       "`choices`, as picked at its box"},
            "expected_seq": EXPECTED_SEQ,
            **POLICY_REQUEST_FIELDS,
            **FORK_REQUEST_FIELDS,
        },
        required=("text", "source"),
        reply=ADMITTED,
        changes=True,
    ),
    "session/continue": message(
        "A turn that ended without an answer goes on, with no new message.",
        {"session": SESSION, "source": SOURCE, "expected_seq": EXPECTED_SEQ},
        required=("session", "source"),
        reply=ADMITTED,
        changes=True,
    ),
    "session/stop": message(
        "Stop a session's running turn; what it hadn't taken comes back.",
        {"session": SESSION, "source": SOURCE,
         "turn": STRING, "decline_ask": STRING,
         "expected_seq": EXPECTED_SEQ},
        required=("session", "source"),
        reply={"stopped": BOOLEAN,
               "stopped_descendants": STRINGS,
               "settled": BOOLEAN,
               "withdrawn": {"type": "array", "items": shape(
                   "a message the turn hadn't taken", {
                       "id": STRING, "text": STRING, "source": STRING,
                       "attachments": STRINGS,
                   }, open_to_more=True)},
               **SEQ_ADVANCED_REPLY},
        changes=True,
    ),
    "session/list": message(
        "The sessions, each with its open ask; with `watch`, the opening "
        "snapshot then incremental `upsert`/`remove` diffs as sessions change.",
        {
            "archived": {**maybe(BOOLEAN), "description": "only the archived "
                         "(true), the others (false), or all (null)"},
            "workspace": {**maybe(STRING), "description": "only this folder's"},
            "state": {**maybe(one_of("running", "waiting_for_approval", "waiting", "idle", "failed")),
                      "description": "only sessions in this lifecycle state"},
            "limit": {**maybe({**INTEGER, "minimum": 1, "maximum": 500}),
                      "description": "maximum session summaries returned (1 to 500)"},
            "watch": BOOLEAN,
            "keeps_server_up": KEEPS_SERVER_UP,
        },
        reply={"sessions": rows("session", "one row a session")},
        stream=SESSION_LIST_STREAM,
    ),
    "session/wait_sessions": message(
        "Wait at zero polling cost until one or more watched sessions advance "
        "past their after_seq cursor or reach a settled turn state.",
        {
            "sessions": {
                "type": "array",
                "minItems": 1,
                "items": {
                    "type": "object",
                    "properties": {
                        "session_id": SESSION,
                        "after_seq": maybe({**INTEGER, "minimum": 0}),
                    },
                    "required": ["session_id"],
                    "additionalProperties": False,
                },
                "description": "sessions and last-seen event sequence cursors",
            },
            "wait_for": one_of("turn_settled", "any_event"),
            "timeout_seconds": {
                **NUMBER,
                "minimum": 0,
                "maximum": 3600,
                "description": "maximum seconds to wait before returning timed_out=true",
            },
            "keeps_server_up": KEEPS_SERVER_UP,
            "allow_missing": {
                **BOOLEAN,
                "description": "when true (used on reconnect), missing sessions return status deleted instead of failing the request",
            },
        },
        required=("sessions",),
        reply={
            "timed_out": BOOLEAN,
            "ready": {
                "type": "array",
                "items": shape("a session that satisfied the wait condition", {
                    "session_id": SESSION,
                    "status": one_of(
                        "answered", "blocked_on_approval", "waiting_for_approval",
                        "stopped", "failed", "running", "idle", "deleted",
                    ),
                    "seq": {**INTEGER, "minimum": 0},
                    "last_actor": maybe(ACTOR),
                    "reply": maybe(PUBLIC_REPLY),
                    "pending_ask": PENDING_ASK,
                    "git_state": maybe({"type": "object", "additionalProperties": True}),
                    "git_state_error": maybe(STRING),
                    "usage": TURN_USAGE,
                    "events": RECORD_ROWS,
                }),
                "description": "sessions that matched the wait condition",
            },
        },
        timeout_seconds=310,
    ),
    "session/deliveries": message(
        "Delivery status of the named messages in this session.",
        {"session": SESSION, "ids": {**STRINGS, "maxItems": 100}, "source": STRING},
        required=("session", "ids"),
        reply={"deliveries": {"type": "object", "additionalProperties":
                              one_of("queued", "delivered", "done", "withdrawn")}},
        stamp_source=True,
    ),
    "session/read": message(
        "A session's records: those after a seq, or the newest `limit` "
        "(null: all; 0: none), before `before`; and what its next turn runs "
        "with.",
        {"session": SESSION, "after": INTEGER, "limit": maybe(INTEGER),
         "before": maybe(INTEGER)},
        required=("session",),
        reply={"records": RECORD_ROWS, "earlier_count": INTEGER,
               "tail_seq": {**INTEGER, "minimum": 0},
               "status": one_of(
                   "answered", "blocked_on_approval", "waiting_for_approval",
                   "stopped", "failed", "running", "idle",
               ),
               "reply": maybe(PUBLIC_REPLY),
               "runs_with": RUNS_WITH, "effective_pins": EFFECTIVE_PINS,
               "usage": TURN_USAGE, "pending_ask": PENDING_ASK,
               "context": CONTEXT_METER},
    ),
    "session/watch": message(
        "A session's records after a seq, then each new one as it comes.",
        {"session": SESSION, "after": INTEGER, "limit": maybe(INTEGER),
         "keeps_server_up": KEEPS_SERVER_UP, "draft_deltas": BOOLEAN},
        required=("session",),
        stream={"record": RECORD, "settled": SETTLED,
                "draft": shape("the current model step as it streams", {
                    "step": INTEGER, "text": STRING, "reasoning": INTEGER,
                    "reasoning_text": STRING, "calls": STRINGS,
                }),
                "draft_delta": shape("an incremental update to the current streaming model step", {
                    "step": INTEGER, "offset": INTEGER, "delta": STRING,
                    "reasoning": INTEGER, "reasoning_delta": STRING, "calls": STRINGS,
                }),
                "withdrawn": OBJECT, "earlier_count": INTEGER,
                "context": CONTEXT_METER, "bye": STRING},
    ),
    "session/mark_seen": message(
        "Mark a session read up to a seq, for the lists' news marks.",
        {"session": SESSION, "seq": {**INTEGER, "minimum": 0}},
        required=("session", "seq"),
        changes=True,
    ),
    "session/rename": message(
        "Give a session a title.",
        {"session": SESSION, "title": STRING},
        required=("session", "title"),
        changes=True,
    ),
    "session/archive": message(
        "Hide one session or a finished lifecycle branch, keeping its history and checkouts.",
        {"session": SESSION, "branch": BOOLEAN}, required=("session",),
        changes=True,
    ),
    "session/unarchive": message(
        "Bring one session or a lifecycle branch back to the list.",
        {"session": SESSION, "branch": BOOLEAN}, required=("session",),
        changes=True,
    ),
    "session/delete": message(
        "Delete a session: its files to the desktop's trash or ZERO's.",
        {"session": SESSION}, required=("session",),
        reply={"trash": STRING},
        changes=True,
    ),
    "session/user_messages": message(
        "The user's own messages on a session's current branch that start a "
        "turn, newest first: where a rewind or a fork begins.",
        {"session": SESSION}, required=("session",),
        reply={"messages": {"type": "array", "items": shape(
            "one of the user's messages", {
                "seq": INTEGER, "time": STRING, "text": STRING,
                "attachments": STRINGS,
            })}},
    ),
    "session/rewind": message(
        "Go back to before one of the user's messages: what came after it is "
        "left behind, kept in the log, and the files and memory stay as they "
        "are. Refused while a turn runs or waits.",
        {"session": SESSION,
         "seq": {**INTEGER, "description": "the user's message's seq, one of "
                 "session/user_messages'"}},
        required=("session", "seq"),
        reply={"rewind": {**RECORD, "description": "the rewind's record"},
               "text": {**STRING, "description": "the message's text, for "
                        "the input"}},
        changes=True,
    ),
    "session/fork": message(
        "A new session from a session's conversation, up to before one of the "
        "user's messages or all of it, its records copied as they are; the "
        "same workspace, mode, network and model. The session goes on untouched.",
        {"session": SESSION,
         "seq": {**INTEGER, "description": "the user's message's seq, one of "
                 "session/user_messages'; none: all of the conversation, its "
                 "last turn ended"},
         "fork_seq": {**INTEGER, "minimum": 1, "description": "inclusive "
                      "record seq to fork through"},
         "source": SOURCE},
        required=("session",),
        reply={"session": {**row("session"), "description": "the new "
                           "session's row"},
               "text": {**STRING, "description": "the message's text, for "
                        "the new session's input; empty for all of it"}},
        changes=True,
    ),
    "session/set": message(
        "Change a session's mode, network, model, workspace, thinking effort or utility "
        "from its next turn.",
        {"session": SESSION, "mode": STRING, "network": NETWORK, "model": STRING,
         "workspace": STRING, "confinement": CONFINEMENT,
         "budget_weighted_tokens": maybe({**INTEGER, "minimum": 1}),
         "timeout_seconds": maybe({**NUMBER, "exclusiveMinimum": 0}),
         "writable_paths": maybe(STRINGS),
         **POLICY_REQUEST_FIELDS,
         "source": SOURCE, "expected_seq": EXPECTED_SEQ},
        required=("session",),
        reply={"set": {"type": "object",
                       "additionalProperties": {
                           "anyOf": [STRING, BOOLEAN, INTEGER, NUMBER, STRINGS, {"type": "null"}],
                       },
                       "description": "what was set, by name"},
               "effective_pins": EFFECTIVE_PINS,
               "next_turn": {**BOOLEAN, "description": "a running or waiting "
                             "turn holds the old values"},
               "feedback": {**STRINGS, "description": "effort resets or availability"},
               **SEQ_ADVANCED_REPLY},
        changes=True,
        stamp_source=True,
    ),
    "setting/list": message(
        "ZERO's settings, each with its value, and what is wrong with "
        "config.toml (null: nothing).",
        reply={"settings": {"type": "array", "items": SETTING},
               "error": maybe(STRING)},
    ),
    "setting/set": message(
        "Write one of ZERO's settings to config.toml (an app's own table, "
        "the full screen's [tui], is the app's).",
        {"name": STRING, "value": ANY}, required=("name", "value"),
        reply={"set": OBJECT},
        changes=True,
    ),
}
# A distinct wire name makes older servers refuse new submissions before admission.
MESSAGES["session/send"]["fields"]["require_registration_id"] = {
    **STRING,
    "description": "For a pinned OAuth turn, the account that verified the tool effort.",
}
MESSAGES["session/submit"] = {
    **copy.deepcopy(MESSAGES["session/send"]),
    "about": "Submit a message. Only reply_to answers a question. Other messages "
             "queue while the session waits for a reply.",
}
MESSAGES["session/submit"]["fields"]["require_settings"] = {
    **shape("Submit only to an idle session with these exact pins", CONFINED_SESSION),
    "required": ["mode", "model", "workspace", "thinking_effort"],
    "additionalProperties": False,
}
MESSAGES["session/submit"]["fields"]["require_registration_id"] = {
    **STRING,
    "description": "For a pinned OAuth turn, the account that verified the tool effort.",
}


def protocol_files(root):
    """Return sorted `components/*/protocol.json` paths under `root`."""
    parent = Path(root) / "components"
    if not parent.is_dir():
        return []
    return [
        path for path in sorted(parent.glob("*/protocol.json"))
        if not path.parent.name.startswith((".", "_"))
    ]


def _merge_field_extension(target, field_name, ext):
    if field_name in target and isinstance(ext, dict) and isinstance(
        target[field_name], dict
    ):
        existing = target[field_name]
        if "enum" in ext and "enum" in existing:
            merged = list(existing["enum"])
            for value in ext["enum"]:
                if value not in merged:
                    merged.append(value)
            existing["enum"] = merged
            return
        if "properties" in ext and "properties" in existing:
            for key, schema in ext["properties"].items():
                existing["properties"][key] = copy.deepcopy(schema)
            return
    target[field_name] = copy.deepcopy(ext)


def load_protocol_files(root, *, defs=DEFS, rows=ROWS, messages=MESSAGES):
    """Load pure-data component `protocol.json` files into `defs`, `rows`,
    and `messages` without importing component code."""
    deferred = []
    for path in protocol_files(root):
        data = json.loads(path.read_text(encoding="utf-8"))
        for name, schema in (data.get("defs") or {}).items():
            defs[name] = copy.deepcopy(schema)
        for name, schema in (data.get("rows") or {}).items():
            rows[name] = copy.deepcopy(schema)
        for name, spec in (data.get("messages") or {}).items():
            if "extends" in spec:
                deferred.append((name, spec))
                continue
            messages[name] = message(
                spec["about"],
                copy.deepcopy(spec.get("fields")),
                required=tuple(spec.get("required") or ()),
                reply=copy.deepcopy(spec.get("reply")),
                stream=copy.deepcopy(spec.get("stream")),
                changes=bool(spec.get("changes", False)),
                timeout_seconds=spec.get("timeout_seconds", 30),
                stamp_source=bool(spec.get("stamp_source", False)),
            )
        for row_name, extensions in (data.get("row_extensions") or {}).items():
            props = rows[row_name]["properties"]
            for field_name, ext in extensions.items():
                _merge_field_extension(props, field_name, ext)
        for msg_name, ext in (data.get("message_extensions") or {}).items():
            target = messages[msg_name]
            for field_name, schema in (ext.get("fields") or {}).items():
                _merge_field_extension(target["fields"], field_name, schema)
            if extra_req := ext.get("required"):
                req = list(target["required"])
                for field_name in extra_req:
                    if field_name not in req:
                        req.append(field_name)
                target["required"] = tuple(req)
            for reply_key, schema in (ext.get("reply") or {}).items():
                _merge_field_extension(target["reply"], reply_key, schema)
            if ext.get("stream") and isinstance(target.get("stream"), dict):
                for stream_key, schema in ext["stream"].items():
                    _merge_field_extension(target["stream"], stream_key, schema)
    # Resolve `extends` after all message_extensions so derived ops inherit them.
    for name, spec in deferred:
        base = copy.deepcopy(messages[spec["extends"]])
        base["about"] = spec.get("about", base["about"])
        for field_name, schema in (spec.get("fields") or {}).items():
            _merge_field_extension(base["fields"], field_name, schema)
        if extra_req := spec.get("required"):
            req = list(base["required"])
            for field_name in extra_req:
                if field_name not in req:
                    req.append(field_name)
            base["required"] = tuple(req)
        for reply_key, schema in (spec.get("reply") or {}).items():
            _merge_field_extension(base["reply"], reply_key, schema)
        if "changes" in spec:
            base["changes"] = bool(spec["changes"])
        if "timeout_seconds" in spec:
            base["timeout_seconds"] = spec["timeout_seconds"]
        if "stamp_source" in spec:
            base["stamp_source"] = bool(spec["stamp_source"])
        messages[name] = base


load_protocol_files(Path(__file__).resolve().parent.parent)

# Re-exported from component `protocol.json` definitions for callers and tests.
MODEL_FAILURE = DEFS["model_failure"]
MODEL_FAILURE_REF = {"$ref": "#/$defs/model_failure"}
COMMAND_FIELDS = DEFS["command_fields"]["properties"]

# The messages that change something, each carrying an id run once
CHANGING = tuple(name for name, spec in MESSAGES.items() if spec["changes"])


def request(name, /, **fields):
    """A request as a client sends it; ValueError for a message or a field
    the protocol doesn't have. (`name` only by place: a field may be called
    name.)"""
    if name not in MESSAGES:
        raise ValueError(f"no message {name!r} in ZERO's protocol")
    known = {**MESSAGES[name]["fields"], **EVERY_REQUEST}
    unknown = [field for field in fields if field not in known]
    if unknown:
        raise ValueError(f"{name} takes no {', '.join(unknown)}")
    return {"message": name, **fields}


def busy_text(busy):
    """'1 turn and 2 jobs are running', from busy_with()'s reasons."""
    labels = (
        ("turns", "turn", "turns"),
        ("queued", "queued message", "queued messages"),
        ("jobs", "job", "jobs"),
        ("terminals", "terminal", "terminals"),
        ("dictation", "dictation", "dictations"),
        ("speech", "speech request", "speech requests"),
        ("workschemes", "orchestration", "orchestrations"),
        ("model_sign_in", "model sign-in", "model sign-ins"),
        ("mcp_sign_in", "MCP sign-in", "MCP sign-ins"),
        ("sign_in", "computer sign-in", "computer sign-ins"),
        ("observing", "observer", "observers"),
    )
    parts = []
    total = 0
    for name, one, many in labels:
        count = len(busy.get(name, ()))
        if count:
            total += count
            parts.append(f"{count} {one if count == 1 else many}")
    unknown = sum(len(values) for name, values in busy.items()
                  if name not in {entry[0] for entry in labels})
    if unknown:
        total += unknown
        parts.append(f"{unknown} other " + ("operation" if unknown == 1 else "operations"))
    if not parts:
        return "nothing is running"
    text = parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]
    return f"{text} {'is' if total == 1 else 'are'} running"
