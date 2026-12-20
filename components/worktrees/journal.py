"""Durable atomic intent journal for managed Git worktree creation and cleanup."""

import json
import time
from pathlib import Path

import paths

JOURNAL_FORMAT = 1


def _read_unlocked(journal_path):
    path = Path(journal_path)
    if not path.exists():
        return {"file_format": JOURNAL_FORMAT, "entries": {}}
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        return {"file_format": JOURNAL_FORMAT, "entries": {}}
    entries = raw.get("entries")
    if not isinstance(entries, dict):
        entries = {}
    return {"file_format": JOURNAL_FORMAT, "entries": dict(entries)}


def _write_unlocked(journal_path, data):
    payload = json.dumps(
        {"file_format": JOURNAL_FORMAT, "entries": data["entries"]},
        indent=2,
        sort_keys=True,
        ensure_ascii=False,
    ) + "\n"
    paths.write_whole(journal_path, payload, mode=0o600)


def read_entries(journal_path):
    """Return a copy of all journal entries keyed by operation id."""
    path = Path(journal_path)
    if not path.exists():
        return {}
    with paths.changing(path):
        return dict(_read_unlocked(path)["entries"])


def upsert_entry(journal_path, op_id, entry):
    """Atomically insert or update journal entry `op_id`."""
    path = Path(journal_path)
    with paths.changing(path):
        data = _read_unlocked(path)
        updated = {**entry, "updated_at": time.time()}
        data["entries"][op_id] = updated
        _write_unlocked(path, data)
        return updated


def delete_entry(journal_path, op_id):
    """Atomically remove journal entry `op_id` if present."""
    path = Path(journal_path)
    if not path.exists():
        return
    with paths.changing(path):
        data = _read_unlocked(path)
        if op_id in data["entries"]:
            del data["entries"][op_id]
            _write_unlocked(path, data)


def find_by_session(journal_path, sid):
    """Return `(op_id, entry)` matching `sid`, or `(None, None)`."""
    for op_id, entry in read_entries(journal_path).items():
        if isinstance(entry, dict) and entry.get("session") == sid and not entry.get("additional_for"):
            return op_id, entry
    return None, None


def find_by_request(journal_path, request_owner, request_id):
    """Return `(op_id, entry)` matching `(request_owner, request_id)`."""
    if not request_id:
        return None, None
    for op_id, entry in read_entries(journal_path).items():
        if (
            isinstance(entry, dict)
            and entry.get("request_owner") == request_owner
            and entry.get("request_id") == request_id
        ):
            return op_id, entry
    return None, None
