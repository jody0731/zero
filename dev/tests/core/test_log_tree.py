"""The log as a tree: a record's parent is the one before it unless it
names another, the current branch is the path back from the last record,
and the context follows it. A log no rewind has branched reads as it did."""

import json

import pytest

from core import attribution, entries, replay as replay_log, timeline
from dev.evalkit.scripted import ScriptedModel
from helpers import entry_records
from server.admission import Message
from components.model.apis import chat_completions
from components.model.apis import responses
from sessions.entries import build_record
from sessions.log import Log, write_copy

T = "2026-11-09T10:00:00-05:00"


def projection(record):
    entry = replay_log.model_entry(entry_records([record])[0])
    return {"content": entries.project(entry)}


def record(seq, type, **fields):
    return entry_records([{"seq": seq, "time": T, "type": type, **fields}])[0]


def user(seq, text, **fields):
    return record(seq, "user", text=text, **fields)


def answer(seq, text):
    return record(seq, "assistant", step=1, message={"role": "assistant",
                                                     "content": text})


def header():
    return build_record(1, "session", recorded_at=T, fields={
        "format": timeline.LOG_FORMAT, "model": "m", "mode": "workspace",
        "settings": {}, "hooks": [], "system_prompt": "You are ZERO.",
    })


def straight():
    """Two turns, no rewind."""
    return [
        header(),
        user(2, "first"), answer(3, "one"), record(4, "turn_end", outcome="answered"),
        user(5, "second"), answer(6, "two"), record(7, "turn_end", outcome="answered"),
    ]


def test_a_log_no_rewind_has_branched_is_its_own_branch():
    records = straight()
    assert timeline.branch(records) is records
    assert [r.seq for r in timeline.rewind_points(records)] == [2, 5]


def test_a_rewind_leaves_the_records_after_its_point_off_the_branch():
    records = straight() + [
        record(8, "rewind", parent=4, left_from=5, left_to=7, text="[Rewound]"),
        user(9, "second, again"),
    ]
    assert [r.seq for r in timeline.branch(records)] == [1, 2, 3, 4, 8, 9]
    # The context: the branch, the rewind's note where it happened
    conversation = replay_log.replay(entry_records(records))
    contents = [entries.project(node) for node in conversation]
    assert contents[0] == "You are ZERO."
    assert "[Rewound]" in contents
    assert not any("two" == c for c in contents)


def test_rewinds_inside_rewinds_follow_each_named_parent():
    records = straight() + [
        record(8, "rewind", parent=4, left_from=5, left_to=7, text="r1"),
        user(9, "b"), answer(10, "b1"), record(11, "turn_end", outcome="answered"),
        record(12, "rewind", parent=1, left_from=2, left_to=11, text="r2"),
        user(13, "c"),
    ]
    assert [r.seq for r in timeline.branch(records)] == [1, 12, 13]
    # The same view taken again changes nothing
    path = timeline.branch(records)
    assert timeline.branch(path) == path


def test_only_the_users_own_messages_that_start_a_turn_are_points():
    records = [
        header(),
        user(2, "go"), user(3, "steer", steer=True),
        user(4, "job done", source="job"), user(5, "[continue]", **{"continue": True}),
        user(6, "again"),
    ]
    attribution.NOTICES.setdefault("job", "a background job")
    assert [r.seq for r in timeline.rewind_points(records)] == [2, 6]
    with pytest.raises(ValueError, match="isn't one of the user's messages"):
        timeline.left_behind_by(records, 3)
    with pytest.raises(ValueError, match="isn't on the conversation's current branch"):
        timeline.left_behind_by(records, 99)
    parent, left = timeline.left_behind_by(records, 6)
    assert parent.seq == 5 and [r.seq for r in left] == [6]


def test_replay_omits_discarded_turns_without_changing_the_log(make_runtime):
    model = ScriptedModel([{"content": "Keep this answer"}, {"content": "search 1"}])
    runtime = make_runtime({"First": model})
    sid = runtime.admit(Message("first", "First", source="cli"))["session"]
    runtime.start()
    assert runtime.wait(timeout=5)
    runtime.admit(Message("second", "stale request", sid, source="cli"))
    assert runtime.wait(timeout=5)
    log = runtime.log(sid)
    original = log.path.read_bytes()
    point = runtime.rewind_points(sid)[0]
    assert point["text"] == "stale request"
    child = runtime.fork(sid, seq=point["seq"])["session"]["id"]
    assert log.path.read_bytes() == original
    runtime.rewind(sid, point["seq"])
    assert log.path.read_bytes().startswith(original)
    for branch in (log, runtime.log(child)):
        visible = [entries.project(node) for node in replay_log.replay(branch.records())]
        assert "Keep this answer" in visible
        assert "stale request" not in str(visible)
        assert "search 1" not in str(visible)
    literal = "The user's messages there: stale request"
    assert projection(record(10, "note", kind="other", text=literal))["content"] == literal


def test_tool_results_stay_together_across_a_parked_call_and_restart_notice():
    calls = [{"id": cid, "function": {"name": "read_file", "arguments": "{}"}}
             for cid in ("first", "second")]
    records = [
        header(), user(2, "read both"),
        record(3, "assistant", message={"role": "assistant", "tool_calls": calls}),
        record(4, "note", kind="scratch", text="New scratch folder."),
        record(5, "tool", call="first", result="one"),
        user(6, "Keep going", steer=True),
        record(7, "tool", call="second", result="two"),
    ]
    conversation = replay_log.replay(entry_records(records))
    model = chat_completions.messages(conversation)
    assert [m["role"] for m in model] == [
        "system", "user", "assistant", "tool", "tool", "user", "user"]
    assert [m["tool_call_id"] for m in model[3:5]] == ["first", "second"]
    assert model[5]["content"] == "New scratch folder."
    assert model[6]["content"].startswith("Keep going")
    _, items = responses.items(conversation)
    assert [item["type"] for item in items] == [
        "message", "function_call", "function_call",
        "function_call_output", "function_call_output", "message", "message",
    ]
    assert items[5]["content"] == "New scratch folder."
    assert items[6]["content"].startswith("Keep going")
    assert [(item["type"], item["call_id"]) for item in items if "call_id" in item] == [
        ("function_call", "first"), ("function_call", "second"),
        ("function_call_output", "first"), ("function_call_output", "second")]


def test_a_notice_from_a_part_left_behind_says_where_it_started():
    attribution.NOTICES.setdefault("job", "a background job")
    notice = user(9, "Job j-1 ended.", source="job", started_from_seq=6,
                  left_behind=True)
    text = projection(notice)["content"]
    assert text.startswith('<notice from="job">\n[This started from record 6 of '
                           "this session's log, on a part of the conversation a "
                           "rewind left behind.]\nJob j-1 ended.")
    # One whose sender started on the branch reads as before
    plain = projection(user(9, "Job j-1 ended.", source="job", started_from_seq=3))
    assert plain["content"].startswith('<notice from="job">\nJob j-1 ended.')


def test_a_log_numbers_on_from_its_last_record_and_reads_its_branch(tmp_path):
    path = tmp_path / "s.jsonl"
    # A fork's copy: its parent's branch, numbers kept, a gap where it rewound
    copied = straight()[:4] + [
        record(8, "rewind", parent=4, left_from=5, left_to=7, text="r"),
        user(9, "again"),
    ]
    write_copy(path, entry_records(copied))
    with pytest.raises(FileExistsError):
        write_copy(path, entry_records(copied))
    log = Log(path)
    assert log.first_record() == entry_records(copied)[0]
    added = log.append("assistant", step=1, entry=entries.make(
        "assistant_reply", entries=(entries.make("text", fields={"text": "ok"}),)))
    assert added.seq == 10
    assert [r.seq for r in log.branch()] == [1, 2, 3, 4, 8, 9, 10]
    lines = path.read_text().splitlines()
    assert json.loads(lines[-1])["seq"] == 10
