"""ZERO's plain commands: everything a caller does, a person or another
agent, each sending one of the protocol's messages (protocol/messages.py).
A message only a screen needs has no command; NO_COMMAND says why.

    zero agent start MESSAGE · send ID MESSAGE · list · read ID · stop ID · archive ID · wait ID... · board ACTION
    zero session send TEXT [--session ID] [--cd DIR] [--thinking-effort E]
        [--json | --events]
    zero session list [--archived | --all] [--cd DIR] [--watch]
    zero session read ID · watch ID · stop ID · continue ID
    zero session search [WORDS] [--session ID] [--around N] [--count N]
    zero session rename ID TITLE · archive ID · unarchive ID · delete ID
    zero session set ID [--mode M] [--model M] [--cd DIR] [--thinking-effort E]
    zero job list [--session ID] · job stop JOB
    zero system-prompt list · show · set · diff · reset · render
    zero computer status [--session ID] · computer resume ID [--cancel]
    zero computer close [ID] [--surface browser|virtual|all]
    zero grant list ID · grant forget ID GRANT
    zero model list · model window MODEL [TOKENS | --reset] ·
        model features MODEL [--test] · model server list ·
        probe NAME · connect NAME --model M [--url URL] [--key-stdin] ·
        disconnect NAME
    zero credentials status · credentials list · credentials answer SESSION
    zero setting list · setting set NAME VALUE
    zero mcp list · mcp get NAME · mcp remove NAME · mcp add NAME [--url URL]
        [--header K=V] [--env K=V] [--cwd DIR] [--tools T,…] [--from AGENT]
        [-- COMMAND ARGS…] (mcp serve is main.py's)
    zero server hello · server stop (main.py's, with server status and server run)

How a message becomes a command:
- Its name is its message's: a family (a noun), then the action; `zero
  session stop ID` sends `session/stop`. A shortcut sends one of its
  family's messages. `zero -p TEXT` is short for `zero
  session send TEXT`.
- A session, a job or a server comes first, by its id or the start of it.
- The message's other fields are flags by their names; the workspace is
  `--cd`, as /cd is in the full screen.
- A long text is the argument, or `-` to read it from stdin. A key never is
  an argument (shell history and `ps` would show it): `--key-stdin` reads it.
- Output is lines for a person; `--json` prints the server's reply as one JSON
  object, an error included ({"ok": false, "error": ...}). The streams
  (`session watch`, `session list --watch`) print one JSON object a line.
- Exit 0 done, 1 not (the error on stderr), 2 a question waits.

`session send` and `session continue` print the answer to the message they sent.
`--json` adds its outcome, ask, tokens and seconds. `--events` follows the
session until it settles, and `--no-wait` returns the session id immediately.
"""

import argparse
import base64
import json
import sys
import time
import webbrowser
from contextlib import suppress
from datetime import datetime
from pathlib import Path

from apps.cli import agents
from client import render, session_list
from client.commands import network_flag
from client.connection import NotRunning, ProtocolError
from client.render import duration, jobs_text
from client.result import Result, still_running_line
from client.timeline import Timeline, check_duration
from operating_system import audio
import paths as home_paths

NAME = "ZERO"
# The families main.py hands here; `server` is main.py's own
FAMILIES = ("agent", "session", "project", "attachment", "job", "grant", "model",
            "setting", "mcp", "credentials", "computer", "transcribe", "speak", "system-prompt")
# The messages with no command, and why: what only a screen needs
NO_COMMAND = {
    "session/pin": "Pinning is a session list gesture.",
    "session/reorder": "Only the interactive lists move sessions.",
    "project/reorder": "Only the interactive lists move projects.",
    "session/deliveries": "a browser checks its outstanding submissions on reconnect",
    "session/submit": "session send uses this when addressing an existing session",
    "session/send_with_attachments": (
        "wire variant used when starting a session with attachments"
    ),
    "session/submit_with_attachments": (
        "wire variant used when submitting to an existing session with attachments"
    ),
    "attachment/upload": "chunked attachment upload used by apps and clients",
    "attachment/read": "chunked attachment read used by apps and clients",
    "dictation/start": "live browser/TUI microphone dictation session start",
    "dictation/chunk": "live browser/TUI microphone audio chunk streaming",
    "dictation/stop": "live browser/TUI microphone dictation stop",
    "dictation/cancel": "live browser/TUI microphone dictation cancel",
    "dictation/watch": "live browser/TUI dictation event stream",
    "speech/synthesize": "zero speak and browser/TUI Listen invoke speech synthesis",
    "speech/stop": "the Workbench and TUI interrupt live Auto-speak playback",
    "media/transcribe": "zero transcribe invokes direct file transcription",
    "computer/preview": "an in-memory preview of an isolated computer",
    "computer/focus_sign_in": "return to the private human window",
    "board/feed": "a human observer's view across an agent tree",
    "terminal/open": "admit the human's checkout terminal",
    "terminal/host": "single-use desktop and web terminal host connection",
    "terminal/watch": "multiplex a document's terminal output",
    "terminal/ack": "the renderer releases terminal output",
    "terminal/input": "keyboard input captured by the workbench",
    "terminal/resize": "the terminal follows its pane",
    "terminal/close": "the workbench releases its host terminal",
    "workspace/checkout": "the terminal's server-selected checkout",
    "workspace/tree": "the workspace file browser",
    "workspace/read": "file preview and editor",
    "workspace/save": "file editor with a checked revision",
    "workspace/diff": "Git comparisons in the workbench",
    "workspace/stage": "stage or unstage a hunk in the workbench",
    "workspace/list": "folders for a screen's workspace picker",
    "prompts/validate": "live editing feedback in System Prompts",
    "skills/orchestration/list": "list and inspect orchestration skills",
    "skills/orchestration/save": "save an edited orchestration skill",
    "skills/list": "installed skills for a screen's slash-command completion",
    "server/update": "zero update owns discovery, detached handoff and recovery",
    "server/status": "zero status reads the capability report",
    "server/health": "zero doctor runs the same checks offline",
    "server/about": "the About view for workbench and terminal clients",
    "server/authorize": "the HTTP door checks its client's control access",
    "model/window/set": "model window MODEL [TOKENS | --reset] sets or resets a "
                        "model's window",
    "model/picker/set": "display preferences for the interactive model pickers",
    "model/server/key/set": "masked credential settings shared by the apps",
    "model/server/test": "a separate model test confirmed in the settings apps",
    "model/server/login_start": "zero model login starts and follows the sign-in",
    "model/server/login_status": "zero model login follows its sign-in",
    "model/server/login_cancel": "Ctrl+C in zero model login cancels its sign-in",
    "model/server/login_complete": "zero model login --manual supplies the pasted callback",
    "model/server/logout": "zero model logout signs out the selected server",
    "model/server/account/list": "zero model accounts lists the saved accounts",
    "model/server/account/use": "zero model accounts --use selects an account",
    "mcp/login_start": "zero mcp login starts and follows the MCP server sign-in",
    "mcp/login_status": "zero mcp login follows its MCP server sign-in",
    "mcp/login_cancel": "Ctrl+C in zero mcp login cancels its MCP server sign-in",
    "mcp/login_complete": "zero mcp login --manual supplies the pasted callback",
    "session/mark_seen": "a person's read mark, which the full screen sends for what "
                    "it has shown; a caller reads a session with session read",
    "session/user_messages": "session rewind ID, with no SEQ, lists them, the "
                             "numbers session rewind and session fork take",
}
THINKING_EFFORT_HELP = "a native thinking effort, or default to use the model's default"
MODES_HELP = "the mode (/mode in zero lists them)"


# ------------------------------------------------------------- readers


def match_session(sessions, sid):
    """An ID prefix, or the last active session regardless of sidebar position."""
    if sid is None:
        return max(sessions, default=None,
                   key=lambda row: (row.get("updated_at", 0), row.get("created_at", 0)))
    matches = [s for s in sessions if s["id"].startswith(sid)]
    if len(matches) != 1:
        found = "no session" if not matches else f"{len(matches)} sessions"
        raise LookupError(f"{found} matching {sid!r}")
    return matches[0]


def read_session(server, sid=None):
    """A session's row (its open ask included) and its whole log, from the
    server. `server`: a Connection, or anything with sessions() and history()."""
    info = match_session(server.sessions(), sid)
    if info is None:
        return None, []
    return info, server.history(info["id"], limit=None)[0]


def history_text(info, records, working=True, runs_with=None, context=None, usage=None):
    """A session's transcript as text: its row, what its next turn runs
    with (`runs_with`, the server's word, where given), its context's meter
    (`context`, likewise) and its records."""
    lines = [
        f"{info['id']}  {info['state']}  {info['mode']}  {info.get('network', '?')}  "
        f"{info['model']}  {info['workspace']}",
    ]
    if runs_with:
        lines.insert(1, f"thinking {runs_with.get('thinking_effort')}")
    if meter := render.meter_text(context):
        lines.insert(1, meter)
    if usage:
        lines.insert(1, usage["summary"])
    lines.extend((session_list.row_title(info), ""))
    started = None
    restarts = 0
    entries = render.entries
    for record in records:
        kind = entries.entry_type(record)
        fields = entries.fields_of(record)
        if record.get("audience") == "model":
            restarts += fields.get("kind") == "restarted"
            continue
        clock = datetime.fromisoformat(record["time"]).strftime("%H:%M:%S")
        if kind in ("sessions/history", "sessions/history_end") and fields.get("text"):
            lines.append(f"{clock}  {fields['text']}")
        elif kind == "sessions/header" and fields.get("note"):
            lines.append(f"--- {fields['note']} ---")
        elif kind in entries.NOTE_TYPES and fields.get("kind") in (
            "restarted", "upgraded", "effort_selection"
        ):
            lines.append(f"--- {fields['text']} ---")
            restarts += fields.get("kind") == "restarted"
        elif entries.is_turn_input(record):
            if not fields.get("steer"):
                started, restarts = record["time"], 0
            mark = " (steer)" if fields.get("steer") else ""
            # A background job's notice isn't the user's
            who = record.get("sender_name") or render.who(fields.get("source"))
            who = "you" if who == "You" else who
            lines.append(f"{clock}  {who}{mark}  {entries.message_text(record)}")
            for item in render.attachment_lines(record):
                lines.append(f"          [attachment] {item}")
        elif kind == "chat/assistant_reply":
            for item in render.attachment_lines(record):
                lines.append(f"          [attachment] {item}")
        elif kind == "tools/result":
            for item in render.attachment_lines(record):
                lines.append(f"          [attachment] {item}")
            for line in render.search_suggestion_lines(record):
                lines.append(f"          {line}")
        elif kind == "sessions/ask":
            reason = fields.get("reason") or ""
            asked = (f"asks: {fields['command']}"
                     + (f" ({reason})" if reason else ""))
            lines.append(f"{clock}  {NAME}  {asked}")
        elif kind == "sessions/answer":
            label = render.interaction_label(record)
            lines.append(f"{clock}  {label}  {fields.get('text', '')}")
        elif kind in render.COMPACTION_RECORDS:
            lines.append(f"--- {render.compaction_text(record)} ---")
        elif kind == "sessions/rewind_note":
            lines.append(f"--- {render.rewind_text(record)} ---")
        elif kind == "sessions/turn_end":
            lines.append(f"{clock}  {NAME}  {ending(record, started, restarts)}")
    ask = info.get("ask")
    if working and ask is not None:
        age = waited(datetime.now().astimezone() - datetime.fromtimestamp(
            ask["created_at"]
        ).astimezone())
        lines.append(f"          {NAME}  (waiting {age} for your answer)")
    elif working and info["state"] in ("running", "waiting"):
        lines.append(f"          {NAME}  (working on it)")
    return "\n".join(lines)


def waited(delta):
    minutes = int(delta.total_seconds() // 60)
    if minutes < 1:
        return "under a minute"
    if minutes < 120:
        return f"{minutes} minute{'' if minutes == 1 else 's'}"
    return f"{minutes // 60} hours"


def show(server, sid=None):
    """A session's questions and answers, from its log, then its jobs."""
    info, records = read_session(server, sid)
    if info is None:
        return "No sessions yet."
    text = history_text(info, records)
    jobs = server.jobs(info["id"])
    if jobs:
        text += "\n\njobs:\n" + jobs_text(jobs)
    return text


def list_sessions(server, sessions=None):
    lines = []
    for info in server.sessions() if sessions is None else sessions:
        clock = datetime.fromtimestamp(info["updated_at"]).astimezone()
        mark = "  (a question waits)" if info.get("ask") else ""
        pin = "  (pinned)" if info.get("pinned") and not info.get("archived") else ""
        lines.append(
            f"{info['id']}  {info['state']}  {info['mode']}  {info.get('network', '?')}  "
            f"{clock:%Y-%m-%d %H:%M}  {info['workspace']}  "
            f"{session_list.row_title(info)}{pin}{mark}"
        )
    return "\n".join(lines) if lines else "No sessions yet."


def ending(record, started=None, restarts=0):
    """The answer, or how the turn ended without one."""
    fields = render.entries.fields_of(record) if "entry" in record else record
    if fields["outcome"] == "answered":
        return f"{fields.get('answer', '')}  ({duration(record, started, restarts)})"
    why = fields.get("detail")
    if fields.get("error"):
        why = fields["error"].strip().splitlines()[-1]
    text = f"({fields['outcome']}: {why})" if why else f"({fields['outcome']})"
    if started and restarts:
        text += f"  ({duration(record, started, restarts)})"
    return text


# ------------------------------------------------------- send and follow


def text_of(value, stdin=None):
    """A long text: the argument, or stdin for `-`."""
    if value == "-":
        return (stdin or sys.stdin).read()
    return value


def follow(connection, sid, after, args, out, message_id=None, *, timeout_seconds=None):
    """Follow a session from `after` until it settles: the answer, the
    result object (`--json`) or every event (`--events`). Exits 0 answered,
    1 for failure, 2 when a question waits."""
    as_json = getattr(args, "json", False)
    events = getattr(args, "events", False)
    result = Result(sid, None if events else message_id)
    deadline = None if timeout_seconds is None else time.monotonic() + float(timeout_seconds)
    with connection.watch(sid, after=after) as stream:
        conn = getattr(stream, "conn", None)
        if deadline is not None and conn is not None:
            rem = deadline - time.monotonic()
            if rem <= 0:
                if as_json:
                    out(json.dumps(result.as_json(), ensure_ascii=False))
                elif not events:
                    out("(running)")
                return 1
            conn.settimeout(max(rem, 0.001))
        try:
            for event in stream:
                if events:
                    out(json.dumps(event, ensure_ascii=False))
                if not result.add(event):
                    if deadline is not None and conn is not None:
                        rem = deadline - time.monotonic()
                        if rem <= 0:
                            raise TimeoutError
                        conn.settimeout(max(rem, 0.001))
                    continue
                if message_id and not result.delivered and result.last is None:
                    delivery = connection.deliveries(sid, [message_id]).get(message_id)
                    if delivery == "withdrawn":
                        result.last = {"outcome": "withdrawn"}
                        result.ask = None
                if as_json:
                    extra = {}
                    read_fn = getattr(connection, "read", None)
                    if callable(read_fn):
                        try:
                            extra = read_fn(sid, limit=0)
                        except (ProtocolError, NotRunning):
                            extra = {}
                    out(json.dumps(result.as_json(extra=extra), ensure_ascii=False))
                elif not events:
                    if result.ask is not None:
                        if result.ask.get("kind") == "sign_in":
                            out(result.ask.get("why") or "Private sign-in is waiting.")
                            out(f"When ready, run zero computer resume {sid} [--cancel].")
                        else:
                            out(render.ask_line(result.ask))
                            offered = "|".join(result.ask.get("choices") or ())
                            out(f"Answer with: zero -p [TEXT] --session {sid}"
                                f" --reply-to {result.ask['id']}"
                                + (f" [--choice {offered}]" if offered else ""))
                    elif result.last is None:
                        out("(nothing ran)")
                    else:
                        out(ending(result.last))
                    for item in result.attachments:
                        out(f"[attachment] {render.attachment_line(item)}")
                    for suggestion in result.search_suggestions:
                        links = suggestion.get("links") or ()
                        if links:
                            parts = [
                                f"{link['label']} ({link['url']})" for link in links
                            ]
                            out("Search suggestions: " + " · ".join(parts))
                        elif suggestion.get("queries"):
                            out("Search queries: " + " · ".join(suggestion["queries"]))
                    line = still_running_line(result.still_running)
                    if line:
                        out(line)
                return result.exit_code()
        except TimeoutError:
            if as_json:
                extra = {}
                read_fn = getattr(connection, "read", None)
                if callable(read_fn):
                    try:
                        extra = read_fn(sid, limit=0)
                    except (ProtocolError, NotRunning):
                        extra = {}
                out(json.dumps(result.as_json(extra=extra), ensure_ascii=False))
            elif not events:
                out("(running)")
            return 1
    raise NotRunning("ZERO's watch ended before the session settled")


def stage_attachments(connection, items, *, force=False):
    """Stage local file paths via `attachment/add` and return their ids."""
    ids = []
    for raw in items or ():
        resolved = str(Path(raw).expanduser().resolve())
        meta = connection.add_attachment(resolved, allow_over_limit=force)
        ids.append(meta["attachment_id"])
    return ids


def print_turn(connection, args, workspace, out=print):
    """Send a message and follow the session until it settles."""
    sid, after = None, 0
    reply_to = getattr(args, "reply_to", None)
    if args.session is not None:
        info = match_session(connection.sessions(), args.session)
        sid = info["id"]
        records, _ = connection.history(sid, limit=1)
        after = records[-1]["seq"] if records else 0
    text = text_of(args.p) if args.p is not None else ""
    attachment_ids = stage_attachments(
        connection, getattr(args, "attach", ()),
        force=bool(getattr(args, "force", False)),
    )
    if not text and not attachment_ids and not getattr(args, "choice", None):
        raise ValueError("send needs TEXT or --attach PATH")
    options = {"session": sid, "mode": args.mode, "model": args.model,
               "workspace": workspace, "reply_to": reply_to}
    if (network := getattr(args, "network", None)) is not None:
        options["network"] = network
    if (effort := getattr(args, "thinking_effort", None)) is not None:
        options["thinking_effort"] = effort
    if (project_id := getattr(args, "project", None)) is not None:
        options["project_id"] = project_id
    if attachment_ids:
        options["attachments"] = attachment_ids
    if getattr(args, "when_busy", None):
        options["when_busy"] = args.when_busy
    if getattr(args, "choice", None):
        options["choice"] = args.choice
    if (worktree := getattr(args, "worktree", None)) is not None:
        options["worktree"] = worktree
    if (fork_sid := getattr(args, "fork_session_id", None)) is not None:
        options["fork_session_id"] = session_id(connection, fork_sid)
    if (fork_seq := getattr(args, "fork_seq", None)) is not None:
        options["fork_seq"] = fork_seq
    if (writable_paths := getattr(args, "writable_paths", None)):
        options["writable_paths"] = [
            str(Path(path).expanduser().resolve()) for path in writable_paths
        ]
    if (subagents := getattr(args, "subagents", None)) is not None:
        options["subagents"] = parse_cli_boolean(subagents, name="subagents")
    if (subagent_model := getattr(args, "subagent_model", None)) is not None:
        options["subagent_model"] = subagent_model.strip() or None
    if (subagent_effort := getattr(args, "subagent_effort", None)) is not None:
        options["subagent_effort"] = subagent_effort.strip() or None
    if (skills := getattr(args, "skills", None)):
        options["skills"] = list(skills)
    if (ask_policy := getattr(args, "ask_policy", None)) is not None:
        options["ask_policy"] = ask_policy
    if (budget := getattr(args, "budget_weighted_tokens", None)) is not None:
        options["budget_weighted_tokens"] = budget
    timeout_sec = getattr(args, "timeout_seconds", None)
    if (expected_seq := getattr(args, "expected_seq", None)) is not None:
        options["expected_seq"] = expected_seq
    if (request_id := getattr(args, "request_id", None)) is not None:
        options["request_id"] = request_id

    if getattr(args, "no_wait", False) and getattr(args, "json", False):
        submission = {
            "session_id": sid,
            "workspace": workspace if sid is None else None,
            "mode": args.mode,
            "model": args.model,
            "reply_to": reply_to,
            "wait": False,
            "timeout_seconds": timeout_sec,
            "default_ask_policy": None,
        }
        if (network := getattr(args, "network", None)) is not None:
            submission["network"] = network
        if (effort := getattr(args, "thinking_effort", None)) is not None:
            submission["effort"] = effort
        if (project_id := getattr(args, "project", None)) is not None:
            submission["project_id"] = project_id
        if attachment_ids:
            submission["attachments"] = attachment_ids
        if getattr(args, "when_busy", None):
            submission["when_busy"] = args.when_busy
        if getattr(args, "choice", None):
            submission["choice"] = args.choice
        if (worktree := getattr(args, "worktree", None)) is not None:
            submission["worktree"] = worktree
        if (fork_sid := getattr(args, "fork_session_id", None)) is not None:
            submission["fork_session_id"] = options["fork_session_id"]
        if (fork_seq := getattr(args, "fork_seq", None)) is not None:
            submission["fork_seq"] = fork_seq
        if (writable_paths := getattr(args, "writable_paths", None)):
            submission["writable_paths"] = options["writable_paths"]
        if (subagents := getattr(args, "subagents", None)) is not None:
            submission["subagents"] = options["subagents"]
        if (subagent_model := getattr(args, "subagent_model", None)) is not None:
            submission["subagent_model"] = options["subagent_model"]
        if (subagent_effort := getattr(args, "subagent_effort", None)) is not None:
            submission["subagent_effort"] = options["subagent_effort"]
        if (skills := getattr(args, "skills", None)):
            submission["skills"] = list(skills)
        if (ask_policy := getattr(args, "ask_policy", None)) is not None:
            submission["ask_policy"] = ask_policy
        if (budget := getattr(args, "budget_weighted_tokens", None)) is not None:
            submission["budget_weighted_tokens"] = budget
        if (expected_seq := getattr(args, "expected_seq", None)) is not None:
            submission["expected_seq"] = expected_seq
        if (request_id := getattr(args, "request_id", None)) is not None:
            submission["request_id"] = request_id
        receipt, ack = Timeline(connection=connection).submit_with_ack(
            text, **submission,
        )
        if ack.get("status") == "seq_advanced":
            out(json.dumps(ack, ensure_ascii=False))
            return 1
        merged = {
            **ack,
            **receipt,
            "ok": True,
            "session": receipt["session_id"],
        }
        out(json.dumps(merged, ensure_ascii=False))
        return 0

    if timeout_sec is not None:
        check_duration(timeout_sec, allow_zero=False)
    reply = connection.send(text, **options)
    if reply.get("status") == "seq_advanced":
        out(
            json.dumps(reply, ensure_ascii=False)
            if getattr(args, "json", False)
            else f"Session {reply.get('session') or sid} advanced to seq {reply['current_seq']}."
        )
        return 1
    sid = reply["session"]
    if getattr(args, "no_wait", False):
        out(sid)
        return 0
    return follow(
        connection, sid, after, args, out,
        message_id=reply.get("id"), timeout_seconds=timeout_sec,
    )


def _no_wait_json(connection, reply, sid, after):
    """Enrich a `--no-wait --json` reply with canonical §3.2 receipt fields while
    preserving every existing acknowledgment key."""
    meta = {}
    read_fn = getattr(connection, "read", None)
    if callable(read_fn):
        try:
            meta = read_fn(sid, limit=0)
        except (ProtocolError, NotRunning):
            meta = {}
    return {
        **reply,
        "session_id": sid,
        "project_id": meta.get("project_id"),
        "status": meta.get("status", "running"),
        "seq": meta.get("tail_seq", after),
        "effective_pins": meta.get("effective_pins"),
        "reply": meta.get("reply"),
        "pending_ask": meta.get("pending_ask"),
        "git_state": meta.get("git_state"),
        "usage": meta.get("usage"),
        "events": [],
    }


def continue_session(connection, args, out=print):
    """`zero session continue`: the turn goes on, followed until it settles."""
    sid = match_session(connection.sessions(), args.id)["id"]
    records, _ = connection.history(sid, limit=1)
    after = records[-1]["seq"] if records else 0
    reply = connection.continue_session(
        sid,
        expected_seq=getattr(args, "expected_seq", None),
        request_id=getattr(args, "request_id", None),
    )
    if reply.get("status") == "seq_advanced":
        out(
            json.dumps(reply, ensure_ascii=False)
            if getattr(args, "json", False)
            else f"Session {sid} advanced to seq {reply['current_seq']}."
        )
        return 1
    if getattr(args, "no_wait", False):
        if args.json:
            out(json.dumps(_no_wait_json(connection, reply, sid, after), ensure_ascii=False))
        else:
            out(sid)
        return 0
    return follow(connection, sid, after, args, out, message_id=reply.get("id"))


# --------------------------------------------------------------- parser


def json_flag(parser):
    parser.add_argument("--json", action="store_true",
                        help="print the server's reply as one JSON object")


def follow_flags(parser):
    shown = parser.add_mutually_exclusive_group()
    shown.add_argument("--json", action="store_true",
                       help="when it settles, one JSON object: session, "
                            "outcome, answer, ask, tokens, seconds")
    shown.add_argument("--events", action="store_true",
                       help="every event as it comes, one JSON object a line")
    parser.add_argument("--no-wait", action="store_true",
                        help="print the session's id and return at once")


def send_flags(parser):
    """The shared send flags for `session send` and `zero -p`."""
    parser.add_argument("--session", metavar="ID",
                        help="this session (its id or the start of it), not "
                             "a new one")
    parser.add_argument("--mode", help=MODES_HELP)
    network_flag(parser)
    parser.add_argument("--model")
    parser.add_argument("--thinking-effort", "--effort", dest="thinking_effort",
                        help=THINKING_EFFORT_HELP)
    parser.add_argument("--cd", metavar="DIR",
                        help="a new session's workspace (this folder)")
    parser.add_argument("--project", metavar="PROJECT_ID",
                        help="assign a new session to this project")
    parser.add_argument("--when-busy", choices=("steer", "queue"),
                        help="while a turn runs: steer it (the default) or "
                             "queue a follow-up")
    parser.add_argument("--reply-to", metavar="ASK", help="the question id to answer")
    parser.add_argument("--choice", metavar="CHOICE",
                        help="answer the waiting question with one of its "
                             "choices, as its line names them")
    parser.add_argument("--attach", action="append", default=[], metavar="PATH",
                        help="attach a local file (repeat for more)")
    parser.add_argument("--force", action="store_true",
                        help="attach files even when over soft size limits")
    parser.add_argument("--worktree", nargs="?", const=True, default=None, metavar="BRANCH",
                        help="isolate a new Git session in a managed linked worktree "
                             "(optional branch name)")
    parser.add_argument("--fork-session", dest="fork_session_id", metavar="ID",
                        help="fork a new session from prior session history")
    parser.add_argument("--fork-seq", dest="fork_seq", type=int, metavar="SEQ",
                        help="inclusive sequence cutoff when forking from --fork-session")
    parser.add_argument("--writable-path", dest="writable_paths", action="append",
                        default=None, metavar="DIR",
                        help="explicit writable directory path inside workspace mode (repeatable)")
    parser.add_argument("--subagents", dest="subagents", metavar="BOOL",
                        help="whether this session can start subagents (true or false)")
    parser.add_argument("--subagent-model", dest="subagent_model", metavar="MODEL",
                        help="default model route for child subagents")
    parser.add_argument("--subagent-effort", dest="subagent_effort", metavar="EFFORT",
                        help="default reasoning effort for child subagents")
    parser.add_argument("--skill", dest="skills", action="append", default=None,
                        metavar="NAME",
                        help="preload a skill into trusted system context (repeatable)")
    parser.add_argument("--ask-policy", dest="ask_policy",
                        choices=("return_to_caller", "park_for_user"),
                        help="how out-of-boundary approval asks behave")
    parser.add_argument("--budget-weighted-tokens", dest="budget_weighted_tokens",
                        type=int, metavar="N",
                        help="opt-in weighted-token budget ceiling")
    parser.add_argument("--timeout-seconds", dest="timeout_seconds",
                        type=float, metavar="SECONDS",
                        help="opt-in wall-clock timeout ceiling in seconds")
    parser.add_argument("--expected-seq", dest="expected_seq", type=int, metavar="SEQ",
                        help="optimistic concurrency cursor checked before applying")
    parser.add_argument("--request-id", dest="request_id", metavar="ID",
                        help="idempotency key for safe retries")
    follow_flags(parser)


def session_arg(parser, help="a session: its id or the start of it"):
    parser.add_argument("id", metavar="ID", help=help)


def parser(prog="zero"):
    """Every family's commands, as argparse subparsers; each action's
    `handler` is its function below."""
    top = argparse.ArgumentParser(
        prog=prog, description="Z.E.R.O.'s plain commands; each mirrors one "
        "of the protocol's messages.",
    )
    families = top.add_subparsers(dest="family", required=True)

    studio = families.add_parser("system-prompt", help="inspect, edit and preview System Prompts")
    actions = studio.add_subparsers(dest="action", required=True)
    for action, about in (
        ("list", "show blocks, edits and diagnostics"), ("show", "print a block for editing"),
        ("set", "replace a block from stdin, --file or --text"),
        ("diff", "compare a block with the shipped version"),
        ("reset", "restore the shipped block or entire owner"), ("render", "preview the active opening"),
    ):
        edit = actions.add_parser(action, help=about)
        if action not in ("list", "render"):
            edit.add_argument("prompt", metavar="OWNER.BLOCK")
        if action in ("set", "reset"):
            edit.add_argument("--revision", help="require this revision from show --json")
        if action == "set":
            source = edit.add_mutually_exclusive_group()
            source.add_argument("--file", type=Path)
            source.add_argument("--text")
        location = edit.add_mutually_exclusive_group()
        location.add_argument("--session", metavar="ID")
        location.add_argument("--workspace", metavar="DIR")
        if action == "render":
            edit.add_argument("--model")
        json_flag(edit)
        edit.set_defaults(handler=studio_command)

    credentials = families.add_parser("credentials", help="saved credentials and masked input")
    actions = credentials.add_subparsers(dest="action", required=True)
    status = actions.add_parser("status", help="saved credential count and storage backend")
    json_flag(status)
    status.set_defaults(handler=credentials_status_command)
    listing = actions.add_parser("list", help="list non-secret metadata")
    listing.add_argument("--owner")
    listing.add_argument("--query")
    listing.add_argument("--offset", type=int)
    listing.add_argument("--limit", type=int)
    json_flag(listing)
    listing.set_defaults(handler=credentials_list_command)
    answer = actions.add_parser("answer", help="answer through masked prompts")
    session_arg(answer)
    answer.add_argument("--cancel", action="store_true")
    json_flag(answer)
    answer.set_defaults(handler=credentials_answer_command)

    computer = families.add_parser("computer", help="isolated browser and desktop controls")
    actions = computer.add_subparsers(dest="action", required=True)
    status = actions.add_parser("status", help="available backends and active sessions")
    status.add_argument("--session", metavar="ID")
    json_flag(status)
    status.set_defaults(handler=computer_status_command)
    resume = actions.add_parser("resume", help="answer the waiting private sign-in prompt")
    session_arg(resume)
    resume.add_argument("--cancel", action="store_true")
    json_flag(resume)
    resume.set_defaults(handler=computer_resume_command)
    close = actions.add_parser("close", help="close isolated computer-use workers")
    close.add_argument("id", metavar="ID", nargs="?")
    close.add_argument("--surface", choices=("browser", "virtual", "all"), default="all")
    json_flag(close)
    close.set_defaults(handler=computer_close_command)

    session = families.add_parser("session", help="sessions")
    actions = session.add_subparsers(dest="action", required=True)
    start = actions.add_parser("start", help="create an idle session")
    start.add_argument("title", nargs="?", default="New session", metavar="TITLE")
    start.add_argument("--mode", help=MODES_HELP)
    network_flag(start)
    start.add_argument("--model")
    start.add_argument("--thinking-effort", "--effort", help=THINKING_EFFORT_HELP)
    start.add_argument("--cd", metavar="DIR", help="the workspace (this folder)")
    start.add_argument("--project", metavar="PROJECT_ID",
                       help="assign this session to a project")
    start.add_argument("--worktree", nargs="?", const=True, default=None, metavar="BRANCH",
                       help="isolate in a managed linked Git worktree (optional branch name)")
    start.add_argument("--fork-session", dest="fork_session_id", metavar="ID",
                       help="fork this new session from prior session history")
    start.add_argument("--fork-seq", dest="fork_seq", type=int, metavar="SEQ",
                       help="inclusive sequence cutoff when forking from --fork-session")
    start.add_argument("--writable-path", dest="writable_paths", action="append",
                       default=None, metavar="DIR",
                       help="explicit writable directory path inside workspace mode (repeatable)")
    start.add_argument("--subagents", dest="subagents", metavar="BOOL",
                       help="whether this session can start subagents (true or false)")
    start.add_argument("--subagent-model", dest="subagent_model", metavar="MODEL",
                       help="default model route for child subagents")
    start.add_argument("--subagent-effort", dest="subagent_effort", metavar="EFFORT",
                       help="default reasoning effort for child subagents")
    start.add_argument("--skill", dest="skills", action="append", default=None,
                       metavar="NAME",
                       help="preload a skill into trusted system context (repeatable)")
    start.add_argument("--ask-policy", dest="ask_policy",
                       choices=("return_to_caller", "park_for_user"),
                       help="how out-of-boundary approval asks behave")
    start.add_argument("--budget-weighted-tokens", dest="budget_weighted_tokens",
                       type=int, metavar="N",
                       help="opt-in weighted-token budget ceiling")
    start.add_argument("--timeout-seconds", dest="timeout_seconds",
                       type=float, metavar="SECONDS",
                       help="opt-in wall-clock timeout ceiling in seconds")
    start.add_argument("--request-id", dest="request_id", metavar="ID",
                       help="idempotency key for safe retries")
    json_flag(start)
    start.set_defaults(handler=start_command)
    send = actions.add_parser("send", help="a message to a session or a new one")
    send.add_argument("p", metavar="TEXT", nargs="?", default="",
                      help="the message; - reads stdin (optional with --attach)")
    send_flags(send)
    send.set_defaults(handler=send_command)
    go = actions.add_parser("continue", help="a turn that ended goes on")
    session_arg(go)
    go.add_argument("--expected-seq", dest="expected_seq", type=int, metavar="SEQ",
                    help="optimistic concurrency cursor checked before continuing")
    go.add_argument("--request-id", dest="request_id", metavar="ID",
                    help="idempotency key for safe retries")
    follow_flags(go)
    go.set_defaults(handler=continue_command)
    stop = actions.add_parser("stop", help="stop the running turn")
    session_arg(stop)
    stop.add_argument("--expected-seq", dest="expected_seq", type=int, metavar="SEQ",
                      help="optimistic concurrency cursor checked before stopping")
    stop.add_argument("--request-id", dest="request_id", metavar="ID",
                      help="idempotency key for safe retries")
    json_flag(stop)
    stop.set_defaults(handler=stop_command)
    wait_cmd = actions.add_parser(
        "wait", help="wait at zero polling cost until watched sessions settle or advance",
    )
    wait_cmd.add_argument(
        "targets", nargs="+", metavar="ID[:AFTER_SEQ]",
        help="session ids with optional :AFTER_SEQ cursors",
    )
    wait_cmd.add_argument(
        "--wait-for", dest="wait_for", choices=("turn_settled", "any_event"),
        default="turn_settled",
        help="wake condition (default turn_settled)",
    )
    wait_cmd.add_argument(
        "--timeout", "--timeout-seconds", dest="timeout_seconds",
        type=float, default=300.0, metavar="SECONDS",
        help="maximum seconds to wait before timing out (default 300)",
    )
    json_flag(wait_cmd)
    wait_cmd.set_defaults(handler=wait_command)
    cleanup_wt = actions.add_parser(
        "cleanup-worktree", help="remove a session's managed linked Git worktree once idle",
    )
    session_arg(cleanup_wt)
    branch_mode = cleanup_wt.add_mutually_exclusive_group()
    branch_mode.add_argument(
        "--keep-branch", dest="keep_branch", action="store_true", default=None,
        help="preserve the Git branch ref after removing the checkout",
    )
    branch_mode.add_argument(
        "--drop-branch", dest="keep_branch", action="store_false",
        help="delete the Git branch ref after removing the checkout",
    )
    cleanup_wt.add_argument(
        "--force", action="store_true",
        help="remove even an uncommitted dirty worktree",
    )
    cleanup_wt.add_argument(
        "--expected-seq", dest="expected_seq", type=int, metavar="SEQ",
        help="optimistic concurrency cursor checked before cleanup",
    )
    cleanup_wt.add_argument(
        "--request-id", dest="request_id", metavar="ID",
        help="idempotency key for safe retries",
    )
    json_flag(cleanup_wt)
    cleanup_wt.set_defaults(handler=cleanup_worktree_command)
    listing = actions.add_parser("list", help="sessions in saved order, with pins marked")
    which = listing.add_mutually_exclusive_group()
    which.add_argument("--archived", action="store_true",
                       help="only the archived ones")
    which.add_argument("--all", action="store_true", help="archived ones too")
    listing.add_argument("--cd", metavar="DIR",
                         help="only those whose workspace is DIR")
    listing.add_argument("--project", metavar="PROJECT_ID",
                         help="only those in PROJECT_ID (or 'unassigned')")
    listing.add_argument(
        "--state", choices=("running", "waiting_for_approval", "waiting", "idle", "failed"),
        help="only sessions in this lifecycle state",
    )
    listing.add_argument(
        "--limit", type=int, metavar="N",
        help="maximum number of session summaries to return (1 to 500)",
    )
    listing.add_argument("--watch", action="store_true",
                         help="the list again at each change, until Ctrl+C")
    json_flag(listing)
    listing.set_defaults(handler=list_command)
    read = actions.add_parser("read", help="a session's log")
    session_arg(read)
    read.add_argument("--after", "--after-seq", dest="after", type=int, default=0,
                      metavar="SEQ")
    read.add_argument("--limit", type=int, metavar="N",
                      help="only the newest N records")
    read.add_argument("--before", type=int, metavar="SEQ")
    json_flag(read)
    read.set_defaults(handler=read_command)
    search = actions.add_parser(
        "search", help="what every session's log holds: the sessions that "
                       "match, best first",
    )
    search.add_argument("query", metavar="WORDS", nargs="*",
                        help="words a record holds, each whole; OR, \"a "
                             "phrase\" and word* as FTS5 reads them")
    search.add_argument("--session", metavar="ID",
                        help="only this session's records (its id or the "
                             "start of it)")
    search.add_argument("--around", type=int, metavar="N",
                        help="with --session: the records near record N, "
                             "whole; --session alone: its first ones")
    search.add_argument("--count", type=int, metavar="N",
                        help="how many sessions, or records, at most (10); "
                             "with no words, how many on each side (5)")
    json_flag(search)
    search.set_defaults(handler=search_command)
    watch = actions.add_parser(
        "watch", help="a session's records, then each new one, until Ctrl+C",
    )
    session_arg(watch)
    watch.add_argument("--after", type=int, default=0, metavar="SEQ")
    watch.add_argument("--until-settled", action="store_true",
                       help="end when nothing more happens on its own")
    watch.add_argument("--json", action="store_true",
                       help="each event as one JSON object a line")
    watch.set_defaults(handler=watch_command)
    rename = actions.add_parser("rename", help="give a session a title")
    session_arg(rename)
    rename.add_argument("title", metavar="TITLE")
    json_flag(rename)
    rename.set_defaults(handler=rename_command)
    compact = actions.add_parser("compact", help="compact a session's context: "
                                                 "now, or before its next step")
    session_arg(compact)
    compact.add_argument("instructions", metavar="INSTRUCTIONS", nargs="*",
                         help="what the handoff keeps, in your words, beside "
                              "its fixed form")
    json_flag(compact)
    compact.set_defaults(handler=compact_command)
    rewind = actions.add_parser(
        "rewind", help="go back to before one of your messages: what came "
                       "after is left behind, files stay as they are; with "
                       "no SEQ, your messages to pick from")
    session_arg(rewind)
    rewind.add_argument("seq", metavar="SEQ", type=int, nargs="?",
                        help="the message's number, as the list shows it")
    json_flag(rewind)
    rewind.set_defaults(handler=rewind_command)
    fork = actions.add_parser(
        "fork", help="a new session from this one's conversation, up to "
                     "before one of your messages (SEQ, as `session rewind ID` "
                     "lists them) or all of it")
    session_arg(fork)
    fork.add_argument("seq", metavar="SEQ", type=int, nargs="?",
                      help="the message's number; none: all of it")
    fork.add_argument("--fork-seq", dest="fork_seq", type=int, metavar="SEQ",
                      help="inclusive event sequence cutoff to fork through")
    fork.add_argument("--request-id", dest="request_id", metavar="ID",
                      help="idempotency key for safe retries")
    json_flag(fork)
    fork.set_defaults(handler=fork_command)
    for name, about in (("archive", "out of the list, kept"),
                        ("unarchive", "back to the list"),
                        ("delete", "its files to the trash")):
        action = actions.add_parser(name, help=about)
        session_arg(action)
        json_flag(action)
        action.set_defaults(handler=session_edit_command)
    change = actions.add_parser(
        "set", help="mode, network, model, workspace, thinking effort or services, from the next turn")
    session_arg(change)
    change.add_argument("--mode", help=MODES_HELP)
    network_flag(change)
    change.add_argument("--model")
    change.add_argument("--cd", metavar="DIR", help="the workspace")
    change.add_argument("--thinking-effort", "--effort", dest="thinking_effort",
                        help=THINKING_EFFORT_HELP)
    change.add_argument(
        "--search-service", dest="search_service", metavar="S",
        help="web search service (auto, server name, or off)",
    )
    change.add_argument(
        "--stt-service", dest="stt_service", metavar="S",
        help="speech-to-text service (auto, server name, or off)",
    )
    change.add_argument(
        "--tts-service", dest="tts_service", metavar="S",
        help="text-to-speech service (auto, server name, or off)",
    )
    change.add_argument(
        "--image-service", dest="image_service", metavar="S",
        help="image generation service (auto, server name, or off)",
    )
    change.add_argument(
        "--video-service", dest="video_service", metavar="S",
        help="video generation service (auto, server name, or off)",
    )
    change.add_argument(
        "--auto-speak", dest="auto_speak", choices=("off", "on"),
        help="auto-speak assistant replies (off or on)",
    )
    change.add_argument(
        "--subagents", dest="subagents", metavar="BOOL",
        help="whether this session can start subagents (true or false)",
    )
    change.add_argument(
        "--subagent-model", dest="subagent_model", metavar="MODEL",
        help="default model route for child subagents (empty resets to session model)",
    )
    change.add_argument(
        "--subagent-effort", dest="subagent_effort", metavar="EFFORT",
        help="default reasoning effort for child subagents (empty inherits session effort)",
    )
    change.add_argument(
        "--ask-policy", dest="ask_policy",
        choices=("return_to_caller", "park_for_user"),
        help="how out-of-boundary approval asks behave",
    )
    change.add_argument(
        "--writable-path", dest="writable_paths", action="append", default=None,
        metavar="DIR",
        help="explicit writable directory path inside workspace mode (repeatable)",
    )
    change.add_argument(
        "--skill", dest="skills", action="append", default=None, metavar="NAME",
        help="preload a skill into trusted system context (repeatable)",
    )
    change.add_argument(
        "--budget-weighted-tokens", dest="budget_weighted_tokens", type=int,
        metavar="N",
        help="opt-in weighted-token budget ceiling",
    )
    change.add_argument(
        "--timeout-seconds", dest="timeout_seconds", type=float,
        metavar="SECONDS",
        help="opt-in wall-clock timeout ceiling in seconds",
    )
    change.add_argument(
        "--expected-seq", dest="expected_seq", type=int, metavar="SEQ",
        help="optimistic concurrency cursor checked before applying",
    )
    change.add_argument(
        "--request-id", dest="request_id", metavar="ID",
        help="idempotency key for safe retries",
    )
    json_flag(change)
    change.set_defaults(handler=set_command)

    session_project = actions.add_parser(
        "project", help="assign a session to a project, or unassign it",
    )
    session_arg(session_project)
    session_project.add_argument(
        "project_id", metavar="PROJECT_ID", nargs="?", default=None,
        help="target project id",
    )
    session_project.add_argument(
        "--unassign", action="store_true",
        help="explicitly unassign this session from any project",
    )
    json_flag(session_project)
    session_project.set_defaults(handler=session_project_command)

    project = families.add_parser("project", help="registered projects")
    actions = project.add_subparsers(dest="action", required=True)
    proj_list = actions.add_parser("list", help="list registered projects")
    json_flag(proj_list)
    proj_list.set_defaults(handler=project_list_command)
    proj_add = actions.add_parser("add", help="register a project folder")
    proj_add.add_argument("root", metavar="DIR", help="project root directory")
    proj_add.add_argument("--name", metavar="NAME", help="display name for the project")
    json_flag(proj_add)
    proj_add.set_defaults(handler=project_add_command)
    proj_remove = actions.add_parser("remove", help="remove a registered project")
    proj_remove.add_argument("project_id", metavar="PROJECT_ID")
    json_flag(proj_remove)
    proj_remove.set_defaults(handler=project_remove_command)
    proj_rename = actions.add_parser("rename", help="rename a registered project")
    proj_rename.add_argument("project_id", metavar="PROJECT_ID")
    proj_rename.add_argument("name", metavar="NAME")
    json_flag(proj_rename)
    proj_rename.set_defaults(handler=project_rename_command)

    agents.commands(families)

    transcribe_cmd = families.add_parser(
        "transcribe", help="transcribe a local audio file verbatim",
    )
    transcribe_cmd.add_argument("path", metavar="PATH", help="local audio file path")
    transcribe_cmd.add_argument("--session", metavar="ID",
                                help="resolve settings from this session")
    transcribe_cmd.add_argument("--model", help="model for Auto")
    transcribe_cmd.add_argument("--service", help="explicit STT service name")
    transcribe_cmd.add_argument("--language", help="optional ISO-639-1 language hint")
    json_flag(transcribe_cmd)
    transcribe_cmd.set_defaults(handler=transcribe_command)

    speak_cmd = families.add_parser(
        "speak", help="synthesize speech for text or a session's latest reply",
    )
    speak_cmd.add_argument("text", metavar="TEXT", nargs="?", default=None,
                           help="text to speak (- reads stdin; omit with --session)")
    speak_cmd.add_argument("--session", metavar="ID",
                           help="speak a session's latest assistant reply")
    speak_cmd.add_argument("--reply", dest="reply_entry_id", metavar="ENTRY_ID",
                           help="specific assistant reply entry id in --session")
    speak_cmd.add_argument("--voice", help="optional provider voice name")
    speak_cmd.add_argument("--service", help="explicit TTS service name")
    speak_cmd.add_argument("--model", help="model for Auto")
    speak_cmd.add_argument("--output", metavar="PATH",
                           help="write synthesized audio bytes to PATH")
    speak_cmd.add_argument("--play", action="store_true",
                           help="play synthesized audio via OS audio player")
    json_flag(speak_cmd)
    speak_cmd.set_defaults(handler=speak_command)

    attachment = families.add_parser("attachment", help="stored attachments")
    actions = attachment.add_subparsers(dest="action", required=True)
    att_add = actions.add_parser("add", help="stage a local file as an attachment")
    att_add.add_argument("path", metavar="PATH")
    att_add.add_argument("--name", help="display filename")
    att_add.add_argument("--media-type", dest="media_type", help="MIME media type")
    att_add.add_argument("--force", action="store_true",
                         help="allow files over soft size limits")
    json_flag(att_add)
    att_add.set_defaults(handler=attachment_add_command)
    att_list = actions.add_parser("list", help="list attachments")
    att_list.add_argument("--session", metavar="ID",
                          help="attachments belonging to this session")
    att_list.add_argument("--staged", action="store_true",
                          help="include caller's staged attachments")
    json_flag(att_list)
    att_list.set_defaults(handler=attachment_list_command)
    att_get = actions.add_parser("get", help="show metadata or download bytes")
    att_get.add_argument("id", metavar="ID")
    att_get.add_argument("--session", metavar="ID")
    att_get.add_argument("--output", metavar="PATH",
                         help="write attachment bytes to PATH")
    json_flag(att_get)
    att_get.set_defaults(handler=attachment_get_command)
    att_prune = actions.add_parser(
        "prune", help="remove expired and unreferenced blobs",
    )
    att_prune.add_argument(
        "--include-trashed", action="store_true",
        help="also prune attachments referenced only by trashed sessions",
    )
    json_flag(att_prune)
    att_prune.set_defaults(handler=attachment_prune_command)

    job = families.add_parser("job", help="background jobs")
    actions = job.add_subparsers(dest="action", required=True)
    listing = actions.add_parser("list", help="every running job, or a "
                                              "session's, ended ones too")
    listing.add_argument("--session", metavar="ID")
    json_flag(listing)
    listing.set_defaults(handler=job_list_command)
    read = actions.add_parser("read", help="a job's retained output")
    read.add_argument("job", metavar="JOB")
    json_flag(read)
    read.set_defaults(handler=job_read_command)
    stop = actions.add_parser("stop", help="stop a job")
    stop.add_argument("job", metavar="JOB", help="a job's id or the start of it")
    json_flag(stop)
    stop.set_defaults(handler=job_stop_command)

    grant = families.add_parser("grant", help="what an ask's \"don't ask "
                                              "again\" allowed")
    actions = grant.add_subparsers(dest="action", required=True)
    listing = actions.add_parser("list", help="the grants that hold in a session")
    session_arg(listing)
    json_flag(listing)
    listing.set_defaults(handler=grant_list_command)
    forget = actions.add_parser("forget", help="take a grant back")
    session_arg(forget)
    forget.add_argument("grant", metavar="GRANT", help="its id (grant list "
                                                       "--json)")
    json_flag(forget)
    forget.set_defaults(handler=grant_forget_command)

    model = families.add_parser("model", help="models and their servers")
    actions = model.add_subparsers(dest="action", required=True)
    listing = actions.add_parser("list", help="every reachable server's models")
    json_flag(listing)
    listing.set_defaults(handler=model_list_command)
    login = actions.add_parser("login", help="sign in to an OAuth model server")
    login.add_argument("server", nargs="?", help="model server with sign-in")
    login.add_argument("--no-browser", action="store_true", help="display the sign-in link")
    login.add_argument("--replace", action="store_true", help="start over on a pending sign-in")
    account = login.add_mutually_exclusive_group()
    account.add_argument("--account", help="a saved account's registration ID")
    account.add_argument("--new-account", action="store_true", help="add an account or workspace")
    login.add_argument("--device-name", help="device label for a new registration")
    login.add_argument("--manual", action="store_true", help="paste the callback URL through stdin")
    login.set_defaults(handler=model_login_command)
    logout = actions.add_parser("logout", help="disconnect a model server account")
    logout.add_argument("server", nargs="?", help="model server with sign-in")
    logout.add_argument("--account", metavar="ID", help="the exact registration to disconnect")
    logout.add_argument("--force-local", action="store_true", help="clear locally without contacting the provider")
    json_flag(logout)
    logout.set_defaults(handler=model_logout_command)
    accounts = actions.add_parser("accounts", help="list, select, or disconnect saved accounts")
    accounts.add_argument("server", nargs="?", help="filter to one model server")
    action = accounts.add_mutually_exclusive_group()
    action.add_argument("--use", metavar="ID", help="choose the active signed-in account")
    action.add_argument("--retry-disconnect", metavar="ID", nargs="?", const="",
                        help="retry the specified account or the sole pending disconnect")
    accounts.add_argument("--force-local", action="store_true", help="clear the pending account locally")
    json_flag(accounts)
    accounts.set_defaults(handler=model_accounts_command)
    window = actions.add_parser(
        "window", help="show, set or reset a model's context window")
    window.add_argument("model", metavar="MODEL")
    change_window = window.add_mutually_exclusive_group()
    change_window.add_argument(
        "tokens", metavar="TOKENS", type=int, nargs="?", default=None,
        help="remember this context window in tokens")
    change_window.add_argument(
        "--reset", action="store_true",
        help="remove a saved override and return to the automatic window")
    window.add_argument("--url", help="the server's API URL")
    json_flag(window)
    window.set_defaults(handler=model_window_command)
    measured = actions.add_parser(
        "features", help="what a model honours of its API's features")
    measured.add_argument("model", metavar="MODEL")
    measured.add_argument("--test", action="store_true",
                          help="measure now with bounded model calls")
    measured.add_argument("--tools", action="store_true",
                          help="show or measure effort support with tools")
    measured.add_argument("--thinking-effort", "--effort",
                          help="a native effort to measure with --test")
    json_flag(measured)
    measured.set_defaults(handler=model_features_command)
    utilities = actions.add_parser(
        "utilities", help="available utility capability services")
    utilities.add_argument("--model", help="resolve auto for this model")
    json_flag(utilities)
    utilities.set_defaults(handler=model_utilities_command)
    server = actions.add_parser("server", help="model servers and keys")
    verbs = server.add_subparsers(dest="verb", required=True)
    listing = verbs.add_parser("list", help="every server ZERO knows")
    json_flag(listing)
    listing.set_defaults(handler=server_list_command)
    probe = verbs.add_parser("probe", help="a server's models")
    probe.add_argument("name", metavar="NAME", nargs="?",
                       help="a server's name (server list)")
    probe.add_argument("--url", help="a server of one's own, its /v1 url")
    probe.add_argument("--key-stdin", action="store_true",
                       help="read the key from stdin")
    json_flag(probe)
    probe.set_defaults(handler=probe_command)
    connect = verbs.add_parser("connect", help="a model tested, then saved")
    connect.add_argument("name", metavar="NAME",
                         help="the server's name: what its models start with")
    connect.add_argument("--model", required=True, help="the server's model id")
    connect.add_argument("--url", help="a server of one's own, its /v1 url")
    connect.add_argument("--key-stdin", action="store_true",
                         help="read the key from stdin; none read for a "
                              "server that needs none")
    connect.add_argument("--context-window", "--context", type=int,
                         metavar="TOKENS",
                         help="its context window, when the server doesn't say")
    connect.add_argument("--title")
    connect.add_argument("--default", action="store_true",
                         help="new sessions' model from now on")
    json_flag(connect)
    connect.set_defaults(handler=connect_command)
    disconnect = verbs.add_parser("disconnect", help="a server's key and "
                                                     "lines taken out")
    disconnect.add_argument("name", metavar="NAME")
    json_flag(disconnect)
    disconnect.set_defaults(handler=disconnect_command)

    mcp = families.add_parser(
        "mcp", help="the MCP servers whose tools ZERO uses (mcp serve: ZERO "
                    "as an MCP server)")
    actions = mcp.add_subparsers(dest="action", required=True)
    listing = actions.add_parser("list", help="each server and its state")
    json_flag(listing)
    listing.set_defaults(handler=mcp_list_command)
    get = actions.add_parser("get", help="a server's tools and last words")
    get.add_argument("name", metavar="NAME")
    json_flag(get)
    get.set_defaults(handler=mcp_get_command)
    add = actions.add_parser(
        "add", help="list a server, then start it: a command after --, a "
                    "--url, or --from another agent's list")
    add.add_argument("name", metavar="NAME",
                     help="what its tools' names start with")
    add.add_argument("words", nargs="*", metavar="COMMAND",
                     help="the command that starts it, and its arguments")
    add.add_argument("--url", help="a remote MCP server's url (http or sse)")
    add.add_argument("--transport", choices=("http", "sse"),
                     help="remote transport (http or sse)")
    add.add_argument("--header", action="append", default=[], metavar="K=V",
                     help="an HTTP header (repeat for more)")
    add.add_argument("--env", action="append", default=[], metavar="K=V",
                     help="an environment variable for the command")
    add.add_argument("--cwd", metavar="DIR", help="the command's folder")
    add.add_argument("--auth", choices=("oauth",),
                     help="remote authentication mode (oauth)")
    add.add_argument("--oauth-scope", action="append", default=[], metavar="SCOPE",
                     help="an OAuth scope to request (repeat for more)")
    add.add_argument("--oauth-client-id", metavar="ID",
                     help="static OAuth client ID (optional when server supports DCR)")
    add.add_argument("--stateful", action="store_true",
                     help="isolate colliding sessions into dedicated server copies")
    add.add_argument("--outside-sandbox", action="store_true",
                     help="start this MCP command outside the read-only sandbox")
    add.add_argument("--tools", metavar="T,…",
                     help="only these of its tools (by its names for them)")
    add.add_argument("--start-seconds", type=float, metavar="S")
    add.add_argument("--call-seconds", type=float, metavar="S")
    add.add_argument("--idle-seconds", type=float, metavar="S")
    add.add_argument("--from", dest="agent", choices=("claude", "codex", "opencode"),
                     help="copy NAME's entry from Claude Code's, Codex's, or "
                          "OpenCode's list")
    add.add_argument("--source-name", metavar="NAME",
                     help="source server name when copying with --from under a new name")
    json_flag(add)
    add.set_defaults(handler=mcp_add_command)
    remove = actions.add_parser("remove", help="take a server off the list")
    remove.add_argument("name", metavar="NAME")
    json_flag(remove)
    remove.set_defaults(handler=mcp_remove_command)
    mcp_login = actions.add_parser("login", help="sign in to an OAuth MCP server")
    mcp_login.add_argument("name", metavar="NAME")
    mcp_login.add_argument("--no-browser", action="store_true",
                           help="display the sign-in link without opening a browser")
    mcp_login.add_argument("--replace", action="store_true",
                           help="start over on a pending sign-in")
    mcp_account = mcp_login.add_mutually_exclusive_group()
    mcp_account.add_argument("--account", help="a saved account's registration ID")
    mcp_account.add_argument("--new-account", action="store_true",
                             help="add a new sign-in account")
    mcp_login.add_argument("--device-name", help="device label for dynamic registration")
    mcp_login.add_argument("--manual", action="store_true",
                           help="paste the callback URL through stdin")
    mcp_login.set_defaults(handler=mcp_login_command)
    mcp_logout = actions.add_parser("logout", help="disconnect an OAuth MCP server account")
    mcp_logout.add_argument("name", metavar="NAME")
    mcp_logout.add_argument("--account", metavar="ID",
                            help="the exact registration to disconnect")
    mcp_logout.add_argument("--force-local", action="store_true",
                            help="clear locally without contacting the provider")
    json_flag(mcp_logout)
    mcp_logout.set_defaults(handler=mcp_logout_command)
    secret = actions.add_parser("secret", help="manage ${VAR} secrets for MCP servers")
    secret_actions = secret.add_subparsers(dest="secret_action", required=True)
    secret_set = secret_actions.add_parser(
        "set", help="save a ${VAR} secret for an MCP server from stdin",
    )
    secret_set.add_argument("name", metavar="NAME")
    secret_set.add_argument("var", metavar="VAR")
    json_flag(secret_set)
    secret_set.set_defaults(handler=mcp_secret_set_command)

    setting = families.add_parser("setting", help="ZERO's settings")
    actions = setting.add_subparsers(dest="action", required=True)
    listing = actions.add_parser("list", help="every setting and its value")
    json_flag(listing)
    listing.set_defaults(handler=setting_list_command)
    put = actions.add_parser("set", help="write one to config.toml")
    put.add_argument("name", metavar="NAME")
    put.add_argument("value", metavar="VALUE",
                     help="JSON (80, true, null) or else a word")
    json_flag(put)
    put.set_defaults(handler=setting_set_command)
    return top


def run(argv, connection, out=print, stdin=None):
    """One command: its exit status. Errors to stderr; with --json also as
    the server's error object on stdout."""
    args = parser().parse_args(argv)
    args.stdin = stdin or sys.stdin
    try:
        return args.handler(connection, args, out)
    except (ProtocolError, LookupError, ValueError) as error:
        if getattr(args, "json", False):
            out(json.dumps({"ok": False, "error": str(error)}))
        print(error, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 0


# ------------------------------------------------------------- handlers


def print_reply(args, out, reply, text):
    out(json.dumps(reply, ensure_ascii=False) if args.json else text)
    return 0


def session_id(connection, prefix):
    return match_session(connection.sessions(), prefix)["id"]


def workspace_of(folder):
    return str(Path(folder or ".").resolve())


def studio_command(connection, args, out):
    context = ({"session": session_id(connection, args.session)} if args.session
               else {"workspace": workspace_of(args.workspace)})

    def call(action, **fields):
        return connection.call({"message": "prompts/" + action, **context, **fields})

    if args.action == "list":
        reply = call("list")
        lines = []
        for row in reply["blocks"]:
            line = row["id"] + " · " + row["zone"]
            if row.get("purpose"):
                line += " · " + row["purpose"]
            if row.get("customized"):
                line += " · Customized"
            if row.get("drift"):
                line += " · Shipped text changed"
            if row.get("problem"):
                line += " · " + row["problem"]
            lines.append(line)
        return print_reply(args, out, reply, "\n".join(lines))
    if args.action == "render":
        if args.model and args.session:
            raise ValueError("A session uses its own model.")
        reply = call("render", **({"model": args.model} if args.model else {}))
        preview = reply["preview"]
        return print_reply(args, out, reply, (
            f"{preview['model']} · {preview['system_tokens']} system + {preview['tool_tokens']} tool tokens"
            f" ({preview['count_method']})\n\n{preview['system']}\n\n"
            + json.dumps(preview["tools"], indent=2, ensure_ascii=False)
        ))
    label = args.prompt
    if args.action in ("show", "diff"):
        reply = call("show", prompt=label)
        item = reply["item"]
        value = item["source"] if args.action == "show" else item["diff"]
        if not args.json:
            for note in (item.get("purpose"), item.get("problem"), "Shipped text changed." if item.get("drift") else None):
                if note:
                    print(note, file=sys.stderr)
        return print_reply(args, out, reply, value)
    revision = args.revision
    if revision is None:
        block = label
        if "." not in label and args.action == "reset":
            block = next((row["id"] for row in call("list")["blocks"] if row["owner"] == label), None)
            if not block or label == "instructions":
                raise ValueError("Choose a prompt owner or a single instruction file.")
        revision = call("show", prompt=block)["item"]["revision"]
    fields = {"prompt": label, "revision": revision}
    if args.action == "set":
        try:
            text = args.file.read_text(encoding="utf-8") if args.file else args.text
            fields["text"] = text if text is not None else args.stdin.read()
        except OSError as error:
            raise ValueError(str(error)) from None
    reply = call(args.action, **fields)
    return print_reply(args, out, reply, f"Saved {label}.")


def credentials_status_command(connection, args, out):
    reply = connection.credentials_status()
    notice = reply["status"]
    if pending := reply.get("pending_disconnects"):
        notice += f" Disconnects pending remote confirmation: {pending}."
    return print_reply(args, out, reply, notice)


def credentials_list_command(connection, args, out):
    reply = connection.credentials_list(owner=args.owner, query=args.query, offset=args.offset, limit=args.limit)
    lines = [f"{row['ref_id']}  {row['kind']}  {row['label']}" for row in reply["entries"]]
    if reply["has_more"]:
        lines.append(f"More entries at offset {reply['offset'] + reply['limit']}.")
    return print_reply(args, out, reply, "\n".join(lines) or "No matching credentials.")


def credentials_answer_command(connection, args, out):
    import getpass
    import warnings

    row = match_session(connection.sessions(), args.id)
    ask = row.get("ask")
    if not ask or ask.get("kind") != "secret":
        raise ValueError("No private input waits in this session.")
    values = {}
    if not args.cancel:
        explain = sys.stderr.write if args.json else out
        explain((ask.get("about") or "Private information") + "\n")
        if ask.get("about") and ask.get("why"):
            explain(ask["why"] + "\n")
        if notice := ask.get("storage_notice"):
            explain(notice + "\n")
        explain("The value stays outside the conversation.\n")
        # getpass's fallback echoes input. Refuse it before reading a value.
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            try:
                for part in ask["choices"]:
                    label = (ask.get("choice_labels") or {}).get(part, part)
                    explain(label + "\n")
                    values[part] = getpass.getpass("Value: ")
            except getpass.GetPassWarning:
                raise ValueError("A terminal with masked input is required.") from None
    try:
        reply = connection.credentials_answer(row["id"], ask["id"], values=values, cancel=args.cancel)
    finally:
        values.clear()
    return print_reply(args, out, reply,
                       "Saved." if reply["saved"] else "Cancelled.")


def computer_status_command(connection, args, out):
    request = {"message": "computer/status"}
    if args.session:
        request["session"] = session_id(connection, args.session)
    reply = connection.call(request)
    lines = []
    for name, label in (
        ("browser", "Browser"), ("virtual", "Virtual desktop"),
        ("live_capture", "Live capture"), ("live_input", "Live input"),
    ):
        available = reply["backends"].get(name)
        if isinstance(available, list):
            available = ", ".join(available)
        lines.append(f"{label} — {available or 'unavailable'}")
    paused = set(reply["paused"])
    for row in reply["sessions"]:
        active = [label for key, label in (
            ("browser", "browser"), ("virtual", "virtual desktop"), ("visible_sign_in", "sign-in window"),
        ) if row[key]]
        if row["session"] in paused:
            active.append("private sign-in paused")
        lines.append(f"{row['session']} — {', '.join(active)}")
    return print_reply(args, out, reply, "\n".join(lines))


def computer_resume_command(connection, args, out):
    row = match_session(connection.sessions(), args.id)
    ask = row.get("ask")
    if not ask or ask.get("kind") != "sign_in":
        raise ValueError("No private sign-in waits in this session.")
    reply = connection.call({"message": "computer/sign_in_done", "session": row["id"],
                             "ask": ask["id"], "cancel": args.cancel})
    outcome = "Private sign-in completed." if reply["completed"] else "Private sign-in cancelled."
    return print_reply(args, out, reply, outcome)


def computer_close_command(connection, args, out):
    request = {"message": "computer/close", "surface": args.surface}
    if args.id:
        request["session"] = session_id(connection, args.id)
    reply = connection.call(request)
    text = ("Closed computer-use workers for " + ", ".join(reply["closed"]) + "."
            if reply["closed"] else "No isolated computer-use workers were open.")
    return print_reply(args, out, reply, text)


def start_command(connection, args, out):
    workspace = workspace_of(args.cd) if (args.cd is not None or not args.project) else None
    options = {"mode": args.mode, "network": args.network, "model": args.model,
               "workspace": workspace, "thinking_effort": args.thinking_effort}
    if args.project is not None:
        options["project_id"] = args.project
    if args.worktree is not None:
        options["worktree"] = args.worktree
    if args.fork_session_id is not None:
        options["fork_session_id"] = session_id(connection, args.fork_session_id)
    if args.fork_seq is not None:
        options["fork_seq"] = args.fork_seq
    if args.writable_paths:
        options["writable_paths"] = [
            str(Path(path).expanduser().resolve()) for path in args.writable_paths
        ]
    if args.subagents is not None:
        options["subagents"] = parse_cli_boolean(args.subagents, name="subagents")
    if args.subagent_model is not None:
        options["subagent_model"] = args.subagent_model.strip() or None
    if args.subagent_effort is not None:
        options["subagent_effort"] = args.subagent_effort.strip() or None
    if args.skills:
        options["skills"] = list(args.skills)
    if args.ask_policy is not None:
        options["ask_policy"] = args.ask_policy
    if args.budget_weighted_tokens is not None:
        options["budget_weighted_tokens"] = args.budget_weighted_tokens
    if args.timeout_seconds is not None:
        options["timeout_seconds"] = args.timeout_seconds
    if args.request_id is not None:
        options["request_id"] = args.request_id
    reply = connection.start(args.title, **options)
    return print_reply(args, out, reply, reply["session"])


def send_command(connection, args, out):
    workspace = workspace_of(args.cd) if (args.cd is not None or not args.project) else None
    return print_turn(connection, args, workspace, out)


def continue_command(connection, args, out):
    return continue_session(connection, args, out)


def stop_command(connection, args, out):
    reply = connection.stop(
        session_id(connection, args.id),
        expected_seq=args.expected_seq,
        request_id=args.request_id,
    )
    if reply.get("status") == "seq_advanced":
        return print_reply(
            args, out, reply,
            f"Session advanced to seq {reply['current_seq']}.",
        )
    return print_reply(args, out, reply,
                       "Stopped." if reply.get("stopped") else "Nothing was running.")


def _parse_wait_target(raw, all_sessions):
    sid_part, sep, seq_part = raw.rpartition(":")
    if sep:
        try:
            after_seq = int(seq_part)
        except ValueError:
            raise ValueError(
                f"invalid after_seq in {raw!r}: expected ID or ID:AFTER_SEQ"
            ) from None
        if after_seq < 0:
            raise ValueError(f"after_seq must be nonnegative in {raw!r}")
    else:
        sid_part, after_seq = raw, None
    resolved = match_session(all_sessions, sid_part)["id"]
    entry = {"session_id": resolved}
    if after_seq is not None:
        entry["after_seq"] = after_seq
    return entry


def wait_command(connection, args, out):
    all_sessions = connection.sessions(archived=None)
    entries = [_parse_wait_target(raw, all_sessions) for raw in args.targets]
    waited = Timeline(connection=connection).wait(
        entries,
        wait_for=args.wait_for,
        timeout_seconds=args.timeout_seconds,
    )
    reply = {"ok": True, **waited}
    if reply.get("timed_out"):
        text = "Timed out."
    else:
        text = "\n".join(
            f"{item['session_id']}  {item['status']}  seq={item['seq']}"
            for item in reply.get("ready", ())
        )
    return print_reply(args, out, reply, text)


def cleanup_worktree_command(connection, args, out):
    sid = session_id(connection, args.id)
    reply = connection.cleanup_worktree(
        sid,
        keep_branch=args.keep_branch,
        force=args.force,
        expected_seq=args.expected_seq,
        request_id=args.request_id,
    )
    if reply.get("status") == "seq_advanced":
        return print_reply(
            args, out, reply,
            f"Session {sid} advanced to seq {reply['current_seq']}.",
        )
    lines = []
    for row in reply.get("worktrees", (reply,)):
        branch_note = "kept" if row["branch_kept"] else "removed"
        lines.append(f"Cleaned worktree for {sid} (branch {row['branch']} {branch_note}).")
    return print_reply(args, out, reply, "\n".join(lines))


def list_command(connection, args, out):
    archived = True if args.archived else None if args.all else False
    workspace = workspace_of(args.cd) if args.cd else None
    project_id = getattr(args, "project", None)
    state = getattr(args, "state", None)
    limit = getattr(args, "limit", None)
    if args.watch:
        by_id = {}
        with connection.watch_list(
            archived, workspace, project_id=project_id, state=state, limit=limit,
        ) as stream:
            for event in stream:
                if args.json:
                    out(json.dumps(event, ensure_ascii=False))
                else:
                    updated = session_list.apply_list_event(by_id, event)
                    if updated is not None:
                        out(list_sessions(connection, updated) + "\n")
                if "bye" in event:
                    return 0
        return 0
    sessions = connection.sessions(
        archived=archived, workspace=workspace, project_id=project_id,
        state=state, limit=limit,
    )
    return print_reply(args, out, {"ok": True, "sessions": sessions},
                       list_sessions(connection, sessions))


def read_command(connection, args, out):
    info = match_session(connection.sessions(), args.id)
    reply = connection.read(info["id"], after=args.after, limit=args.limit,
                            before=args.before, include_usage=True)
    text = history_text(info, reply["records"], runs_with=reply.get("runs_with"),
                        context=reply.get("context"), usage=reply.get("session_usage"))
    return print_reply(args, out, reply, text)


def search_command(connection, args, out):
    query = " ".join(args.query) or None
    reply = connection.search(query=query, session=args.session,
                              around=args.around, count=args.count)
    return print_reply(args, out, reply, search_text(reply))


def search_text(reply):
    """A search's reply as lines: the sessions as `session list` shows them,
    each with its best record; or one session's records."""
    if "around" in reply:
        lines = []
        for record in reply.get("records", []):
            lines += [f"#{record['seq']}  {clock_of(record['time'])}  "
                      f"{record_kind(record)}", record["text"], ""]
        return "\n".join(lines).rstrip() or "No records to show."
    lines = []
    if reply.get("matched_by") == "any word":
        lines.append("(No record has every word; these have any of them.)")
    if "sessions" in reply:
        for info in reply["sessions"]:
            count = info.get("record_count", 0)
            lines.append(list_sessions(None, [info])
                         + f"  ({count} record{'' if count == 1 else 's'})")
            if info.get("best"):
                lines.append(f"  {hit_line(info['best'])}")
        if not reply["sessions"]:
            return no_match(reply)
        total = reply.get("session_count", len(reply["sessions"]))
        if total > len(reply["sessions"]):
            lines.append(f"(the first {len(reply['sessions'])} of {total})")
        return "\n".join(lines)
    if not reply.get("records"):
        return no_match(reply)
    lines += [hit_line(record) for record in reply["records"]]
    return "\n".join(lines)


def no_match(reply):
    if reply.get("matched_by") == "any word":
        return "No record has any of the words."
    return "No record has every word."


def clock_of(recorded_at):
    return str(recorded_at or "")[:16].replace("T", " ")


def record_kind(record):
    """Whose a record is, in a word or two."""
    if (record.get("interaction") or {}).get("action") == "ask":
        return render.interaction_label(record)
    if record["kind"] == "user" and record.get("interaction"):
        label = render.interaction_label(record)
        return "you" if label == "You" else label
    if record["kind"] == "call":
        return f"{record.get('tool', '')} call"
    if record["kind"] == "notice":
        return f"notice from {record.get('sender_name') or record.get('source', '')}"
    return {"user": "you", "reply": NAME, "handoff": "handoff"}[record["kind"]]


def hit_line(record):
    snippet = " ".join(str(record.get("snippet") or "").split())
    left = " (left behind by a rewind)" if record.get("left_behind") else ""
    return (f"#{record['seq']}  {clock_of(record['time'])}  "
            f"{record_kind(record)}{left}  {snippet}")


def watch_command(connection, args, out):
    sid = session_id(connection, args.id)
    shown = render.Renderer(source=connection.source)
    with connection.watch(sid, after=args.after) as stream:
        for event in stream:
            if args.json:
                out(json.dumps(event, ensure_ascii=False))
            else:
                for line in shown.event(event):
                    out(line)
            if "bye" in event or (args.until_settled and "settled" in event):
                return 0
    return 0


def rename_command(connection, args, out):
    reply = connection.rename(session_id(connection, args.id), args.title)
    return print_reply(args, out, reply, "Renamed.")


def rewind_command(connection, args, out):
    """No SEQ: the user's messages, newest first, each by its number. A
    SEQ: the rewind, and the message's text, to send again as it is or
    changed."""
    sid = session_id(connection, args.id)
    if args.seq is None:
        messages = connection.user_messages(sid)
        if args.json:
            out(json.dumps({"messages": messages}, ensure_ascii=False))
        elif not messages:
            out("No message of yours on this session's conversation yet.")
        else:
            for found in messages:
                clock = datetime.fromisoformat(found["time"]).strftime("%d %b %H:%M")
                lines = found["text"].strip().splitlines() or [""]
                out(f"{found['seq']:>6}  {clock}  {lines[0][:70]}")
        return 0
    reply = connection.rewind(sid, args.seq)
    return print_reply(args, out, reply,
                       f"Rewound. Your message, to send again as it is or "
                       f"changed:\n{reply['text']}")


def fork_command(connection, args, out):
    reply = connection.fork(
        session_id(connection, args.id),
        args.seq,
        fork_seq=args.fork_seq,
        request_id=args.request_id,
    )
    new = reply["session"]["id"]
    text = f"Forked: {new}."
    if reply["text"]:
        text += f" Your message, to send there as it is or changed:\n{reply['text']}"
    return print_reply(args, out, reply, text)


def compact_command(connection, args, out):
    words = " ".join(args.instructions).strip() or None
    reply = connection.compact(session_id(connection, args.id), words)
    return print_reply(args, out, reply, render.COMPACTING[reply["compacting"]])


def session_edit_command(connection, args, out):
    sid = session_id(connection, args.id)
    if args.action == "delete":
        trash = connection.delete(sid)
        return print_reply(args, out, {"ok": True, "trash": trash},
                           f"Deleted; its files are in {trash}.")
    reply = connection.archive(sid, archived=args.action == "archive")
    return print_reply(args, out, reply, f"{args.action.capitalize()}d.")


def parse_cli_boolean(raw, *, name="value"):
    """Parse an explicit boolean literal (`true` or `false`); reject `0`/`1`."""
    lowered = str(raw).strip().lower()
    if lowered == "true":
        return True
    if lowered == "false":
        return False
    raise ValueError(f"{name} must be true or false")


def set_command(connection, args, out):
    given = {"mode": args.mode, "network": args.network, "model": args.model,
             "thinking_effort": args.thinking_effort,
             "workspace": workspace_of(args.cd) if args.cd else None,
             "search_service": args.search_service,
             "stt_service": args.stt_service,
             "tts_service": args.tts_service,
             "image_service": args.image_service,
             "video_service": args.video_service,
             "auto_speak": args.auto_speak}
    if args.subagents is not None:
        given["subagents"] = parse_cli_boolean(args.subagents, name="subagents")
    fields = {name: value for name, value in given.items() if value is not None}
    if args.subagent_model is not None:
        fields["subagent_model"] = args.subagent_model.strip() or None
    if args.subagent_effort is not None:
        fields["subagent_effort"] = args.subagent_effort.strip() or None
    if args.ask_policy is not None:
        fields["ask_policy"] = args.ask_policy
    if args.writable_paths:
        fields["writable_paths"] = [
            str(Path(path).expanduser().resolve()) for path in args.writable_paths
        ]
    if args.skills:
        fields["skills"] = list(args.skills)
    if args.budget_weighted_tokens is not None:
        fields["budget_weighted_tokens"] = args.budget_weighted_tokens
    if args.timeout_seconds is not None:
        fields["timeout_seconds"] = args.timeout_seconds
    if not fields:
        raise ValueError(
            "session set takes --mode, --network, --model, --cd, --thinking-effort, "
            "--search-service, "
            "--stt-service, --tts-service, --image-service, --video-service, "
            "--auto-speak, --subagents, --subagent-model, --subagent-effort, "
            "--ask-policy, --writable-path, --skill, "
            "--budget-weighted-tokens or --timeout-seconds"
        )
    if args.expected_seq is not None:
        fields["expected_seq"] = args.expected_seq
    if args.request_id is not None:
        fields["request_id"] = args.request_id
    reply = connection.set(session_id(connection, args.id), **fields)
    if reply.get("status") == "seq_advanced":
        return print_reply(
            args, out, reply,
            f"Session advanced to seq {reply['current_seq']}.",
        )
    said = ", ".join(f"{name} {value}" for name, value in reply.get("set", {}).items())
    when = " from its next turn" if reply.get("next_turn") else ""
    text = "\n".join((f"Set {said}{when}.", *reply.get("feedback", ())))
    return print_reply(args, out, reply, text)


def session_project_command(connection, args, out):
    if args.unassign and args.project_id is not None:
        raise ValueError("Pass either PROJECT_ID or --unassign, not both.")
    if not args.unassign and args.project_id is None:
        raise ValueError("session project needs PROJECT_ID or --unassign.")
    project_id = None if args.unassign else args.project_id
    reply = connection.set_session_project(session_id(connection, args.id), project_id)
    summary = (
        f"Assigned {reply['session']} to {reply['project_id']}."
        if reply["project_id"] is not None
        else f"Unassigned {reply['session']}."
    )
    return print_reply(args, out, reply, summary)


def project_list_command(connection, args, out):
    projects = connection.projects()
    lines = [
        f"{row['project_id']}  {row['name']}  {row['root']}"
        for row in projects
    ]
    return print_reply(
        args, out, {"ok": True, "projects": projects},
        "\n".join(lines) or "No projects yet.",
    )


def project_add_command(connection, args, out):
    resolved = str(Path(args.root).expanduser().resolve())
    project = connection.add_project(resolved, name=args.name)
    return print_reply(
        args, out, {"ok": True, "project": project},
        f"{project['project_id']}  {project['name']}  {project['root']}",
    )


def project_remove_command(connection, args, out):
    reply = connection.remove_project(args.project_id)
    return print_reply(args, out, reply, f"Removed {reply['removed']}.")


def project_rename_command(connection, args, out):
    project = connection.rename_project(args.project_id, args.name)
    return print_reply(
        args, out, {"ok": True, "project": project},
        f"{project['project_id']}  {project['name']}  {project['root']}",
    )


def attachment_add_command(connection, args, out):
    resolved = str(Path(args.path).expanduser().resolve())
    attachment = connection.add_attachment(
        resolved, name=args.name, media_type=args.media_type,
        allow_over_limit=args.force,
    )
    reply = {"ok": True, "attachment": attachment}
    return print_reply(args, out, reply, render.attachment_line(attachment))


def attachment_list_command(connection, args, out):
    sid = session_id(connection, args.session) if args.session else None
    include_staged = True if args.staged else (sid is None)
    items = connection.list_attachments(
        session=sid, include_staged=include_staged,
    )
    lines = [
        f"{row['attachment_id']}  {row.get('state', '')}  "
        f"{render.attachment_line(row)}"
        for row in items
    ]
    return print_reply(
        args, out, {"ok": True, "attachments": items},
        "\n".join(lines) or "No attachments.",
    )


def attachment_get_command(connection, args, out):
    sid = session_id(connection, args.session) if args.session else None
    attachment = connection.get_attachment(args.id, session=sid)
    if args.output:
        target = Path(args.output).expanduser()
        home_paths.write_whole(
            target, connection.iter_attachment(args.id, session=sid),
        )
        reply = {"ok": True, "attachment": attachment, "output": str(target)}
        return print_reply(
            args, out, reply,
            f"Saved {render.attachment_line(attachment)} to {target}.",
        )
    return print_reply(
        args, out, {"ok": True, "attachment": attachment},
        render.attachment_line(attachment),
    )


def attachment_prune_command(connection, args, out):
    reply = connection.prune_attachments(include_trashed=args.include_trashed)
    text = (
        f"Pruned: {reply.get('expired_staged', 0)} staged, "
        f"{reply.get('removed_blobs', 0)} blobs "
        f"({render.format_bytes(reply.get('freed_bytes', 0))})."
    )
    return print_reply(args, out, reply, text)


def job_list_command(connection, args, out):
    sid = session_id(connection, args.session) if args.session else None
    jobs = connection.jobs(sid)
    text = jobs_text(jobs, sessions=sid is None) or "No jobs."
    return print_reply(args, out, {"ok": True, "jobs": jobs}, text)


def job_read_command(connection, args, out):
    reply = connection.read_job(args.job)
    return print_reply(args, out, reply, reply["output"])


def job_stop_command(connection, args, out):
    running = [row["id"] for row in connection.jobs()
               if row["id"].startswith(args.job)]
    job = running[0] if len(running) == 1 else args.job
    reply = connection.stop_job(job)
    return print_reply(args, out, reply,
                       "Stopped." if reply["stopped"] else "It wasn't running.")


def grant_list_command(connection, args, out):
    grants = connection.grants(session_id(connection, args.id))
    lines = [f"{g['id']}  {g['description']}  (by {g['by']}, {g['scope']})"
             for g in grants]
    return print_reply(args, out, {"ok": True, "grants": grants},
                       "\n".join(lines) or "No grants.")


def grant_forget_command(connection, args, out):
    reply = connection.forget_grant(session_id(connection, args.id), args.grant)
    return print_reply(args, out, reply, f"Forgot {args.grant}.")


def model_list_command(connection, args, out):
    reply = connection.models()
    lines = []
    for server in reply["servers"]:
        if server.get("error"):
            lines.append(f"{server['server']}: {server['error']}")
        else:
            lines += server["models"] or [f"{server['server']}: no models"]
    return print_reply(args, out, reply, "\n".join(lines) or "No servers reachable.")


def model_window_command(connection, args, out):
    if args.tokens is not None:
        if args.tokens < 1:
            raise ValueError("Context window must be a positive integer.")
        url = args.url or connection.model_window(args.model)["url"]
        reply = connection.set_model_window(args.model, url, args.tokens)
        return print_reply(
            args, out, reply,
            f"Set {args.model} context window to {args.tokens:,} tokens ({url}).",
        )
    if args.reset:
        url = args.url or connection.model_window(args.model)["url"]
        reply = connection.set_model_window(args.model, url, None)
        return print_reply(
            args, out, reply,
            f"Reset {args.model} context window to automatic ({url}).",
        )
    reply = connection.model_window(args.model, url=args.url)
    tokens = reply.get("context_window")
    source = reply.get("source")
    if tokens is None:
        text = f"{args.model}: unknown ({reply['url']})"
    else:
        text = f"{args.model}: {tokens:,} tokens ({source})"
        auto = reply.get("automatic_window")
        if source == "saved" and auto is not None:
            text += f" (automatic: {auto:,})"
    return print_reply(args, out, reply, text)


def model_features_command(connection, args, out):
    if args.thinking_effort and not args.test:
        raise ValueError("--thinking-effort needs --test")
    reply = connection.features(args.model, test=args.test, tools=args.tools,
                                effort=args.thinking_effort)
    words = {True: "yes", False: "unavailable", None: "not measured"}
    lines = [f"{reply['model']} on {reply['api']}"]
    if reply.get("measured_at"):
        lines.append(f"Measured {reply['measured_at']}")
    choices = ", ".join(render.effort_label(reply, value)
                        for value in render.effort_values(reply))
    lines.append(f"Thinking effort · {choices}")
    if (capability := reply.get("thinking_effort")) and not capability["exhaustive"]:
        lines.append("Additional effort values are unverified.")
    lines += [f"  {name}: {words[honoured]}"
              for name, honoured in reply["features"].items()]
    if reply.get("tools_error"):
        lines.append(reply["tools_error"])
    return print_reply(args, out, reply, "\n".join(lines))


def model_utilities_command(connection, args, out):
    reply = connection.utilities(model=args.model)
    lines = []
    for name, cap in (reply.get("capabilities") or {}).items():
        status = "auto unavailable"
        current = cap.get("auto_service")
        detail = f"auto -> {current}" if current else status
        services = ", ".join(
            f"{svc['name']}{'' if svc.get('available') else ' (unavailable)'}"
            for svc in (cap.get("services") or ())
        )
        lines.append(
            f"{name}: {detail}" + (f" [{services}]" if services else "")
        )
    return print_reply(args, out, reply, "\n".join(lines) or "No utilities.")


def sign_in_server(connection, name, registration_id=None):
    servers = [row for row in connection.servers()["servers"] if row.get("auth")]
    if name is not None:
        servers = [row for row in servers if row["name"] == name]
    elif registration_id is not None and len(servers) > 1:
        servers = [row for row in servers if any(
            account["registration_id"] == registration_id for account in row["accounts"]
        )]
    if len(servers) != 1:
        raise ValueError("Choose a model server with sign-in.")
    return servers[0]


def read_callback(stdin):
    if not stdin.isatty():
        return stdin.readline().strip()
    import getpass
    import warnings

    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            return getpass.getpass("Paste callback URL: ").strip()
        except getpass.GetPassWarning:
            raise ValueError("A terminal with masked input is required.") from None


def model_login_command(connection, args, out):
    server = sign_in_server(connection, args.server, args.account)
    name, title = server["name"], server["auth_title"]
    if args.manual and server["auth_flow"] != "pkce_loopback":
        raise ValueError(f"{title} sign-in uses a device code.")
    attempt = connection.login_start(
        name, registration_id=args.account, new_account=args.new_account,
        replace=args.replace, device_name=args.device_name,
    )
    login_id = attempt["login_id"]
    try:
        if attempt["flow"] == "device_code":
            out(f"Open {attempt['verification_uri']} and enter {attempt['user_code']} to sign in with {title}.")
            url = attempt["verification_uri"]
        else:
            url = attempt["auth_url"]
            out(f"Open this link to sign in with {title}\n{url}")
        if not args.no_browser and args.stdin.isatty():
            with suppress(webbrowser.Error, OSError):
                webbrowser.open(url)
        if args.manual:
            callback_url = read_callback(args.stdin)
            if not callback_url:
                raise ValueError("Paste the callback URL to finish signing in.")
            try:
                connection.login_complete(name, login_id, callback_url)
            finally:
                del callback_url
        while True:
            reply = connection.login_status(login_id, name=name)
            status = reply["status"]
            if status != "pending":
                break
            time.sleep(0.5)
    except KeyboardInterrupt:
        with suppress(ProtocolError, OSError, NotRunning):
            connection.login_cancel(login_id, name=name)
        out("Sign-in cancelled.")
        return 1
    if status != "completed":
        raise ProtocolError(reply.get("login_error") or f"{title} sign-in {status}.")
    out("Sign-in completed.")
    if account := reply["account"]:
        out(f"Active account: {account_display(account)}.")
        if not account["inference_ready"]:
            out("The active account is signed in but cannot run models. See zero model server list.")
    return 0


def model_logout_command(connection, args, out):
    server = sign_in_server(connection, args.server, args.account)
    reply = connection.logout(server["name"], registration_id=args.account, force_local=args.force_local)
    return print_reply(args, out, reply, render.disconnect_text(reply["revocation"]))


def account_display(account):
    label = account["account_label"]
    if hint := account.get("agent_name_hint"):
        return f"{label} · {hint}"
    return label


def account_text(account):
    if account["disconnect_pending"]:
        status = "Disconnect pending"
    elif account["active"] and account["signed_in"]:
        status = "Active"
    else:
        status = "Signed in" if account["signed_in"] else "Signed out"
    parts = [account["server"], account["registration_id"], account["account_label"]]
    if hint := account.get("agent_name_hint"):
        parts.append(hint)
    parts.append(status)
    return "  ".join(parts)


def model_accounts_command(connection, args, out):
    retry = args.retry_disconnect
    if args.force_local and retry is None:
        raise ValueError("--force-local requires --retry-disconnect.")
    reply = connection.account_list(args.server)
    rows = reply["accounts"]
    if retry is None and args.use is None:
        return print_reply(args, out, reply, "\n".join(map(account_text, rows)) or "No saved sign-in accounts.")
    if retry is not None:
        pending = [row for row in rows if row["disconnect_pending"]
                   and (not retry or row["registration_id"] == retry)]
        if len(pending) != 1:
            raise ValueError("Choose one account with a pending disconnect by its registration ID and server.")
        account = pending[0]
        reply = connection.logout(account["server"], registration_id=account["registration_id"],
                                  force_local=args.force_local)
        return print_reply(args, out, reply, render.disconnect_text(reply["revocation"]))
    matches = [row for row in rows if row["registration_id"] == args.use]
    if len(matches) != 1:
        raise ValueError("Choose one signed-in account by its registration ID and server.")
    account = matches[0]
    reply = connection.account_use(account["server"], account["registration_id"])
    return print_reply(args, out, reply, account_text(reply["account"]))


def server_list_command(connection, args, out):
    reply = connection.servers()
    lines = [
        f"{row['name']}  "
        + (f"key {row['key_state']}  " if not row.get("auth") else "")
        + (f"{row['api']}  " if row.get("api") else "")
        + row["url"]
        for row in reply["servers"]
    ]
    for row in reply["servers"]:
        if row.get("auth"):
            if reason := row.get("not_ready_reason"):
                lines.append(reason)
            lines.extend("  " + account_text(account) for account in row.get("accounts", ()))
    lines.append(f"default model: {reply['default'] or 'none'}")
    if reply.get("not_ready_reason"):
        lines.append(f"(a new session couldn't start: {reply['not_ready_reason']})")
    return print_reply(args, out, reply, "\n".join(lines))


def key_of(args):
    """The key from stdin, when asked for; else None (the stored one)."""
    if not args.key_stdin:
        return None
    return args.stdin.read().strip()


def probe_command(connection, args, out):
    if args.name is None and args.url is None:
        raise ValueError("model server probe takes a NAME or --url")
    url, models = connection.probe(name=args.name, url=args.url,
                                   key=key_of(args))
    lines = [url] + [
        f"  {m['id']}" + (f"  ({m['context_window']} tokens)"
                          if m.get("context_window")
                          else "")
        for m in models
    ]
    return print_reply(args, out, {"ok": True, "url": url, "models": models},
                       "\n".join(lines))


def connect_command(connection, args, out):
    reply = connection.connect(
        args.name, args.model, url=args.url, key=key_of(args),
        context_window=args.context_window, title=args.title,
        default=True if args.default else None,
    )
    said = f"Connected {reply['model']}: its test call answered."
    if reply.get("default"):
        said += " New sessions use it."
    return print_reply(args, out, reply, said)


def disconnect_command(connection, args, out):
    reply = connection.disconnect(args.name)
    said = f"Removed {reply['removed']}."
    if reply.get("default_unset"):
        said += " New sessions have no model until one is connected."
    return print_reply(args, out, reply, said)


def pairs(items, what):
    """K=V items as a dict; ValueError for one without its =."""
    found = {}
    for item in items:
        key, equals, value = item.partition("=")
        if not equals or not key:
            raise ValueError(f"{what} {item!r} isn't K=V")
        found[key] = value
    return found


def mcp_row_line(row):
    """A server in a line: its name, state and tools, or its error."""
    where = row.get("url") or " ".join([row.get("command") or "",
                                        *row.get("args", [])])
    state = row["state"]
    if row.get("error") and state not in ("ready", "idle"):
        state = f"{state}: {row['error']}"
    elif state == "ready":
        state = f"ready, {row['tools']} tools"
    elif state == "idle":
        state = (
            f"idle, {row['tools']} tools"
            if row.get("cached")
            else "idle, not cached"
        )
    return f"{row['name']}  {where.strip()}  ({state})"


def mcp_list_command(connection, args, out):
    servers, notes = connection.mcp_servers()
    lines = [mcp_row_line(row) for row in servers] or [
        "No MCP server is listed: zero mcp add NAME -- COMMAND, or --url URL"]
    lines += [f"! {note}" for note in notes]
    return print_reply(args, out, {"ok": True, "servers": servers,
                                   "notes": notes}, "\n".join(lines))


def mcp_server_text(server):
    lines = [mcp_row_line(server)]
    meta = []
    if server.get("transport"):
        meta.append(f"transport {server['transport']}")
    if server.get("auth"):
        meta.append(f"auth {server['auth']}")
    if server.get("stateful"):
        meta.append("stateful")
    if copies := server.get("session_copies"):
        meta.append(f"{copies} session copies")
    caps = [name for name, flag in (("resources", "has_resources"), ("prompts", "has_prompts"))
            if server.get(flag)]
    if caps:
        meta.append("capabilities: " + ", ".join(caps))
    if meta:
        lines.append("  ".join(meta))
    if server.get("protocol_version"):
        lines.append(f"protocol {server['protocol_version']}")
    if server.get("instructions"):
        preview = " ".join(str(server["instructions"]).split())
        if len(preview) > 160:
            preview = preview[:160] + "…"
        lines.append(f"instructions: {preview}")
    truncated = False
    for tool in server.get("tool_list", []):
        full = tool["description"] or ""
        about = full.splitlines()[0][:100] if full else ""
        if len(full) > len(about):
            truncated = True
            omitted = len(full) - len(about)
            unit = "character" if omitted == 1 else "characters"
            about += f"… [{omitted} more {unit}]"
        lines.append(f"  {tool['name']}  {about}")
    lines += [f"! {note}" for note in server.get("notes", [])]
    if server.get("stderr"):
        text = server["stderr"]
        omitted = f"[{len(text) - 500} earlier characters] …" if len(text) > 500 else ""
        lines.append("stderr: " + omitted + text[-500:])
        truncated |= bool(omitted)
    if truncated:
        lines.append("For the complete server reply, use zero mcp get NAME --json.")
    return "\n".join(lines)


def mcp_get_command(connection, args, out):
    server = connection.mcp_server(args.name)
    return print_reply(args, out, {"ok": True, "server": server},
                       mcp_server_text(server))


def mcp_add_command(connection, args, out):
    fields = {"url": args.url, "cwd": args.cwd,
              "transport": args.transport,
              "auth": args.auth,
              "oauth_scopes": args.oauth_scope or None,
              "oauth_client_id": args.oauth_client_id,
              "stateful": args.stateful or None,
              "outside_sandbox": args.outside_sandbox or None,
              "start_seconds": args.start_seconds,
              "call_seconds": args.call_seconds,
              "idle_seconds": args.idle_seconds,
              "headers": pairs(args.header, "--header") or None,
              "env": pairs(args.env, "--env") or None,
              "tools": [t.strip() for t in args.tools.split(",") if t.strip()]
              if args.tools else None}
    if args.words:
        fields["command"], fields["args"] = args.words[0], args.words[1:]
    if args.agent:
        # Copied whole, but for the tools, sandbox, stateful, source_name and idle overrides
        fields = {"from": args.agent, "source_name": args.source_name,
                  "tools": fields["tools"],
                  "outside_sandbox": fields["outside_sandbox"],
                  "stateful": fields["stateful"],
                  "idle_seconds": fields["idle_seconds"]}
    reply = connection.mcp_add(args.name, **fields)
    lines = [mcp_server_text(reply["server"])] if reply.get("server") else []
    lines += [f"! {note}" for note in reply.get("notes", [])]
    return print_reply(args, out, reply, "\n".join(lines))


def mcp_remove_command(connection, args, out):
    reply = connection.mcp_remove(args.name)
    return print_reply(args, out, reply, f"Removed {reply['removed']}.")


def mcp_login_command(connection, args, out):
    name = args.name
    attempt = connection.mcp_login_start(
        name,
        registration_id=args.account,
        new_account=args.new_account,
        replace=args.replace,
        device_name=args.device_name,
    )
    login_id = attempt["login_id"]
    try:
        url = attempt["auth_url"]
        out(f"Open this link to sign in to MCP server {name}\n{url}")
        if not args.no_browser and args.stdin.isatty():
            with suppress(webbrowser.Error, OSError):
                webbrowser.open(url)
        if args.manual:
            callback_url = read_callback(args.stdin)
            if not callback_url:
                raise ValueError("Paste the callback URL to finish signing in.")
            try:
                connection.mcp_login_complete(name, login_id, callback_url)
            finally:
                del callback_url
        while True:
            reply = connection.mcp_login_status(name, login_id)
            status = reply["status"]
            if status != "pending":
                break
            time.sleep(0.5)
    except KeyboardInterrupt:
        with suppress(ProtocolError, OSError, NotRunning):
            connection.mcp_login_cancel(name, login_id)
        out("Sign-in cancelled.")
        return 1
    if status != "completed":
        raise ProtocolError(reply.get("login_error") or f"MCP server {name} sign-in {status}.")
    out(f"Sign-in completed for MCP server {name}.")
    return 0


def mcp_logout_command(connection, args, out):
    reply = connection.mcp_logout(
        args.name, registration_id=args.account, force_local=args.force_local,
    )
    return print_reply(args, out, reply, render.disconnect_text(reply["revocation"]))


def mcp_secret_set_command(connection, args, out):
    if args.stdin.isatty():
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            try:
                value = getpass.getpass(f"Value for {args.var}: ")
            except getpass.GetPassWarning:
                raise ValueError("A terminal with masked input is required.") from None
    else:
        value = args.stdin.read().rstrip("\r\n")
    if not value:
        raise ValueError(f"Supply a non-empty value for {args.var} on stdin.")
    try:
        reply = connection.mcp_secret_set(args.name, args.var, value)
    finally:
        del value
    return print_reply(
        args, out, reply,
        f"Saved {args.var} for MCP server {args.name} ({reply['ref_id']}).",
    )


def setting_list_command(connection, args, out):
    reply = connection.settings_reply()
    lines = [f"{row['name']} = {json.dumps(row['value'])}  ({row['label']})"
             for row in reply["settings"]]
    if error := reply["error"]:
        lines.append(f"config.toml: {error}")
    return print_reply(args, out, reply, "\n".join(lines))


def setting_set_command(connection, args, out):
    try:
        value = json.loads(args.value)
    except json.JSONDecodeError:
        value = args.value
    reply = connection.set_setting(args.name, value)
    shown = ", ".join(f"{k} = {json.dumps(v)}" for k, v in reply["set"].items())
    return print_reply(args, out, reply, f"Set {shown}.")


def transcribe_command(connection, args, out):
    resolved = str(Path(args.path).expanduser().resolve())
    sid = session_id(connection, args.session) if args.session else None
    reply = connection.transcribe_audio(
        path=resolved,
        session=sid,
        model=args.model,
        service=args.service,
        language=args.language,
    )
    return print_reply(args, out, reply, reply.get("text", ""))


def speak_command(connection, args, out):
    sid = session_id(connection, args.session) if args.session else None
    text = text_of(args.text, getattr(args, "stdin", None)) if args.text else None
    if sid is None and not text:
        raise ValueError("speak needs TEXT or --session ID")
    reply = connection.synthesize_speech(
        session=sid,
        reply_entry_id=args.reply_entry_id,
        text=text,
        voice=args.voice,
        service=args.service,
        model=args.model,
    )
    audio_bytes = None
    if args.output or args.play or (not args.json and not reply.get("attachment_id")):
        if reply.get("audio_base64"):
            audio_bytes = base64.b64decode(reply["audio_base64"])
        elif reply.get("attachment_id"):
            audio_bytes = connection.read_attachment(
                reply["attachment_id"], session=sid,
            )
    if args.output and audio_bytes is not None:
        dest = Path(args.output).expanduser().resolve()
        dest.write_bytes(audio_bytes)
        return print_reply(
            args, out, reply, f"Wrote {len(audio_bytes):,} bytes to {dest}.",
        )
    if args.play and audio_bytes is not None:
        suffix = ".wav" if "wav" in (reply.get("media_type") or "") else ".mp3"
        player = audio.play_audio_bytes(audio_bytes, suffix=suffix)
        if player:
            return print_reply(args, out, reply, f"Played via {player}.")
        return print_reply(
            args, out, reply,
            "No local audio player found (use --output PATH to save audio).",
        )
    if reply.get("attachment_id"):
        note = "cached" if reply.get("cached") else "synthesized"
        return print_reply(
            args, out, reply,
            f"Speech {note}: attachment {reply['attachment_id']} "
            f"({reply.get('media_type', 'audio/wav')}, "
            f"{reply.get('size_bytes', 0):,} bytes).",
        )
    return print_reply(
        args, out, reply,
        f"Synthesized {reply.get('size_bytes', 0):,} bytes "
        f"({reply.get('media_type', 'audio/wav')}).",
    )
