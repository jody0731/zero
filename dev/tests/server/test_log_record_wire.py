"""Project current log records into typed wire entries."""

import json
from types import SimpleNamespace

from core import attribution, timeline
from protocol import entries as wire_entries, version
from server import replies
from server.server import Server
from helpers import entry_records


STAMP = "2026-07-01T09:00:00-04:00"

ALLOWED_TOP_KEYS = {
    "seq", "time", "entry", "parent",
    "audience", "sender_name", "notice_source", "call_summaries",
}


def node(kind, fields, *, origin=None, identifier=None, children=None, links=None):
    found = {"type": kind, "fields": fields}
    if origin is not None:
        found["origin"] = origin
    if identifier is not None:
        found["id"] = identifier
    if children is not None:
        found["entries"] = children
    if links is not None:
        found["links"] = [{"relation": relation, "target_id": target}
                          for relation, target in links]
    return found


def entry_lines(log_format=timeline.LOG_FORMAT):
    records = [
        node("sessions/header", {
            "model": "primary", "mode": "workspace", "format": log_format,
            "forked_from": {"session": "parent", "seq": 3, "ancestors": ["parent"]},
            "settings": {"price": [0.4, 0.2, 0.8]},
        }, origin="system", children=[
            node("sessions/system_prompt", {"text": "Hidden prompt"}),
        ]),
        node("chat/user_message", {
            "text": "Read the résumé", "source": "cli", "inbox": "message-1",
        }, origin="user"),
        node("sessions/notice", {
            "text": "Job finished", "summary": "Job finished", "source": "job",
            "reference": "job-1", "sender_session": "helper",
        }, origin="system", children=[
            node("chat/text", {"text": "Job finished. Last output: ready"},
                 origin="tool"),
        ]),
        node("chat/assistant_reply", {
            "step": 1, "finish_reason": "tool_calls", "prompt_tokens": 1200,
            "cached_tokens": 900, "completion_tokens": 10, "model_seconds": 2.0,
            "retries": 1, "fallback": "secondary", "price": [0.6, 0.3, 0.9],
        }, origin="model", children=[
            node("chat/text", {"text": "I'll read that."}),
            node("chat/reasoning", {
                "text": "This may need a file", "route": "private",
            }),
            node("tools/call", {"name": "read_file", "arguments": '{"path":"note.txt"}'},
                 identifier="call-1"),
            node("model/provider_item", {"route": "private", "item": "opaque token"}),
        ]),
        node("sessions/ask", {
            "ask": "ask-1", "step": 1, "kind": "permission", "tool": "read_file",
            "command": "read note.txt", "why": "Open it", "reason": "outside",
            "call": "call-1", "choices": ["yes", "session", "no"],
            "notes": {"offer_text": "these files", "session_scope": "this tree"},
        }, origin="system", identifier="ask-1", links=[("asks_about", "call-1")]),
        node("sessions/answer", {
            "ask": "ask-1", "kind": "permission", "yes": True,
            "source": "mcp", "sender_session": "helper", "inbox": "approval-1",
            "text": "Yes", "choice": "yes",
        }, origin="user", links=[("answers", "ask-1")]),
        node("tools/result", {
            "step": 1, "tool": "read_file", "arguments": '{"path":"note.txt"}',
            "result": "Contents:\nfound", "ran": True, "denied": False,
            "bad_call": False, "output_at": 10, "saved_path": "result.txt",
            "fields": {"exit_code": 0, "wall_seconds": 0.01},
        }, origin="tool", links=[("answers", "call-1")]),
        node("context/compaction_handoff", {
            "reason": "automatic", "tokens_before": 1230, "tokens_after": 8,
            "instructions": {"user": "Preserve the answer"}, "cleared": {"7": "saved"},
        }, origin="system", children=[
            node("sessions/system_prompt", {"text": "Another hidden prompt"}),
            node("chat/text", {"text": "The file was read."}, origin="model"),
        ]),
        node("sessions/switch_note", {
            "text": "Switched models", "kind": "switch", "to": {"model": "other"},
        }, origin="system"),
        node("sessions/rewind_note", {
            "text": "Rewound", "left_from": 8, "left_to": 9,
        }, origin="system", links=[("rewinds_to", "entry-7")]),
        node("sessions/ask", {
            "ask": "ask-2", "kind": "secret", "command": "A private input",
            "tool": "credentials", "choices": ["no"], "choice_labels": {"no": "Skip"},
            "notes": {"private_input": {"name": "masked input"}},
        }, origin="system", identifier="ask-2"),
        node("model/provider_item", {"private": "continuation"}, origin="model"),
        node("new/entry", {"text": "future field"}, origin="system"),
    ]
    lines = []
    for seq, entry in enumerate(records, 1):
        root = {"id": f"entry-{seq}", **entry, "created_at": STAMP}
        lines.append({"seq": seq, "entry": root})
    lines[0].update(type="session", format=log_format)
    lines[9]["parent"] = 7
    return lines


def folded_reply_lines():
    answer = {
        "answer": "Saved reply", "why": "Because", "next": {"user": "", "zero": ""},
    }
    answer_only = {**answer, "why": ""}
    return [
        {"seq": 1, "time": STAMP, "type": "session",
         "mode": "workspace", "model": "primary", "settings": {}},
        {"seq": 2, "time": STAMP, "type": "user", "text": "What happened?"},
        {"seq": 3, "time": STAMP, "type": "assistant", "finish_reason": "stop",
         "message": {"content": "Prior API content", "provider_state": {
             "route": "previous", "trace": "opaque legacy token",
         }}, "reply": answer, "prompt_tokens": 100},
        {"seq": 4, "time": STAMP, "type": "turn_end", "outcome": "answered",
         "reply": answer_only, "answer": "Saved reply", "seconds": 4.0,
         "agent_seconds": 1.5, "wait_seconds": 2.5},
    ]


def test_entry_record_wire_packets():
    branch = tuple(map(timeline.read_record, entry_lines()))
    folded = entry_records(folded_reply_lines())
    origins = [
        pair for sid, log in (("branch", branch), ("folded", folded))
        for pair in attribution.record_sessions(log, sid, lambda parent: None)
    ]
    # Wholly-private top-level model/provider_item (seq 12) returns None
    assert replies.record(branch[11], session="branch") is None
    assert replies.event({"record": branch[11], "record_session": "branch"}) is None

    records = [
        item for row, origin in origins
        if (item := replies.record(row, session=origin)) is not None
    ]
    packet = {"ok": True, "records": records}
    assert all(set(item) <= ALLOWED_TOP_KEYS for item in records)
    assert all("type" not in item for item in records)
    assert packet["records"] == records

    events = [
        ev for row, origin in origins
        if (ev := replies.event({"record": row, "record_session": origin})) is not None
    ]
    assert [event["record"] for event in events] == records

    user, notice, assistant = records[1], records[2], records[3]
    assert wire_entries.interaction(user)["target"] == {"session": "parent"}
    assert wire_entries.is_notice(notice)
    assert notice["notice_source"] == "a background job"
    assert wire_entries.message_text(notice) == "Job finished. Last output: ready"
    assert wire_entries.field(assistant, "cached_tokens") == 900
    assert wire_entries.field(assistant, "fallback") == "secondary"
    assert assistant["call_summaries"] == {"call-1": "read note.txt"}
    assert wire_entries.assistant_text(assistant) == "I'll read that."
    assert wire_entries.assistant_reasoning(assistant) == "This may need a file"
    assert "opaque" not in json.dumps(packet)

    ask_perm, answer_perm, tool_res, handoff, switch_note, rewind = records[4:10]
    assert "choice_labels" in wire_entries.fields_of(ask_perm)
    assert wire_entries.field(tool_res, "fields") == {
        "exit_code": 0, "wall_seconds": 0.01,
    }
    assert wire_entries.compaction_summary(handoff) == "The file was read."
    assert wire_entries.field(handoff, "instructions") == {
        "user": "Preserve the answer",
    }
    assert switch_note["audience"] == "model"
    assert wire_entries.field(switch_note, "to") == {"model": "other"}
    assert rewind["parent"] == 7

    # A fold without extra sections is stripped on turn_end
    folded_assistant, folded_turn_end = records[-2], records[-1]
    assert wire_entries.field(folded_assistant, "reply")["why"] == "Because"
    assert "reply" not in wire_entries.fields_of(folded_turn_end)


def test_draft_packet_is_already_projected():
    event = {"draft": {
        "step": 2, "text": "Working…", "reasoning": 18, "calls": ["read_file"],
    }}
    assert replies.event(event) is event
    packet = Server.encode_reply(SimpleNamespace(reply_check=None), "session/watch", event,
                                 version.PROTOCOL, "event")
    assert packet.endswith(b"\n") and json.loads(packet) == event


def test_protocol_ask_and_answer_use_the_native_identifiers():
    ask, answer = entry_lines()[4:6]
    del ask["entry"]["fields"]["ask"], ask["entry"]["fields"]["call"]
    del answer["entry"]["fields"]["ask"]
    opened, answered = [
        replies.record(timeline.read_record(line)) for line in (ask, answer)
    ]
    assert wire_entries.ask_id(opened) == wire_entries.ask_id(answered) == "ask-1"
    assert wire_entries.tool_call_id(opened) == "call-1"
