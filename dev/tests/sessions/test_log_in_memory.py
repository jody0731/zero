"""A session's log kept in memory (design rule 12): a read parses only what
was appended since the last, whoever appended it, and starts over when the
file was replaced or cut."""

import errno
import json
import os
import stat

import pytest

from sessions import log as log_module
from sessions.log import Log


class Counting:
    """json.loads, counted."""

    def __init__(self, monkeypatch):
        self.count = 0
        loads = json.loads

        def counted(text):
            self.count += 1
            return loads(text)

        monkeypatch.setattr(log_module.json, "loads", counted)


def test_a_second_read_parses_only_what_was_appended(tmp_path, monkeypatch):
    path = tmp_path / "s.jsonl"
    writer = Log(path)
    for n in range(200):
        writer.append("note", text=f"n{n}")
    reader = Log(path)
    counting = Counting(monkeypatch)
    assert len(reader.records()) == 200 and counting.count == 200
    assert len(reader.records()) == 200 and counting.count == 200
    # Another writer's append: one record more, one parse more
    writer.append("note", text="late")
    assert reader.records()[-1].entry.get("text") == "late" and counting.count == 201


def test_an_append_reuses_the_same_record_in_its_own_cache(tmp_path, monkeypatch):
    log = Log(tmp_path / "s.jsonl")
    first = log.append("note", text="One")
    previous = log.records()
    counting = Counting(monkeypatch)
    later = log.append("note", text="Two")
    found = log.records()
    assert found[0] is first is previous[0]
    assert found[1] is later
    assert len(previous) == 1 and counting.count == 0


def test_a_failed_boundary_sync_invalidates_offsets_and_resumes_at_the_disk_tail(
    tmp_path, monkeypatch,
):
    log = Log(tmp_path / "s.jsonl")
    log.append("session", system_prompt="Help", settings={})

    def fail(fd):
        raise OSError("sync failed")

    with monkeypatch.context() as failure:
        failure.setattr(log_module.os, "fsync", fail)
        with pytest.raises(OSError, match="sync failed"):
            log.append("user", text="Already in the file")
    assert log.kept is None and log.last_seq is None
    assert log.append("user", text="Next").seq == 3
    assert [row.seq for row in Log(log.path).records()] == [1, 2, 3]
    assert log.records()[1].entry.get("text") == "Already in the file"


@pytest.mark.parametrize("support", ["available", "unsupported", "absent"])
def test_writeback_covers_the_new_bytes_before_each_required_sync(
    tmp_path, monkeypatch, support,
):
    events = []
    path = tmp_path / "s.jsonl"

    def writeback(fd, offset, length, flags):
        assert os.fstat(fd).st_size == offset + length
        events.append(("range", offset, length, flags))
        if support == "unsupported":
            raise OSError(errno.ENOSYS, "writeback hint is unavailable")

    def sync(fd):
        kind = "directory" if stat.S_ISDIR(os.fstat(fd).st_mode) else "file"
        events.append(("sync", kind))

    monkeypatch.setattr(log_module.files, "_sync_file_range",
                        None if support == "absent" else writeback)
    monkeypatch.setattr(log_module.os, "fsync", sync)
    log = Log(path, on_append=lambda row: events.append(("publish", row.seq)))
    log.append("session", system_prompt="Help", settings={})
    log.append("note", text="A café note")
    log.append("user", text="Continue")
    header, note, user = path.read_bytes().splitlines(keepends=True)
    expected = [
        ("range", 0, len(header), 2), ("sync", "file"), ("sync", "directory"),
        ("publish", 1), ("range", len(header), len(note), 2), ("publish", 2),
        ("range", len(header) + len(note), len(user), 2), ("sync", "file"),
        ("publish", 3),
    ]
    if support == "absent":
        expected = [item for item in expected if item[0] != "range"]
    assert events == expected


def test_a_real_writeback_error_invalidates_the_log_cache(tmp_path, monkeypatch):
    log = Log(tmp_path / "s.jsonl")
    log.append("session", system_prompt="Help", settings={})

    def fail(*args):
        raise OSError(errno.EIO, "writeback failed")

    monkeypatch.setattr(log_module.files, "_sync_file_range", fail)
    with pytest.raises(OSError, match="writeback failed") as failure:
        log.append("user", text="Continue")
    assert failure.value.errno == errno.EIO
    assert log.last_seq is None and log.kept is None


def test_a_half_line_waits_until_it_is_whole(tmp_path):
    path = tmp_path / "s.jsonl"
    Log(path).append("note", text="one")
    reader = Log(path)
    assert len(reader.records()) == 1
    source = Log(tmp_path / "source.jsonl")
    source.append("note", text="one")
    source.append("note", text="two")
    line = source.path.read_bytes().splitlines(keepends=True)[1]
    with path.open("ab") as stream:
        stream.write(line[:-1])
    assert len(reader.records()) == 1
    with path.open("ab") as stream:
        stream.write(line[-1:])
    assert [r.seq for r in reader.records()] == [1, 2]


def test_a_replaced_or_cut_log_is_read_again_whole(tmp_path):
    path = tmp_path / "s.jsonl"
    log = Log(path)
    log.append("note", text="one")
    log.append("note", text="two")
    assert len(log.records()) == 2
    # Replaced, as an upgrade writes it: a new file at the same path
    fresh = tmp_path / "fresh.jsonl"
    Log(fresh).append("note", text="new")
    os.replace(fresh, path)
    assert [r.entry.get("text") for r in log.records()] == ["new"]
    path.unlink()
    assert not log.records()


def test_a_broken_line_is_an_error_every_time(tmp_path):
    path = tmp_path / "s.jsonl"
    Log(path).append("note", text="one")
    with open(path, "a") as f:
        f.write("not json\n")
    log = Log(path)
    for _ in range(2):
        with pytest.raises(ValueError, match=":2"):
            log.records()
