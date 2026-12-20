"""Timeline entry declaration for explicit session project assignment."""

from datetime import datetime
from uuid import uuid4

from core.entries import Entry, EntrySpec

SESSION_PROJECT_SET_TYPE = "projects/session_set"
SESSION_POSITION_TYPE = "projects/session_position"

ENTRY_SPECS = (
    EntrySpec(
        SESSION_POSITION_TYPE,
        frozenset(("durable_boundary", "starts_log")),
        required_fields=("pinned", "sort_order"),
        public_fields=("pinned", "sort_order"),
        fields_schema={"pinned": bool, "sort_order": (str, type(None))},
    ),
    EntrySpec(
        SESSION_PROJECT_SET_TYPE,
        frozenset(("durable_boundary",)),
        public_fields=("project_id",),
        fields_schema={"project_id": (str, type(None))},
    ),
)


def make_session_project_set_entry(project_id, *, recorded_at=None):
    return _change(SESSION_PROJECT_SET_TYPE, recorded_at, project_id=project_id)


def make_position_entry(pinned, sort_order):
    return _change(SESSION_POSITION_TYPE, None, pinned=pinned, sort_order=sort_order)


def _change(kind, recorded_at, **fields):
    stamp = recorded_at or datetime.now().astimezone().isoformat(timespec="seconds")
    return Entry(
        kind,
        id=uuid4().hex,
        origin="system",
        created_at=stamp,
        fields=fields,
    )
