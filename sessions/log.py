"""An append-only session log and fixed snapshots of its current branch."""

import json
import os
import secrets
import tempfile
from collections.abc import Sequence
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from datetime import datetime
from hashlib import blake2b
from pathlib import Path
from threading import RLock

from operating_system import files
from core import attribution, timeline
from core.entries import Entry, has
from core.timeline import LogRecord
from sessions.entries import build_record, encode_record

# How much of a log's end is read at a time to find its last record
TAIL_BYTES = 64 * 1024


@dataclass(frozen=True, slots=True, eq=False)
class RecordSlice(Sequence[LogRecord]):
    """A fixed range in a list whose existing elements never change."""

    _source: list[LogRecord] = field(repr=False)
    _indices: range = field(repr=False)

    def __len__(self):
        return len(self._indices)

    def __getitem__(self, index):
        selected = self._indices[index]
        if isinstance(index, slice):
            return RecordSlice(self._source, selected)
        return self._source[selected]

    def __iter__(self):
        return (self._source[index] for index in self._indices)

    def __reversed__(self):
        return (self._source[index] for index in reversed(self._indices))

    def __eq__(self, other):
        if type(other) is not type(self):
            return False
        if self._source is other._source and self._indices == other._indices:
            return True
        return len(self) == len(other) and all(a == b for a, b in zip(self, other))

    __hash__ = None


EMPTY_RECORDS = RecordSlice([], range(0))


@dataclass(slots=True)
class _BranchState:
    settings: dict = field(default_factory=dict)
    running: dict | None = None
    meter: dict | None = None
    window_set: bool = False
    turn_start: int | None = None

    def take(self, record, index):
        entry = record.entry
        header = has(entry, "header")
        switch = timeline.is_switch(record)
        if (index == 0 and header) or switch:
            self.settings = timeline.recorded_settings(record)
            changes = timeline.recorded_settings(record, "to")
        if index == 0 and header:
            self.running = timeline.starting_settings(record)
        if switch and self.running is not None:
            for name in timeline.SWITCHABLE:
                if name in self.settings and name not in timeline.CORE_SWITCHABLE:
                    self.running[name] = self.settings[name]
            self.running.update(changes)
        self.meter = timeline.metered(self.meter, record)
        self.window_set |= header or switch
        self.turn_start = timeline.open_turn_start(self.turn_start, index, record)

    def running_with(self):
        return {} if self.running is None else dict(self.running)

    def context_meter(self, compact_at):
        if not self.meter or not self.meter["tokens"]:
            return None
        meter = self.meter.copy()
        if self.window_set:
            meter["line"] = timeline.compact_line(meter["line"], compact_at)
        return meter


@dataclass(slots=True)
class _Cache:
    stamp: tuple | None = None
    bytes_read: int = 0
    lines_read: int = 0
    prefix_hasher: blake2b = field(default_factory=blake2b)
    records: list[LogRecord] = field(default_factory=list)
    by_seq: dict[int, LogRecord] = field(default_factory=dict)
    copied_through: int = 0
    terminal_ids: set[str] = field(default_factory=set)
    branch: list[LogRecord] = field(init=False)
    branch_state: _BranchState = field(default_factory=_BranchState)
    has_parent: bool = False
    has_sequence_gap: bool = False
    damaged: bool = False
    repairs: tuple[LogRecord, ...] = ()

    def __post_init__(self):
        self.branch = self.records

    def append(self, record):
        previous = self.records[-1] if self.records else None
        if previous is None:
            self.copied_through = attribution.copied_through(record)
        terminal_id = timeline.check_terminal_id(
            record, self.terminal_ids, after_seq=self.copied_through,
        )
        if terminal_id is not None:
            self.terminal_ids.add(terminal_id)
        follows_previous = (
            previous is None or timeline.parent_of(record) == previous.seq
        )
        starts_branch_graph = record.parent is not None and not self.has_parent
        self.has_parent |= record.parent is not None
        rebuild = self.has_parent and (
            not follows_previous or (starts_branch_graph and self.has_sequence_gap)
        )
        self.has_sequence_gap |= previous is not None and record.seq != previous.seq + 1
        self.records.append(record)
        self.by_seq[record.seq] = record
        if rebuild:
            # Existing slices still own the former branch's list.
            self.branch = timeline.branch_from(record, self.by_seq)
            self.branch_state = _BranchState()
            for index, row in enumerate(self.branch):
                self.branch_state.take(row, index)
        else:
            if self.branch is not self.records:
                self.branch.append(record)
            self.branch_state.take(record, len(self.branch) - 1)


def _stamp(stat):
    return (stat.st_dev, stat.st_ino), stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def read_last_line(stream):
    """Return the last nonblank whole line by reading backwards from the file's end."""
    end = stream.seek(0, os.SEEK_END)
    at = end
    while at > 0:
        at = max(0, at - TAIL_BYTES)
        stream.seek(at)
        tail = stream.read(end - at)
        pos = tail.rfind(b"\n")
        while pos >= 0:
            start = tail.rfind(b"\n", 0, pos)
            if start < 0 and at > 0:
                break
            candidate = tail[start + 1:pos + 1]
            if candidate.strip():
                return candidate
            pos = start
        if at == 0:
            break
        end = at + (pos + 1 if pos >= 0 else 0)
    return b""


class Log:
    def __init__(self, path, lock=None, on_append=None):
        self.path = Path(path)
        self.lock = lock
        self.on_append = on_append
        self.last_seq = None
        self.kept = None
        self.needs_directory_sync = False
        self._cache_lock = RLock()
        self._append_lock = RLock()
        self._publish_lock = RLock()

    def file_stamp(self):
        """The stamp of the file currently at this path, if it exists."""
        try:
            return _stamp(self.path.stat())
        except FileNotFoundError:
            return None

    @property
    def checked_stamp(self):
        """The cached stamp of a complete log with checked terminal IDs."""
        with self._cache_lock:
            kept = self.kept
            if (kept is not None and kept.records and not kept.damaged
                    and kept.bytes_read == kept.stamp[1]):
                return kept.stamp
        return None

    def _refresh(self):
        stamp = self.file_stamp()
        if stamp is None:
            self.invalidate()
            return None
        kept = self.kept
        if kept is not None and kept.stamp == stamp:
            return kept
        try:
            with open(self.path, "rb") as stream:
                # The path could have changed between stat and open.
                stamp = _stamp(files.fstat(stream.fileno()))
                if kept is not None and kept.stamp == stamp:
                    return kept
                if kept is None or kept.damaged or (
                    kept.stamp[0] != stamp[0] or not 0 < kept.bytes_read < stamp[1]
                ):
                    kept = _Cache()
                elif blake2b(stream.read(kept.bytes_read)).digest() != kept.prefix_hasher.digest():
                    kept = _Cache()
                    stream.seek(0)
                data = stream.read(stamp[1] - kept.bytes_read)
        except FileNotFoundError:
            self.invalidate()
            return None
        whole = data[:data.rfind(b"\n") + 1]
        added = []
        previous = kept.records[-1] if kept.records else None
        for number, line in enumerate(whole.split(b"\n")[:-1], kept.lines_read + 1):
            if line.strip():
                try:
                    previous = timeline.read_line(line, previous)
                    added.append(previous)
                except (timeline.OldLog, timeline.NewerLog):
                    self.invalidate()
                    raise
                except (ValueError, TypeError, KeyError, RecursionError) as error:
                    self.invalidate()
                    return self._recover_cache(number, error)
        try:
            for record in added:
                kept.append(record)
        except Exception:
            self.invalidate()
            raise
        if whole:
            kept.bytes_read += len(whole)
            kept.lines_read += whole.count(b"\n")
            kept.prefix_hasher.update(whole)
        kept.stamp = stamp
        self.kept = kept
        return kept

    def _recover_cache(self, number, error):
        with self.path.open("rb") as stream:
            stamp = _stamp(files.fstat(stream.fileno()))
            data = stream.read(stamp[1])
        prefix = timeline.read_prefix(data, self.path.stem)
        damaged = prefix.invalid_offset is not None and not prefix.is_torn_tail
        end = len(data) if prefix.invalid_offset is None else prefix.invalid_offset
        kept = _Cache(stamp=stamp, damaged=damaged, bytes_read=end, repairs=prefix.repairs)
        kept.lines_read = data.count(b"\n", 0, end)
        kept.prefix_hasher.update(memoryview(data)[:end])
        for record in prefix.records:
            kept.append(record)
        if damaged and prefix.terminal is None:
            raise DamagedLog(f"broken record at {self.path}:{number}") from error
        self.kept = kept
        return kept

    def read_prefix(self):
        try:
            data = self.path.read_bytes()
        except FileNotFoundError:
            data = b""
        prefix = timeline.read_prefix(data, self.path.stem)
        header = prefix.records[0] if prefix.records else None
        timeline.check_terminal_ids(prefix.records, after_seq=attribution.copied_through(header))
        return prefix

    def repair_receipts(self):
        """Terminal decisions that close verified damage spans."""
        with self._cache_lock:
            kept = self._refresh()
            return (() if kept is None else tuple(
                record for record in kept.repairs if has(record.entry, "turn_end")
            ))

    def has_torn_tail(self):
        """Check for a partial final line and raise on a complete damaged record."""
        with self._cache_lock:
            kept = self._refresh()
            if kept is None:
                return False
            if kept.damaged:
                raise DamagedLog(f"damaged log at {self.path}")
            return kept.bytes_read < kept.stamp[1]

    def records(self):
        """A snapshot of all whole records, including branches left behind."""
        with self._cache_lock:
            kept = self._refresh()
            return (RecordSlice(kept.records, range(len(kept.records)))
                    if kept is not None else EMPTY_RECORDS)

    def branch(self):
        """A snapshot of the present branch in conversation order."""
        with self._cache_lock:
            kept = self._refresh()
            return (RecordSlice(kept.branch, range(len(kept.branch)))
                    if kept is not None else EMPTY_RECORDS)

    def settings_now(self):
        """The active settings after the branch's last switch."""
        with self._cache_lock:
            kept = self._refresh()
            return kept.branch_state.settings.copy() if kept is not None else {}

    def running_with(self):
        """The active switchable settings."""
        with self._cache_lock:
            kept = self._refresh()
            return kept.branch_state.running_with() if kept is not None else {}

    def context_meter(self, compact_at=None):
        """The active branch's token usage, context line and prompt cache share."""
        with self._cache_lock:
            kept = self._refresh()
            if kept is not None:
                return kept.branch_state.context_meter(compact_at)
        return None

    def unfinished_turn(self):
        """A snapshot of just the current open turn."""
        with self._cache_lock:
            kept = self._refresh()
            if kept is None or kept.branch_state.turn_start is None:
                return EMPTY_RECORDS
            return RecordSlice(
                kept.branch, range(kept.branch_state.turn_start, len(kept.branch)),
            )

    def kept_unfinished_turn(self):
        """Return the current open turn from the in-memory cache without statting disk."""
        with self._cache_lock:
            kept = self.kept
            if kept is None:
                return self.unfinished_turn()
            if kept.branch_state.turn_start is None:
                return EMPTY_RECORDS
            return RecordSlice(
                kept.branch, range(kept.branch_state.turn_start, len(kept.branch)),
            )

    def _kept_if_current(self):
        kept = self.kept
        if kept is None:
            return None
        stamp = self.file_stamp()
        if stamp is None:
            self.invalidate()
        return kept if kept.stamp == stamp else None

    def first_record(self):
        """Read the first record without loading the rest of the log."""
        with self._cache_lock:
            if (kept := self._kept_if_current()) is not None:
                return kept.records[0] if kept.records else None
            try:
                with open(self.path, "rb") as stream:
                    line = stream.readline()
                    while line and line.endswith(b"\n") and not line.strip():
                        line = stream.readline()
            except FileNotFoundError:
                return None
            if line.endswith(b"\n"):
                try:
                    return timeline.read_line(line, None)
                except (timeline.OldLog, timeline.NewerLog):
                    raise
                except (ValueError, TypeError, KeyError, RecursionError):
                    prefix = self.read_prefix()
                    if not prefix.records:
                        raise
                    return prefix.records[0]
        return None

    def last_record(self):
        """Read the last whole record without loading the branch."""
        with self._cache_lock:
            if (kept := self._kept_if_current()) is not None:
                return kept.records[-1] if kept.records else None
            try:
                stream = open(self.path, "rb")
            except FileNotFoundError:
                return None
            with stream:
                header = stream.readline()
                while header and header.endswith(b"\n") and not header.strip():
                    header = stream.readline()
                if not header.endswith(b"\n"):
                    return None
                try:
                    opening = timeline.read_line(header, None)
                except (timeline.OldLog, timeline.NewerLog):
                    raise
                except (ValueError, TypeError, KeyError, RecursionError):
                    records = self.records()
                    return records[-1] if records else None
                line = read_last_line(stream)
                if not line:
                    return None
                if line == header:
                    return opening
                try:
                    raw = json.loads(line.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    raise ValueError(f"broken last record at {self.path}") from None
                return timeline.read_record(raw, first=False)

    def _append_locked(self, kind, fields, *, expected_seq=None, before_append=None, notify=True):
        """Serialize optional seq check, pre-append hook, and append under log locks."""
        self.check_lock()
        publish = self._publish_lock if notify else nullcontext()
        with publish:
            with self._append_lock, self._cache_lock:
                try:
                    kept = self._repair()
                    previous = kept.records[-1] if kept is not None and kept.records else None
                    last = previous.seq if previous else 0
                    if expected_seq is not None and last != expected_seq:
                        return False, last
                    entry_fields = dict(fields)
                    recorded_at = entry_fields.pop("time", None)
                    previous_at = previous.time if previous is not None else None
                    if isinstance(kind, Entry):
                        kind = dated_for_append(kind, previous_at, recorded_at)
                    else:
                        entry_fields.pop("seq", None)
                        if (recorded_at is None and previous_at is not None
                                and datetime.fromisoformat(previous_at).utcoffset() is None):
                            recorded_at = datetime.now().isoformat(timespec="seconds")
                    record = build_record(
                        last + 1, kind, entry_fields.pop("parent", None),
                        fields=entry_fields, recorded_at=recorded_at, session=self.path.stem,
                    )
                    timeline.validate_transition(previous, timeline.validate_record(record))
                    if before_append is not None:
                        before_append()
                    self._append_line(
                        record,
                        kept,
                        durable=has(record.entry, "durable_boundary"),
                    )
                except OSError:
                    # The write may have left a whole line or a partial line.
                    self.invalidate()
                    raise
            if notify and self.on_append is not None:
                self.on_append(record)
            return True, record

    def append(self, kind, /, *, notify=True, **fields):
        """Append a declared entry or build one from its fields."""
        _, record = self._append_locked(kind, fields, notify=notify)
        return record

    def append_if_seq(self, kind, /, *, expected_seq, before_append=None, notify=True, **fields):
        """Conditionally append `kind` only when the current tail seq equals `expected_seq`."""
        return self._append_locked(
            kind,
            fields,
            expected_seq=expected_seq,
            before_append=before_append,
            notify=notify,
        )

    def _append_line(self, record, kept, *, durable):
        if kept is not None:
            timeline.check_terminal_id(record, kept.terminal_ids, after_seq=kept.copied_through)
        data = encode_record(record)
        if kept is None:
            self.needs_directory_sync = True
        start, before, stamp = self._append_bytes(data, durable=durable)
        if kept is None and not start:
            kept = _Cache(stamp=before)
        if (kept is not None and kept.stamp == before
                and kept.bytes_read == start and stamp[1] == start + len(data)):
            try:
                kept.append(record)
            except Exception:
                self.invalidate()
                raise
            kept.stamp = stamp
            kept.bytes_read += len(data)
            kept.lines_read += 1
            kept.prefix_hasher.update(data)
            self.kept = kept
        else:
            self.kept = None
        self.last_seq = record.seq

    def _append_bytes(self, data, *, durable):
        with open(self.path, "ab") as stream:
            start = stream.tell()
            fd = stream.fileno()
            before = _stamp(files.fstat(fd))
            stream.write(data)
            stream.flush()
            stamp = _stamp(files.fstat(fd))
            files.start_writeback(fd, start, len(data))
            if self.needs_directory_sync or not start or durable:
                files.sync(fd)
        if self.needs_directory_sync or not start:
            sync_folder(self.path.parent)
            self.needs_directory_sync = False
        return start, before, stamp

    def append_repair(self, data):
        """Append a repair behind existing damage, preserving the original bytes."""
        self.check_lock()
        with self._append_lock, self._cache_lock:
            try:
                self._append_bytes(data, durable=True)
            finally:
                self.invalidate()

    def sync(self):
        """Make an already written receipt durable before applying it."""
        self.check_lock()
        with self.path.open("r+b") as stream:
            files.sync(stream.fileno())

    def check_lock(self):
        if self.lock is not None and not self.lock.held:
            raise RuntimeError("the session lock must be held before writing its log")

    def invalidate(self):
        with self._cache_lock:
            self.kept = None
            self.last_seq = None

    def _repair(self):
        """Drop a torn final line before appending."""
        kept = self._refresh()
        if kept is not None and kept.damaged:
            raise DamagedLog(f"damaged log at {self.path}")
        if kept is not None and kept.bytes_read < kept.stamp[1]:
            with open(self.path, "r+b") as stream:
                stream.truncate(kept.bytes_read)
                stream.flush()
                files.sync(stream.fileno())
            self.invalidate()
            return self._refresh()
        return kept


class DamagedLog(ValueError):
    """A session log whose bytes cannot all be replayed."""


def dated_for_append(entry, previous_at, recorded_at):
    """Date a live root entry, retaining an explicit recovery cutoff."""
    if recorded_at is None:
        if entry.created_at is None:
            recorded_at = timeline.clock_for(datetime.now(), previous_at).isoformat(timespec="seconds")
        elif previous_at is not None:
            original = datetime.fromisoformat(entry.created_at)
            fitted = timeline.clock_for(original, previous_at)
            if fitted.utcoffset() != original.utcoffset():
                recorded_at = fitted.isoformat()
    return replace(entry, created_at=recorded_at) if recorded_at is not None else entry


def write_copy(path, records):
    """Exclusively create a synced copy of the selected records, with seqs kept."""
    _write_log(Path(path), map(encode_record, records))


def _write_log(path, chunks):
    """Publish a whole log after syncing its staged bytes."""
    stream = tempfile.NamedTemporaryFile(prefix=f".{path.name}.copy-", dir=path.parent,
                                         delete=False)
    draft = Path(stream.name)
    try:
        with stream:
            for chunk in chunks:
                stream.write(chunk)
            stream.flush()
            files.sync(stream.fileno())
        files.link(draft, path)
    finally:
        draft.unlink(missing_ok=True)
    sync_folder(path.parent)


def sync_folder(path):
    folder = files.open(path, os.O_RDONLY | files.O_DIRECTORY)
    try:
        files.sync(folder)
    finally:
        files.close(folder)


class _FreshLog(Log):
    """Claim a new file exclusively when its first turn starts."""

    def __init__(self, path, model):
        super().__init__(path)
        self.model = model
        self.claimed = False

    def _refresh(self):
        return super()._refresh() if self.claimed else None

    def first_record(self):
        with self._cache_lock:
            return super().first_record() if self.claimed else None

    def last_record(self):
        with self._cache_lock:
            return super().last_record() if self.claimed else None

    def append(self, kind, /, **fields):
        with self._cache_lock:
            while not self.claimed:
                try:
                    with open(self.path, "x", encoding="utf-8"):
                        pass
                    self.claimed = True
                    self.needs_directory_sync = True
                except FileExistsError:
                    self.path = _log_path(self.path.parent, self.model)
        return super().append(kind, **fields)


def _log_path(folder, model):
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    safe = model.replace(":", "_").replace("/", "_")
    return Path(folder) / f"{stamp}-{safe}-{secrets.token_hex(2)}.jsonl"


def fresh_log(folder, model):
    """Pick a name; exclusive creation claims it when the first turn starts."""
    return _FreshLog(_log_path(folder, model), model)
