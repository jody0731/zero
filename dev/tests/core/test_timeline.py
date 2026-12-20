"""Timeline records retain their typed envelopes and valid parent chain."""

import json
from dataclasses import FrozenInstanceError, replace

import pytest

from core import entries, timeline
from sessions import repair
from sessions.entries import build_record, to_line
from sessions.log import Log


def test_log_record_is_frozen_and_time_comes_from_its_entry():
    entry = entries.Entry("test/message", created_at="2026-11-21T10:00:00-05:00")
    record = timeline.LogRecord(2, entry, 1)
    assert record.time == entry.created_at
    assert record.parent == 1
    assert not hasattr(record, "get")
    with pytest.raises(FrozenInstanceError):
        record.seq = 3


def test_parent_chain_refuses_a_forward_link():
    entry = entries.Entry("test/message")
    with pytest.raises(ValueError, match="parent must precede"):
        timeline.branch([timeline.LogRecord(1, entry, 2), timeline.LogRecord(2, entry)])


def test_future_marker_is_read_only_at_the_stream_header():
    wire = {
        "seq": 2, "format": timeline.LOG_FORMAT + 1,
        "entry": {"type": "test/message", "id": "a", "origin": "system",
                  "created_at": "2026-11-21T10:00:00-05:00"},
    }
    assert timeline.read_record(wire).log_format is None
    with pytest.raises(timeline.NewerLog):
        timeline.read_record(wire, first=True)


@pytest.mark.parametrize(("version", "error"), [
    *((version, timeline.OldLog) for version in range(1, timeline.LOG_FORMAT)),
    (timeline.LOG_FORMAT + 1, timeline.NewerLog),
])
def test_the_first_record_rejects_unsupported_formats(version, error):
    header = to_line(build_record(1, "session"))
    header["format"] = version
    with pytest.raises(error):
        timeline.read_prefix(json.dumps(header).encode() + b"\n", "session")


@pytest.mark.parametrize("version", [10, 11, 12])
@pytest.mark.parametrize("opening", [
    {"entry": {}},
    {"seq": 1, "entry": {}},
    {"seq": 1, "entry": {"type": "test/header", "id": ""}},
    {"seq": 1, "parent": 1, "entry": {"type": "test/header", "id": "header"}},
])
def test_a_version_marker_does_not_turn_a_malformed_opening_into_a_version_refusal(version, opening):
    with pytest.raises(ValueError) as error:
        timeline.read_record({**opening, "format": version}, first=True)
    assert type(error.value) is ValueError


def test_a_future_version_only_needs_a_valid_outer_envelope():
    future = timeline.LOG_FORMAT + 1
    opening = {"seq": 1, "parent": 0, "entry": {"type": "test/header", "id": "future"}, "format": future}
    with pytest.raises(timeline.NewerLog) as error:
        timeline.read_record(opening, first=True)
    assert error.value.found == future


@pytest.mark.parametrize("version", [8, 9, 10, 11])
def test_a_flat_opening_with_a_native_version_is_damage(version):
    with pytest.raises(ValueError, match=f"a format {version} log line needs an entry") as error:
        timeline.read_record({"seq": 1, "type": "session", "format": version}, first=True)
    assert type(error.value) is ValueError


@pytest.mark.parametrize("line", [
    b'{"type": "junk"}\n',
    b'{"type": "session", "format": 10}\n',
    b'{"type": "session", "format": 12}\n',
])
def test_a_legacy_shaped_line_inside_a_current_log_is_repairable(tmp_path, line):
    log = Log(tmp_path / "session.jsonl")
    header = log.append("session")
    user = log.append("user", inbox="turn", text="Work")
    with pytest.raises(ValueError, match="a log line needs an entry") as error:
        timeline.read_line(line, user)
    assert type(error.value) is ValueError
    log.append_repair(line)
    damaged = timeline.read_prefix(log.path.read_bytes(), log.path.stem)
    assert damaged.records == (header, user) and damaged.invalid_offset is not None
    receipt = repair.record_failure(log, "turn", "Damaged record")
    recovered = timeline.read_prefix(log.path.read_bytes(), log.path.stem)
    assert recovered.records == (header, user, receipt)
    assert recovered.repairs == (receipt,) and recovered.invalid_offset is None


@pytest.mark.parametrize(("version", "error"), [
    (10, timeline.OldLog),
    (11, timeline.OldLog),
    (timeline.LOG_FORMAT, None),
    (timeline.LOG_FORMAT + 1, timeline.NewerLog),
])
def test_replacement_header_checks_its_version_only_for_its_own_session(version, error):
    header = replace(build_record(1, "session", parent=0, entry_id=timeline.repair_header_id("owner")),
                     log_format=version)
    data = b'{"format": 10, "entry": {}}\n' + json.dumps({**to_line(header), "format": version}).encode() + b"\n"
    unrelated = timeline.read_prefix(data, "foreign")
    assert unrelated.invalid_offset == 0 and not unrelated.records
    if error is None:
        recovered = timeline.read_prefix(data, "owner")
        assert recovered.records == (header,) and recovered.repairs == (header,)
        assert recovered.invalid_offset is None
    else:
        with pytest.raises(error) as refusal:
            timeline.read_prefix(data, "owner")
        assert refusal.value.found == version


@pytest.mark.parametrize("closed", [None, "not_started", "unknown"])
def test_tool_progress_supersedes_quota_but_recovery_closures_do_not(closed):
    failure = entries.root("compaction_failed", "system", reason="line",
                           model_failure={"provider_code": "insufficient_quota"})
    result = entries.root("tool_result", "tool", closed=closed)
    receipt = timeline.LogRecord(1, failure)
    found = timeline.recorded_stop([receipt, timeline.LogRecord(2, result)])
    assert found is (receipt if closed else None)


@pytest.mark.parametrize("progress", [
    entries.root("retry", "system", retry=1),
    entries.root("user_message", "user", steer=True),
    entries.root("step", "system", step=1),
    entries.root("note", "system", kind="fallback"),
])
def test_turn_progress_supersedes_optional_compaction(progress):
    failure = entries.root("compaction_failed", "system", reason="line",
                           model_failure={"provider_code": "insufficient_quota"})
    records = [timeline.LogRecord(1, failure), timeline.LogRecord(2, progress)]
    assert timeline.recorded_stop(records) is None


def test_turn_times_exclude_each_restart_gap():
    records = [
        (entries.root("user_message", "user"), "09:00:00"),
        (entries.root("ask", "system"), "09:00:50"),
        (entries.root("answer", "user", waited=60), "09:01:50"),
        (entries.root("note", "system", kind="restarted"), "13:00:00"),
        (entries.root("retry", "system", retry=1), "13:00:10"),
        (entries.root("note", "system", kind="restarted"), "20:00:00"),
        (entries.root("assistant_reply", "model"), "20:00:30"),
    ]
    timed = [
        timeline.LogRecord(seq, replace(entry, created_at=f"2026-11-29T{stamp}-05:00"))
        for seq, (entry, stamp) in enumerate(records, 1)
    ]
    assert timeline.turn_times(timed) == (150.0, 60.0)


@pytest.mark.parametrize("bad", [
    "send",
    {"action": "unknown"},
    {"action": "suppress", "extra": 1},
    {"action": "send"},
    {"action": "send", "title": "Child", "incomplete": False},
    {"action": "send", "title": 123, "incomplete": False, "use": {
        "seconds": 0.0, "weighted_tokens": 0.0, "prompt_tokens": 0,
        "cached_tokens": 0, "completion_tokens": 0, "dollars": 0.0,
    }},
    {"action": "send", "title": "Child", "incomplete": 0, "use": {
        "seconds": 0.0, "weighted_tokens": 0.0, "prompt_tokens": 0,
        "cached_tokens": 0, "completion_tokens": 0, "dollars": 0.0,
    }},
    {"action": "send", "title": "Child", "incomplete": False, "use": {
        "seconds": -1.0, "weighted_tokens": 0.0, "prompt_tokens": 0,
        "cached_tokens": 0, "completion_tokens": 0, "dollars": 0.0,
    }},
    {"action": "send", "title": "Child", "incomplete": False, "use": {
        "seconds": 0.0, "weighted_tokens": 0.0, "prompt_tokens": True,
        "cached_tokens": 0, "completion_tokens": 0, "dollars": 0.0,
    }},
])
def test_validate_terminal_notice_rejects_malformed_snapshots(bad):
    entry = entries.root("turn_end", "system", inbox="m1", outcome="answered", terminal_notice=bad)
    record = timeline.LogRecord(2, entry)
    with pytest.raises(ValueError, match="malformed terminal_notice snapshot"):
        timeline.validate_record(record)


def test_validate_terminal_notice_accepts_canonical_send_and_suppress():
    valid_send = {
        "action": "send", "title": "Child", "incomplete": False,
        "use": {
            "seconds": 1.5, "weighted_tokens": 120.0, "prompt_tokens": 100,
            "cached_tokens": 20, "completion_tokens": 20, "dollars": 0.001,
        },
    }
    for snapshot in ({"action": "suppress"}, valid_send):
        entry = entries.root("turn_end", "system", inbox="m1", outcome="answered", terminal_notice=snapshot)
        assert timeline.validate_record(timeline.LogRecord(2, entry)).entry is entry


@pytest.mark.parametrize(("fields", "diagnostic"), [
    ({}, "outcome must be a nonempty string"),
    *[({"outcome": outcome, "answer": 7}, "answer must be a string")
      for outcome in ("answered", "failed", "interrupted")],
])
def test_turn_end_requires_an_outcome_and_a_text_answer_when_present(fields, diagnostic):
    entry = entries.root("turn_end", "system", **fields)
    with pytest.raises(ValueError, match=diagnostic):
        timeline.validate_record(timeline.LogRecord(2, entry))


@pytest.mark.parametrize("outcome", ["answered", "failed", "interrupted"])
@pytest.mark.parametrize("answer", [{}, {"answer": ""}], ids=["omitted", "empty"])
def test_turn_end_accepts_an_omitted_or_empty_answer(outcome, answer):
    record = build_record(2, "turn_end", fields={"outcome": outcome, **answer})
    assert timeline.validate_record(record) is record


@pytest.mark.parametrize("fresh", [False, True])
def test_terminal_answer_uses_the_saved_reply_before_a_rewind_or_fresh_boundary(fresh):
    log = [
        build_record(1, "session"),
        build_record(2, "user", fields={"text": "Try a different approach."}),
        build_record(3, "assistant", fields={
            "entries": (entries.make("text", fields={"text": "Abandoned reply."}),),
        }),
        build_record(4, "user", parent=1, fields={"text": "Use this approach."}),
        build_record(5, "assistant", fields={
            "entries": (entries.make("text", fields={"text": "Saved reply."}),),
        }),
    ]
    if fresh:
        log.append(build_record(6, "context/compaction_handoff", fields={"fresh": True}))
    end = build_record(len(log) + 1, "turn_end", fields={"outcome": "answered"})
    assert timeline.terminal_answer((*log, end), end) == "Saved reply."
