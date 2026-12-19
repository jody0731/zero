"""Timeline entry declarations for durable workscheme execution and replay."""

from datetime import datetime
from uuid import uuid4

from core.entries import Entry, EntrySpec

WORKSCHEME_STARTED_TYPE = "workschemes/started"
WORKSCHEME_STEP_STARTED_TYPE = "workschemes/step_started"
WORKSCHEME_STEP_COMPLETED_TYPE = "workschemes/step_completed"
WORKSCHEME_RESTART_TYPE = "workschemes/restarted"
WORKSCHEME_STOPPING_TYPE = "workschemes/stopping"
WORKSCHEME_ENDED_TYPE = "workschemes/ended"

ENTRY_SPECS = (
    EntrySpec(
        WORKSCHEME_STARTED_TYPE,
        frozenset(("durable_boundary", "run_start")),
        public_fields=(
            "name",
            "scope",
            "path",
            "sha256",
            "workspace",
            "args",
            "ceiling",
            "commissioned_by",
            "request_id",
            "owner_key",
            "request_digest",
            "project_id",
        ),
        fields_schema={
            "name": str,
            "scope": str,
            "path": str,
            "sha256": str,
            "workspace": (str, type(None)),
            "request_id": (str, type(None)),
            "owner_key": (str, type(None)),
            "request_digest": (str, type(None)),
            "project_id": (str, type(None)),
        },
        required_fields=("name", "scope", "path", "sha256"),
    ),
    EntrySpec(
        WORKSCHEME_STEP_STARTED_TYPE,
        frozenset(("durable_boundary",)),
        public_fields=("step_key", "kind", "child_session_id", "request_id", "label"),
        fields_schema={
            "step_key": str,
            "kind": str,
            "child_session_id": (str, type(None)),
            "request_id": (str, type(None)),
            "label": (str, type(None)),
        },
        required_fields=("step_key", "kind"),
    ),
    EntrySpec(
        WORKSCHEME_STEP_COMPLETED_TYPE,
        frozenset(("durable_boundary",)),
        public_fields=("step_key", "kind", "result", "error", "child_session_id"),
        fields_schema={
            "step_key": str,
            "kind": str,
            "error": (str, type(None)),
            "updates": dict,
            "child_session_id": (str, type(None)),
        },
        required_fields=("step_key", "kind"),
    ),
    EntrySpec(
        WORKSCHEME_RESTART_TYPE,
        frozenset(("durable_boundary",)),
        public_fields=("generation",),
        fields_schema={"generation": int},
        required_fields=("generation", "args"),
    ),
    EntrySpec(
        WORKSCHEME_STOPPING_TYPE,
        frozenset(("durable_boundary",)),
        public_fields=("reason", "by"),
        fields_schema={
            "reason": str,
            "by": (str, type(None)),
        },
        required_fields=("reason",),
    ),
    EntrySpec(
        WORKSCHEME_ENDED_TYPE,
        frozenset(("durable_boundary", "run_end")),
        public_fields=("outcome", "result", "error", "elapsed_seconds"),
        fields_schema={
            "outcome": str,
            "error": (str, type(None)),
            "elapsed_seconds": (int, float),
        },
        required_fields=("outcome", "elapsed_seconds"),
    ),
)


def _timestamp(recorded_at=None):
    return recorded_at or datetime.now().astimezone().isoformat()


def make_workscheme_started_entry(
    *,
    name,
    scope,
    path,
    sha256,
    workspace=None,
    source=None,
    approval_needed=False,
    args=None,
    ceiling=None,
    commissioned_by=None,
    request_id=None,
    owner_key=None,
    request_digest=None,
    project_id=None,
    recorded_at=None,
):
    """Build a root `workschemes/started` entry recording durable run metadata."""
    return Entry(
        WORKSCHEME_STARTED_TYPE,
        id=uuid4().hex,
        origin="system",
        created_at=_timestamp(recorded_at),
        fields={
            "name": str(name),
            "scope": str(scope),
            "path": str(path),
            "sha256": str(sha256),
            "workspace": workspace,
            "args": dict(args or {}),
            "source": source,
            "approval_needed": approval_needed,
            "ceiling": dict(ceiling) if ceiling is not None else None,
            "commissioned_by": dict(commissioned_by) if commissioned_by is not None else None,
            "request_id": request_id,
            "owner_key": owner_key,
            "request_digest": request_digest,
            "project_id": project_id,
        },
    )


def make_workscheme_step_started_entry(
    *,
    step_key,
    kind,
    child_session_id=None,
    request_id=None,
    meta=None,
    label=None,
    recorded_at=None,
):
    """Build a root `workschemes/step_started` entry before executing or awaiting a step."""
    return Entry(
        WORKSCHEME_STEP_STARTED_TYPE,
        id=uuid4().hex,
        origin="system",
        created_at=_timestamp(recorded_at),
        fields={
            "step_key": str(step_key),
            "kind": str(kind),
            "child_session_id": child_session_id,
            "request_id": request_id,
            "meta": dict(meta) if meta is not None else None,
            "label": label,
        },
    )


def make_workscheme_step_completed_entry(
    *,
    step_key,
    kind,
    result=None,
    error=None,
    updates=None,
    child_session_id=None,
    recorded_at=None,
):
    """Build a root `workschemes/step_completed` entry caching a deterministic step receipt."""
    return Entry(
        WORKSCHEME_STEP_COMPLETED_TYPE,
        id=uuid4().hex,
        origin="system",
        created_at=_timestamp(recorded_at),
        fields={
            "step_key": str(step_key),
            "kind": str(kind),
            "result": result,
            "error": error,
            **({"updates": updates} if updates else {}),
            "child_session_id": child_session_id,
        },
    )


def make_workscheme_stopping_entry(*, reason="stopped", by=None, recorded_at=None):
    """Build a root `workschemes/stopping` entry recording durable stop intent before reaping."""
    return Entry(
        WORKSCHEME_STOPPING_TYPE,
        id=uuid4().hex,
        origin="system",
        created_at=_timestamp(recorded_at),
        fields={
            "reason": str(reason),
            "by": by,
        },
    )


def make_workscheme_ended_entry(
    *,
    outcome,
    result=None,
    error=None,
    elapsed_seconds=0.0,
    recorded_at=None,
):
    """Build a root `workschemes/ended` entry marking terminal run completion."""
    return Entry(
        WORKSCHEME_ENDED_TYPE,
        id=uuid4().hex,
        origin="system",
        created_at=_timestamp(recorded_at),
        fields={
            "outcome": str(outcome),
            "result": result,
            "error": error,
            "elapsed_seconds": round(float(elapsed_seconds), 4),
        },
    )


def restart_entry(generation, args):
    return Entry(
        WORKSCHEME_RESTART_TYPE,
        id=uuid4().hex, origin="system", created_at=_timestamp(),
        fields={"generation": generation, "args": args},
    )
