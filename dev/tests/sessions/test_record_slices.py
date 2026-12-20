"""A Log's typed snapshots and folds stay stable as its file changes."""

import json
import os
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from core import entries, timeline
from sessions import log as log_module, repair
from sessions.log import Log, RecordSlice, write_copy


def seqs(records):
    return [record.seq for record in records]


def test_slices_keep_their_bounds_across_appends_and_rewinds(tmp_path):
    log = Log(tmp_path / "slice.jsonl")
    header = log.append("session", settings={"context_limit": 1000})
    log.append("user", text="First")
    log.append("note", text="Work")
    all_records = log.records()
    branch = log.branch()
    backwards = branch[::-2]

    assert isinstance(branch, Sequence)
    assert isinstance(backwards, RecordSlice)
    assert backwards._source is branch._source
    assert backwards[0] is branch[-1]
    assert backwards[-1] is header
    assert list(reversed(backwards)) == [header, branch[-1]]
    assert seqs(backwards[::-1]) == [1, 3]
    assert branch[1:] == all_records[1:]
    assert branch != list(branch)
    with pytest.raises(IndexError):
        branch[3]
    with pytest.raises(TypeError):
        branch[0] = branch[-1]

    log.append("rewind", text="Rewind", parent=1, left_from=2, left_to=3)
    log.append("user", text="Second")
    assert seqs(log.branch()) == [1, 4, 5]
    assert seqs(log.records()) == [1, 2, 3, 4, 5]
    assert seqs(all_records) == seqs(branch) == [1, 2, 3]
    assert seqs(backwards) == [3, 1]
    assert log.records()[0] is header
    assert log.records() == Log(log.path).records()


def test_unchanged_reads_and_cached_folds_do_not_open_the_file(tmp_path, monkeypatch):
    log = Log(tmp_path / "meter.jsonl")
    header = log.append("session", model="test", settings={"context_limit": 1000})
    user = log.append("user", text="Question")
    assistant = log.append("assistant", prompt_tokens=450, completion_tokens=50,
                           cached_tokens=225)

    def unexpected_open(*args, **kwargs):
        raise AssertionError("the unchanged file was opened")

    monkeypatch.setattr(log_module, "open", unexpected_open, raising=False)
    assert log.first_record() is header
    assert log.last_record() is assistant
    assert log.records()[0] is header
    assert log.branch()[-1] is assistant
    assert log.settings_now() == {"context_limit": 1000}
    assert log.running_with()["model"] == "test"
    assert log.context_meter(800) == {"tokens": 500, "line": 800, "cached_share": 0.5}
    assert log.unfinished_turn()[0] is user


def test_same_size_edit_with_original_mtime_reloads_the_whole_prefix(tmp_path):
    log = Log(tmp_path / "edited.jsonl")
    log.append("session", settings={})
    log.append("note", text="First")
    log.append("note", text="Last stays the same")
    before = log.records()
    original = log.path.stat()
    data = log.path.read_bytes()
    changed = data.replace(b'"text": "First"', b'"text": "Other"')
    assert len(changed) == len(data) and changed != data
    with open(log.path, "r+b") as stream:
        stream.write(changed)
    os.utime(log.path, ns=(original.st_atime_ns, original.st_mtime_ns))

    updated = log.records()
    assert log.path.stat().st_mtime_ns == original.st_mtime_ns
    assert updated[1].entry.get("text") == "Other"
    assert before[1].entry.get("text") == "First"


def test_folds_follow_rewinds_and_explicit_parent_append_is_incremental(
    tmp_path, monkeypatch,
):
    log = Log(tmp_path / "folds.jsonl")
    log.append("session", model="first", mode="workspace",
               settings={"effort": "low", "context_limit": 1000})
    log.append("user", text="First")
    log.append("assistant", prompt_tokens=300, completion_tokens=100, cached_tokens=150)
    log.append("switch", to={"model": "other"},
               settings={"thinking_effort": "high", "context_limit": 2000})
    log.append("turn_end", outcome="answered")
    assert not log.unfinished_turn()
    assert log.context_meter()["line"] == 2000
    assert log.running_with()["model"] == "other"

    log.append("rewind", text="Rewind", parent=3)
    after_rewind = log.branch()
    assert seqs(after_rewind) == [1, 2, 3, 6]
    assert log.settings_now() == timeline.settings_now(after_rewind)
    assert log.running_with() == timeline.running_with(after_rewind)
    assert log.context_meter(900) == timeline.context_meter(after_rewind, 900)
    assert list(log.unfinished_turn()) == list(timeline.unfinished_turn(after_rewind))

    def unexpected_branch(*args, **kwargs):
        raise AssertionError("an append to the active tail traversed its parents")

    with monkeypatch.context() as patch:
        patch.setattr(timeline, "branch_from", unexpected_branch)
        log.append("note", parent=6, text="An explicit link to the current tail")
        log.append("turn_end", outcome="answered")
        assert seqs(log.branch()) == [1, 2, 3, 6, 7, 8]
        assert not log.unfinished_turn()
    assert seqs(after_rewind) == [1, 2, 3, 6]
    disk = Log(log.path)
    assert disk.branch() == log.branch()
    assert disk.settings_now() == log.settings_now()
    assert disk.context_meter(1100) == log.context_meter(1100)


def test_nested_results_round_trip_and_fork_without_thaw(tmp_path, monkeypatch):
    log = Log(tmp_path / "original.jsonl")
    log.append("session", settings={})
    data = {
        "type": "test/attachment", "origin": None, "links": None,
        "fields": {"text": "Café", "nested": {"array": [1, {"value": None}]}},
        "extra_metadata": {"entries": ["extension", None]},
        "entries": [{"type": "test/part", "fields": None}],
    }
    child = entries.Entry.from_dict(data, root=False)

    def unexpected_thaw(value):
        raise AssertionError("serialization thawed the frozen entry tree")

    monkeypatch.setattr(entries, "thaw", unexpected_thaw)
    record = log.append("tool", call="call", result="Done", entries=(child,))
    assert record is log.records()[-1] is log.branch()[-1]
    assert record.entry.entries[0] is child
    assert record.entry.get("entries") is None
    copied = tmp_path / "copied.jsonl"
    write_copy(copied, log.records())
    assert Log(copied).records() == log.records()
    outer = json.loads(copied.read_bytes().splitlines()[-1])
    assert outer["entry"]["entries"] == [data]


def test_external_appends_keep_all_folds_in_step_with_the_active_branch(tmp_path):
    writer = Log(tmp_path / "shared.jsonl")
    reader = Log(writer.path)
    handoff = entries.make(
        "compaction_handoff", id="cmp-1", origin="system",
        created_at="2026-11-07T21:47:00-05:00",
        fields={"tokens_after": 60},
        entries=(entries.make("text", origin="model",
                              fields={"text": "Kept the first turn"}),),
    )
    steps = [
        ("session", {"settings": {"effort": "low", "context_limit": 1200}}),
        ("user", {"text": "First"}),
        ("assistant", {"prompt_tokens": 400, "completion_tokens": 80}),
        ("switch", {"settings": {"effort": "high", "context_limit": 900}}),
        (handoff, {}),
        ("turn_end", {"outcome": "answered"}),
        ("rewind", {"text": "Restart before compaction", "parent": 3}),
        ("turn_end", {"outcome": "stopped"}),
    ]
    assert not reader.records()
    for kind, fields in steps:
        writer.append(kind, **fields)
        branch = timeline.branch(tuple(reader.records()))
        assert list(reader.branch()) == list(branch)
        assert reader.settings_now() == timeline.settings_now(branch)
        assert reader.running_with() == timeline.running_with(branch)
        assert list(reader.unfinished_turn()) == list(timeline.unfinished_turn(branch))
        for limit in (None, 750, 1500):
            assert reader.context_meter(limit) == timeline.context_meter(branch, limit)
        if kind is handoff:
            assert reader.context_meter()["tokens"] == 60
        if kind == "rewind":
            assert reader.context_meter()["tokens"] == 480


def test_readers_capture_stable_snapshots_while_the_writer_rewinds(tmp_path):
    log = Log(tmp_path / "concurrent.jsonl")
    log.append("session", settings={})
    log.append("user", text="Question")
    initial = log.branch()
    barrier = Barrier(2)

    def read():
        barrier.wait()
        for _ in range(50):
            view = log.branch()
            previous = seqs(view)
            assert previous[:2] == [1, 2]
            assert previous == list(reversed(seqs(reversed(view))))
            assert previous == seqs(view)

    with ThreadPoolExecutor(max_workers=1) as workers:
        future = workers.submit(read)
        barrier.wait()
        for number in range(8):
            log.append("note", text=f"Append {number}")
            log.append("rewind", text="Return to the question", parent=2)
        future.result()
    assert seqs(initial) == [1, 2]
    assert seqs(log.branch()) == [1, 2, 18]


@pytest.mark.parametrize("label", [{}, {"type": "future-session"}])
def test_future_version_is_refused_without_parsing_the_entry_body(
    tmp_path, monkeypatch, label,
):
    log = Log(tmp_path / "future.jsonl")
    future_format = timeline.LOG_FORMAT + 1
    header = {
        "seq": 1, "format": future_format, **label,
        "entry": {"type": "future/session", "id": "future-header", "different_future_envelope": None},
    }
    data = (json.dumps(header) + "\nnot even a JSON record\n").encode()
    log.path.write_bytes(data)

    def unexpected_entry(*args, **kwargs):
        raise AssertionError("future entry schema was parsed")

    monkeypatch.setattr(entries.Entry, "from_dict", unexpected_entry)
    for read in (
        log.first_record, log.last_record, log.records, log.branch,
        log.read_prefix, lambda: log.append("user", text="new"),
        lambda: repair.record_failure(log, "inbox", "error"),
    ):
        with pytest.raises(timeline.NewerLog, match=rf"its format {future_format}"):
            read()
    assert log.path.read_bytes() == data
