"""Timeline entries for workspace writes and managed worktree cleanup."""

from datetime import datetime
from uuid import uuid4

from core.entries import Entry, EntrySpec

WORKTREE_CREATED_TYPE = "worktrees/created"
WORKTREE_CLEANED_TYPE = "worktrees/cleaned"
FILE_REVISION_TYPE = "worktrees/file_revision"

ENTRY_SPECS = (
    EntrySpec(
        WORKTREE_CREATED_TYPE,
        frozenset(("durable_boundary",)),
        public_fields=("path", "branch", "base_sha"),
        required_fields=("path", "branch", "base_sha", "managed"),
    ),
    EntrySpec(
        FILE_REVISION_TYPE,
        public_fields=("path", "revision"),
        fields_schema={"path": str, "revision": str},
        required_fields=("path", "revision"),
    ),
    EntrySpec(
        WORKTREE_CLEANED_TYPE,
        frozenset(("durable_boundary",)),
        public_fields=("path", "branch", "branch_kept", "commits_ahead", "cleaned_at"),
        fields_schema={
            "path": str,
            "branch": (str, type(None)),
            "branch_kept": bool,
            "commits_ahead": int,
            "cleaned_at": (int, float),
        },
    ),
)


def make_worktree_created_entry(meta):
    return Entry(
        WORKTREE_CREATED_TYPE, id=uuid4().hex, origin="system",
        created_at=datetime.now().astimezone().isoformat(timespec="seconds"),
        fields={"managed": meta.to_dict(), "path": meta.path, "branch": meta.branch,
                "base_sha": meta.base_sha},
    )


def make_worktree_cleaned_entry(
    path,
    branch,
    *,
    branch_kept,
    commits_ahead,
    cleaned_at,
    recorded_at=None,
):
    """Build a root `worktrees/cleaned` entry recording durable worktree removal."""
    stamp = recorded_at or datetime.now().astimezone().isoformat(timespec="seconds")
    return Entry(
        WORKTREE_CLEANED_TYPE,
        id=uuid4().hex,
        origin="system",
        created_at=stamp,
        fields={
            "path": str(path),
            "branch": branch,
            "branch_kept": bool(branch_kept),
            "commits_ahead": int(commits_ahead),
            "cleaned_at": float(cleaned_at),
        },
    )
