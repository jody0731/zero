"""ZERO: what evals/run.py needs to run it.

ZERO runs its evals through a server of its own, as `zero` runs every session:
evals/run.py starts EVAL_HOST (its own data and socket folders, the exam room
hidden), sends each task over the socket, answers the asks as the task says,
and grades the session's log.
"""

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ZERO = HERE.parents[1]
# Imported by evals/run.py: core/ and assembly.py sit in ZERO's folder
if str(ZERO) not in sys.path:
    sys.path.insert(0, str(ZERO))

import assembly
from core import attribution, entries
from core.timeline import turns
from sessions.entries import to_line
from dev.evalkit.exam import EVAL_MODES  # noqa: E402,F401
from sessions.log import Log

# The server the evals start (eval_host.py)
EVAL_HOST = HERE / "eval_host.py"

_GRADER_TYPE = {
    "header": "session", "system_prompt": "system", "user_message": "user",
    "notice": "user", "assistant_reply": "assistant", "tool_result": "tool",
    "ask": "ask", "answer": "answer", "note": "note", "fork": "note",
    "compaction_notice": "note", "rewind": "rewind", "switch": "switch",
    "compaction_handoff": "compaction", "compaction_failed": "compaction_failed",
    "nothing_to_compact": "nothing_to_compact", "step": "step",
    "turn_end": "turn_end", "retry": "retry",
}


def story_records(records):
    """Project v7 `LogRecord`s into the grader rows shared with v5/v6 evals."""
    rows = []
    for record in records:
        entry = record.entry
        spec = entries.SPECS.get(entry.type)
        kind = _GRADER_TYPE.get(spec.role, entry.type) if spec else entry.type
        row = {
            **entries.thaw(entry.fields or {}),
            "seq": record.seq, "time": record.time, "type": kind,
        }
        if entries.has(entry, "notice"):
            row["text"] = attribution.delivered_text(entry)
        elif entries.has(entry, "assistant_reply"):
            message = {"role": "assistant"}
            if content := entries.project(entry):
                message["content"] = content
            calls = [
                {"id": entries.call_id(call), "type": "function",
                 "function": {"name": call.get("name"),
                              "arguments": call.get("arguments")}}
                for call in entries.tool_calls(entry)
            ]
            if calls:
                message["tool_calls"] = calls
            row["message"] = message
        elif entries.has(entry, "tool_result") and "call" not in row:
            row["call"] = entries.linked_to(entry, "answers")
        elif entries.has(entry, "ask"):
            row.setdefault("ask", entry.id)
            if call := entries.linked_to(entry, "asks_about"):
                row.setdefault("call", call)
        elif entries.has(entry, "answer"):
            if ask := entries.linked_to(entry, "answers"):
                row.setdefault("ask", ask)
        rows.append(row)
    return rows


def session_records(path):
    """Read an eval host's own log for grading and cost accounting."""
    return Log(path).branch()


def trajectory(records):
    return (to_line(record) for record in records)


def run_settings(records):
    return records[0].entry.get("settings", {})


def last_turn(records):
    """A session's last turn and the settings it ran with."""
    return turns(records)[-1], run_settings(records)
