"""Server service for managed linked Git worktrees, `git_state`, and cleanup."""

from contextlib import ExitStack, contextmanager
import hashlib
import json
import math
import os
from pathlib import Path
import secrets
import sqlite3
import sys
import threading
import time
from collections.abc import Mapping

from core import attribution, entries, timeline
from components.worktrees import journal
from components.worktrees.checkout import Checkout
from components.worktrees.diff import Changes, Comparison
from components.worktrees.entries import (
    WORKTREE_CLEANED_TYPE, WORKTREE_CREATED_TYPE,
    make_worktree_created_entry,
    make_worktree_cleaned_entry,
)
from components.worktrees.git_state import (
    TURN_END_GIT_TIMEOUT_SECONDS,
    GitStateError,
    collect_git_state,
    has_git_ancestor,
    head_sha,
)
from components.worktrees.worktree import (
    ManagedWorktree,
    WorktreeError,
    _verified_admin_entries_for,
    artifacts_absent,
    branch_exists,
    check_cleanup_preconditions,
    cleanup_worktree,
    create_worktree,
    rollback_single_worktree,
    rollback_worktree,
)
from server.runtime import Busy, DamagedLog
from server.services import PreparedWorkspace, Refused, Service

SCHEMA = """
CREATE TABLE IF NOT EXISTS session_worktrees (
    session TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    path TEXT PRIMARY KEY NOT NULL,
    additional INTEGER NOT NULL DEFAULT 0,
    admin_dir TEXT NOT NULL,
    repo_root TEXT NOT NULL,
    common_dir TEXT NOT NULL,
    branch TEXT NOT NULL,
    base_sha TEXT NOT NULL,
    created_branch INTEGER NOT NULL DEFAULT 1,
    path_dev INTEGER NOT NULL,
    path_ino INTEGER NOT NULL,
    admin_dev INTEGER NOT NULL,
    admin_ino INTEGER NOT NULL,
    common_dev INTEGER NOT NULL,
    common_ino INTEGER NOT NULL,
    cleaned_at REAL,
    branch_kept INTEGER,
    commits_ahead INTEGER
);
CREATE INDEX IF NOT EXISTS worktrees_by_session ON session_worktrees(session, additional);
"""


def _worktree_summary(row):
    if row is None:
        return None
    return {
        "path": row["path"],
        "branch": row["branch"],
        "base_sha": row["base_sha"],
        "repo_root": row["repo_root"],
        "cleaned": row["cleaned_at"] is not None,
        "cleaned_at": row["cleaned_at"],
        "branch_kept": (
            None if row["branch_kept"] is None else bool(row["branch_kept"])
        ),
        "commits_ahead": row["commits_ahead"],
    }


def _row_to_managed(row):
    return ManagedWorktree(
        path=row["path"],
        admin_dir=row["admin_dir"],
        repo_root=row["repo_root"],
        common_dir=row["common_dir"],
        branch=row["branch"],
        base_sha=row["base_sha"],
        created_branch=bool(row["created_branch"]),
        path_identity=(int(row["path_dev"]), int(row["path_ino"])),
        admin_identity=(int(row["admin_dev"]), int(row["admin_ino"])),
        common_identity=(int(row["common_dev"]), int(row["common_ino"])),
    )


def _identity_values(identity):
    # Windows volume IDs can be unsigned 64-bit and file IDs up to 128-bit.
    # Bind wide values as decimal bytes. SQLite's INTEGER affinity would
    # round decimal text to REAL, while int() reads the bytes exactly.
    for value in identity:
        yield value if -(1 << 63) <= value < 1 << 63 else str(value).encode("ascii")


def _insert_worktree_row(db, sid, meta, *, additional=False, cleaned_at=None,
                         branch_kept=None, commits_ahead=None):
    owner = db.execute("SELECT session FROM session_worktrees WHERE path=?", (meta.path,)).fetchone()
    if owner and owner[0] != sid:
        raise WorktreeError("This worktree already has a different owner.")
    db.execute(
        "INSERT OR REPLACE INTO session_worktrees "
        "(session, path, admin_dir, repo_root, common_dir, branch, base_sha, "
        "created_branch, path_dev, path_ino, admin_dev, admin_ino, common_dev, common_ino, "
        "cleaned_at, branch_kept, commits_ahead, additional) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            sid,
            meta.path,
            meta.admin_dir,
            meta.repo_root,
            meta.common_dir,
            meta.branch,
            meta.base_sha,
            int(meta.created_branch),
            *_identity_values(meta.path_identity),
            *_identity_values(meta.admin_identity),
            *_identity_values(meta.common_identity),
            cleaned_at,
            None if branch_kept is None else int(bool(branch_kept)),
            None if commits_ahead is None else int(commits_ahead),
            int(additional),
        ),
    )


def _parse_pins(raw):
    if isinstance(raw, Mapping):
        return dict(raw)
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except ValueError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _canonical_path(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        return Path(os.path.realpath(value))
    except OSError:
        return Path(os.path.normpath(value))


def _serialize_session_row(row):
    if not isinstance(row, Mapping):
        return None
    allowed = (
        "title", "source", "model", "mode", "network", "workspace",
        "started_by", "confinement", "commissioned_by", "pins", "switch",
    )
    snapshot = {}
    for key in allowed:
        if key in row and row[key] is not None:
            snapshot[key] = row[key]
    return snapshot


def _request_digest(workspace, request_fields):
    """Canonical SHA-256 digest of a worktree-creating request for replay validation."""
    keys = (
        "worktree",
        "title",
        "model",
        "mode",
        "network",
        "source",
        "text",
        "thinking_effort",
        "initial_pins",
        "initial_switches",
        "project_id",
        "confinement",
        "unattended",
        "fork_session_id",
        "fork_seq",
    )
    material = {
        "workspace": str(workspace),
        **{key: request_fields.get(key) for key in keys if key in request_fields},
    }
    encoded = json.dumps(material, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class WorktreesService(Service):
    name = "worktrees"
    schema = SCHEMA
    tables = ("session_worktrees",)
    deferred_claim_messages = ("session/cleanup_worktree",)
    principal_messages = (
        "workspace/checkout", "workspace/tree", "workspace/read", "workspace/save",
        "workspace/diff", "workspace/stage",
    )

    def __init__(self):
        self._pending_delete = {}
        self._starts = {}
        self._pending_lock = threading.Lock()
        # Strict LEAF lock guarding `_cleaning_paths`, `_retired_paths`, and `_cleaned_paths`;
        # never acquires state.lock, Writer, membership_guard, or performs I/O while held.
        self._reservation_lock = threading.Lock()
        self._cleaning_paths = set()
        self._retired_paths = set()
        self._cleaned_paths = set()
        self._deleting_sids = {}
        self._cleaning_sids = set()
        self._checkout_leases = {}
        self._committed_owners = {}

    def attach(self, runtime):
        super().attach(runtime)
        # A copied fork log can contain the original owner's header. During
        # adoption the commit journal settles ownership before SQLite exists.
        self._committed_owners = {
            item["meta"]["path"]: item["session"]
            for item in journal.read_entries(self._journal_path()).values()
            if isinstance(item, dict) and item.get("session")
            and isinstance(item.get("meta"), dict) and item["meta"].get("path")
        }

    def messages(self):
        return {
            "session/cleanup_worktree": self.cleanup_worktree_message,
            **{name: self.workspace_message for name in self.principal_messages},
        }

    def checkout(self, sid):
        if not isinstance(sid, str) or not sid or not (row := self.runtime.store.session(sid)):
            raise Refused("Select an existing session.")
        directory = row["workspace"]
        if problem := self.refuse_admit(sid, info=row, workspace=directory):
            raise Refused(problem)
        managed, cleaned = self._managed_dict_for_session(sid, row)
        if cleaned:
            raise Refused("This worktree has been cleaned up.")
        return Checkout(directory, self.runtime.paths, managed,
                        mode="workspace" if row.get("confinement") else row["mode"],
                        agent_workspace=_parse_pins(row.get("pins")).get("agent_workspace"))

    @contextmanager
    def lease_checkout(self, sid, directory):
        """Keep a verified checkout in place for an interactive human editor or shell."""
        checkout = self.checkout(sid)
        root = checkout.root
        if str(root) != directory:
            raise Refused("The session workspace changed. Reopen the session.")
        info = root.stat()
        lease = object()
        # Resolve redirects and inspect the filesystem before taking shared locks.
        # Recheck session membership and reservations atomically with publication.
        with self.runtime.membership_guard(), self.runtime.state(sid).lock:
            row = self.runtime.store.session(sid)
            if not row or row["workspace"] != directory:
                raise Refused("The session workspace changed. Reopen the session.")
            if why := self.refuse_admit(sid, info=row, workspace=directory):
                raise Refused(why)
            with self._reservation_lock:
                if sid in self._deleting_sids:
                    raise Refused("The session is being deleted.")
                self._checkout_leases[lease] = (sid, root)
        try:
            yield {"directory": str(root), "identity": [info.st_dev, info.st_ino]}
        finally:
            with self._reservation_lock:
                del self._checkout_leases[lease]

    def _require_unused(self, directory):
        # Called with the reservation lock, including for shared nested checkouts.
        if any(path.is_relative_to(directory) for _, path in self._checkout_leases.values()):
            raise Refused("Close the open terminal in this worktree first.")

    def _in_use(self, sid):
        with self._reservation_lock:
            return any(owner == sid for owner, _ in self._checkout_leases.values())

    def comparison(self, sid, request):
        view = request.get("view", "unstaged")
        if view in ("turn", "since_turn"):
            seq = request.get("turn_seq")
            if type(seq) is not int:
                raise Refused("Select a turn in the current session.")
            for record in self.runtime.read_branch(sid):
                if record.seq != seq or not entries.has(record.entry, "turn_end"):
                    continue
                state = record.entry.get("git_state") or {}
                end = state.get("head_sha")
                if not end:
                    break
                if view == "since_turn":
                    return Comparison(view, (end,))
                start = state.get("start_head_sha")
                if not start:
                    raise Refused("This turn has no recorded starting commit.")
                return Comparison(view, (start, end))
            raise Refused("Select a turn that recorded a Git commit.")
        if view == "branch":
            managed, _ = self._managed_dict_for_session(sid)
            if not managed:
                raise Refused("Select a session with a linked worktree.")
            return Comparison(view, (managed["base_sha"],))
        if view not in ("unstaged", "staged"):
            raise Refused("Select working or staged changes.")
        return Comparison(view)

    def workspace_message(self, request, principal):
        if not attribution.is_user_actor(principal.actor):
            raise Refused("Only the human workspace view can inspect or edit checkout files.")
        action = request["message"]
        sid = request.get("session")
        path = request.get("path")
        revision = request.get("revision")
        try:
            checkout = self.checkout(sid)
            if action == "workspace/checkout":
                return {"ok": True, "directory": str(checkout.root)}
            if request.get("directory") != str(checkout.root):
                raise Refused("The session workspace changed. Reopen the session.")
            after = request.get("after", "")
            if action == "workspace/tree":
                return {"ok": True, **checkout.tree(request.get("path", ""), after)}
            if action == "workspace/read":
                return {"ok": True, "file": checkout.read(path)}
            if action == "workspace/save":
                return {"ok": True, **checkout.save(path, revision, request.get("text"))}
            changes = Changes(checkout, self.comparison(sid, request))
            if action == "workspace/diff":
                return {"ok": True, "diff": changes.preview(path, after=after)}
            return {"ok": True, **changes.stage(path, revision, request.get("hunk"))}
        except (OSError, ValueError, GitStateError) as error:
            raise Refused(str(error)) from None

    def _journal_path(self):
        return self.runtime.paths.worktrees_journal

    def _row(self, sid):
        rows = self.runtime.store.query(
            "SELECT * FROM session_worktrees WHERE session = ? AND additional=0", sid,
        )
        return rows[0] if rows else None

    def _row_by_path(self, wt_path):
        rows = self.runtime.store.query(
            "SELECT * FROM session_worktrees WHERE path = ?", wt_path,
        )
        return rows[0] if rows else None

    def _all_worktree_rows(self):
        return self.runtime.store.query("SELECT * FROM session_worktrees")

    def _rows_for(self, sids):
        if not sids:
            return {}
        rows = self.runtime.store.query(
            "SELECT * FROM session_worktrees "
            "WHERE additional=0 AND session IN (SELECT value FROM json_each(?))",
            json.dumps(list(sids)),
        )
        return {row["session"]: row for row in rows}

    def owned_checkouts(self, sids):
        """Only the sessions that created a checkout can make it available to reviewers."""
        return tuple(
            _row_to_managed(row).to_dict() for row in self.runtime.store.query(
                "SELECT * FROM session_worktrees WHERE cleaned_at IS NULL AND "
                "session IN (SELECT value FROM json_each(?)) ORDER BY path", json.dumps(list(sids)),
            )
        )

    def _managed_dict_for_session(self, sid, info=None):
        wt_row = self._row(sid)
        if wt_row is not None:
            return _row_to_managed(wt_row).to_dict(), wt_row["cleaned_at"] is not None
        row = info if isinstance(info, Mapping) else self.runtime.store.session(sid)
        if row is None:
            return None, False
        pins = _parse_pins(row.get("pins"))
        managed = pins.get("managed_worktree")
        if isinstance(managed, Mapping):
            wt_path = managed.get("path")
            owner_row = self._row_by_path(wt_path) if isinstance(wt_path, str) else None
            cleaned = owner_row is not None and owner_row["cleaned_at"] is not None
            return dict(managed), cleaned
        ws_canon = _canonical_path(row.get("workspace"))
        if ws_canon is not None:
            for candidate in self._all_worktree_rows():
                cand_path = Path(candidate["path"])
                if ws_canon == cand_path or ws_canon.is_relative_to(cand_path):
                    return _row_to_managed(candidate).to_dict(), candidate["cleaned_at"] is not None
        return None, False

    def _restore_pre_turn1_session_if_missing(self, sid, item, known_sessions):
        """Restore a pre-Turn-1 session row from the journal if `state.sqlite` was deleted."""
        if sid is None or sid in known_sessions or item.get("session_deleted"):
            return sid in known_sessions
        snapshot = item.get("session_row")
        if not isinstance(snapshot, Mapping):
            return False
        try:
            self.runtime.store.add_session(sid, dict(snapshot))
        except sqlite3.IntegrityError:
            pass
        known_sessions.add(sid)
        return True

    def begin(self):
        """Reconcile leftover creating/cleaning intents and restore journal state at boot."""
        jpath = self._journal_path()
        entries_map = journal.read_entries(jpath)
        known_sessions = set(self.runtime.store.session_ids())
        wt_root = self.runtime.paths.worktrees
        for op_id, item in list(entries_map.items()):
            if not isinstance(item, dict):
                continue
            state = item.get("state")
            sid = item.get("session")
            if state == "creating" and (owner := item.get("additional_for")) and item.get("meta"):
                # The log commits a session tool's creation. A crash before SQLite
                # publication must keep a checkout that the log already owns.
                meta = ManagedWorktree.from_dict(item["meta"])
                if owner in known_sessions and self._creation_logged(owner, meta):
                    if self._row_by_path(meta.path) is None:
                        self.runtime.store.write(
                            lambda db: _insert_worktree_row(db, owner, meta, additional=True)
                        )
                    journal.delete_entry(jpath, op_id)
                    continue
            if state == "creating":
                # Correlate committed SQLite owner by target_dir before rollback so a crash
                # between SQLite commit and after_commit never deletes a committed worktree.
                committed_row = (
                    self._row_by_path(item.get("target_dir"))
                    if isinstance(item.get("target_dir"), str)
                    else None
                )
                if committed_row is not None and committed_row["session"] in known_sessions:
                    committed_sid = committed_row["session"]
                    sess_row = self.runtime.store.session(committed_sid)
                    meta_dict = item.get("meta") or _row_to_managed(committed_row).to_dict()
                    journal.upsert_entry(
                        jpath,
                        op_id,
                        {
                            **item,
                            "state": "active",
                            "session": committed_sid,
                            "meta": meta_dict,
                            "branch_created_confirmed": True,
                            "session_row": _serialize_session_row(sess_row),
                        },
                    )
                    continue
                if sid is not None and sid in known_sessions and item.get("meta"):
                    try:
                        meta = ManagedWorktree.from_dict(item["meta"])
                    except WorktreeError:
                        continue
                    self.runtime.store.write(
                        lambda db, _s=sid, _m=meta: _insert_worktree_row(db, _s, _m)
                    )
                    journal.upsert_entry(
                        jpath,
                        op_id,
                        {**item, "state": "active", "branch_created_confirmed": True},
                    )
                    continue
                raw_meta = item.get("meta")
                meta_obj = ManagedWorktree.from_dict(raw_meta) if isinstance(raw_meta, Mapping) else None
                target_dir = item["target_dir"]
                common_dir = item["common_dir"]
                try:
                    has_wt_evidence = os.path.lexists(target_dir) or bool(
                        _verified_admin_entries_for(common_dir, target_dir)
                    )
                except WorktreeError:
                    has_wt_evidence = False
                # Only delete a named branch on creating boot rollback when Git creation
                # was positively confirmed or surviving checkout/admin evidence exists.
                allow_branch_delete = bool(item.get("created_branch", True)) and (
                    bool(item.get("branch_created_confirmed"))
                    or meta_obj is not None
                    or has_wt_evidence
                )
                try:
                    rollback_single_worktree(
                        item["repo_root"],
                        common_dir,
                        target_dir,
                        item.get("branch"),
                        created_branch=allow_branch_delete,
                        expected_path_identity=(
                            meta_obj.path_identity if meta_obj is not None else None
                        ),
                        expected_tip_sha=(
                            item.get("source_head_sha") if allow_branch_delete else None
                        ),
                        worktrees_root=wt_root,
                        meta=meta_obj,
                    )
                except Exception as exc:
                    print(
                        f"ZERO: leaving orphan worktree {op_id} in journal for retry: {exc}",
                        file=sys.stderr,
                        flush=True,
                    )
                else:
                    if artifacts_absent(
                        item["repo_root"],
                        common_dir,
                        target_dir,
                        item.get("branch"),
                        created_branch=allow_branch_delete,
                    ):
                        journal.delete_entry(jpath, op_id)
            elif state == "cleaning":
                self._finish_interrupted_cleanup(op_id, item, known_sessions)
            elif state == "active":
                if sid is not None and item.get("meta") and not item.get("session_deleted"):
                    if self._restore_pre_turn1_session_if_missing(sid, item, known_sessions):
                        if self._row(sid) is None:
                            try:
                                meta = ManagedWorktree.from_dict(item["meta"])
                            except WorktreeError:
                                continue
                            self.runtime.store.write(
                                lambda db, _s=sid, _m=meta: _insert_worktree_row(db, _s, _m)
                            )
            elif state == "cleaned":
                if item.get("additional_for"):
                    journal.delete_entry(jpath, op_id)
                    continue
                if sid is not None and item.get("meta") and not item.get("session_deleted"):
                    if self._restore_pre_turn1_session_if_missing(sid, item, known_sessions):
                        existing = self._row(sid)
                        if existing is None or existing["cleaned_at"] is None:
                            try:
                                meta = ManagedWorktree.from_dict(item["meta"])
                            except WorktreeError:
                                continue
                            self.runtime.store.write(
                                lambda db, _s=sid, _m=meta, _it=item: _insert_worktree_row(
                                    db,
                                    _s,
                                    _m,
                                    cleaned_at=float(_it.get("cleaned_at") or time.time()),
                                    branch_kept=_it.get("branch_kept"),
                                    commits_ahead=_it.get("commits_ahead"),
                                )
                            )
        cleaned_rows = self.runtime.store.query(
            "SELECT path FROM session_worktrees WHERE cleaned_at IS NOT NULL"
        )
        with self._reservation_lock:
            self._cleaned_paths.update(row["path"] for row in cleaned_rows)

    def _finish_interrupted_cleanup(self, op_id, item, known_sessions):
        jpath = self._journal_path()
        wt_root = self.runtime.paths.worktrees
        try:
            meta = ManagedWorktree.from_dict(item["meta"])
        except WorktreeError as exc:
            print(f"ZERO: malformed cleaning journal entry {op_id}: {exc}", file=sys.stderr, flush=True)
            return

        if item.get("physical_completed"):
            branch_kept = bool(item.get("branch_kept"))
            commits_ahead = int(item.get("commits_ahead") or 0)
            cleaned_at = float(item.get("cleaned_at") or time.time())
        else:
            saved_ahead = item.get("commits_ahead")
            saved_kept = item.get("branch_kept")
            try:
                result = cleanup_worktree(
                    meta,
                    keep_branch=item.get("keep_branch"),
                    force=bool(item.get("force", False)),
                    expected_tip_sha=item.get("expected_tip_sha"),
                    worktrees_root=wt_root,
                )
            except WorktreeError as exc:
                print(
                    f"ZERO: leaving interrupted worktree cleanup {op_id} pending: {exc}",
                    file=sys.stderr,
                    flush=True,
                )
                return
            branch_gone = (
                Path(meta.common_dir).is_dir()
                and not branch_exists(meta.common_dir, meta.branch)
            )
            branch_kept = (
                bool(saved_kept)
                if saved_kept is not None and branch_gone
                else bool(result["branch_kept"])
            )
            commits_ahead = (
                int(saved_ahead)
                if saved_ahead is not None and result["commits_ahead"] == 0 and branch_gone
                else int(result["commits_ahead"])
            )
            cleaned_at = float(item.get("cleaned_at") or time.time())
            item = journal.upsert_entry(
                jpath,
                op_id,
                {
                    **item,
                    "state": "cleaning",
                    "physical_started": True,
                    "physical_completed": True,
                    "cleaned_at": cleaned_at,
                    "branch_kept": branch_kept,
                    "commits_ahead": commits_ahead,
                },
            )

        with self._reservation_lock:
            self._retired_paths.add(meta.path)

        sid = item.get("session")
        log_ok = True
        if (
            sid is not None
            and not item.get("session_deleted")
            and self._restore_pre_turn1_session_if_missing(sid, item, known_sessions)
        ):
            log_path = self.runtime.paths.sessions / f"{sid}.jsonl"
            if log_path.exists():
                lock = self.runtime.session_lock(sid)
                try:
                    lock.acquire()
                    try:
                        log = self.runtime.log(sid, lock)
                        if log.has_torn_tail():
                            log._repair()
                        records = log.records()
                        has_header = bool(records) and entries.has(records[0].entry, "header")
                        already_logged = any(
                            rec.entry.type == WORKTREE_CLEANED_TYPE and rec.entry.get("path") == meta.path
                            for rec in records
                        )
                        if has_header and not already_logged:
                            log.append(
                                make_worktree_cleaned_entry(
                                    meta.path,
                                    meta.branch,
                                    branch_kept=branch_kept,
                                    commits_ahead=commits_ahead,
                                    cleaned_at=cleaned_at,
                                )
                            )
                        if has_header and not any(
                            rec.entry.type == WORKTREE_CLEANED_TYPE and rec.entry.get("path") == meta.path
                            for rec in log.records()
                        ):
                            log_ok = False
                    finally:
                        lock.release()
                except Exception as exc:
                    log_ok = False
                    print(
                        f"ZERO: could not append worktrees/cleaned during boot recovery for {sid}: {exc}",
                        file=sys.stderr,
                        flush=True,
                    )
            self.runtime.store.write(
                lambda db: _insert_worktree_row(
                    db,
                    sid,
                    meta,
                    additional=bool(item.get("additional_for")),
                    cleaned_at=cleaned_at,
                    branch_kept=branch_kept,
                    commits_ahead=commits_ahead,
                )
            )
            with self._reservation_lock:
                self._cleaned_paths.add(meta.path)
        if log_ok:
            journal.upsert_entry(
                jpath,
                op_id,
                {
                    **item,
                    "state": "cleaned",
                    "physical_started": True,
                    "physical_completed": True,
                    "cleaned_at": cleaned_at,
                    "branch_kept": branch_kept,
                    "commits_ahead": commits_ahead,
                },
            )
            with self._reservation_lock:
                self._retired_paths.discard(meta.path)

    def shared_workspace(self, workspace):
        """Look up a checkout we already manage without creating or taking ownership of it."""
        ws_canon = _canonical_path(workspace)
        if ws_canon is None:
            return None
        for candidate in self._all_worktree_rows():
            if candidate["cleaned_at"] is None and ws_canon.is_relative_to(candidate["path"]):
                return PreparedWorkspace(
                    workspace=str(ws_canon),
                    pins_patch={
                        "managed_worktree": _row_to_managed(candidate).to_dict(),
                        "managed_worktree_shared": True,
                    },
                )
        return None

    def prepare_workspace(self, workspace, request_fields, *, principal=None, additional_for=None):
        """Create a managed linked Git worktree, or attach existing managed metadata when inside one."""
        worktree_spec = request_fields.get("worktree")
        if worktree_spec is None or worktree_spec is False:
            return self.shared_workspace(workspace)
        if not isinstance(worktree_spec, (bool, str)):
            raise Refused("worktree must be a boolean, branch name string, or null.")
        jpath = self._journal_path()
        wt_root = self.runtime.paths.worktrees

        msg_id = request_fields.get("id")
        request_owner = None
        request_id = None
        request_digest = _request_digest(workspace, request_fields)
        if isinstance(msg_id, str) and msg_id:
            if principal is not None:
                request_owner = principal.owner_key
            else:
                source = request_fields.get("source")
                request_owner = f"local:{source or 'unknown'}"
            request_id = msg_id
            _, existing = journal.find_by_request(jpath, request_owner, request_id)
            if (
                existing is not None
                and not existing.get("session_deleted")
                and existing.get("state") in ("active", "cleaning", "cleaned")
                and isinstance(existing.get("session"), str)
                and self.runtime.store.session(existing["session"]) is not None
            ):
                saved_digest = existing.get("request_digest")
                if saved_digest is not None and saved_digest != request_digest:
                    raise Refused(
                        "This message id was already used for a different request."
                    )
                return PreparedWorkspace(reuse_session=existing["session"])

        op_id = secrets.token_hex(8)
        recorded_intent = {"additional_for": additional_for} if additional_for else {}

        def record_creating(intent):
            if additional_for and not recorded_intent.get("target_dir"):
                common = Path(intent["common_dir"])
                checkout = Path(intent["repo_root"]) / ".git"
                if common != checkout:
                    managed, cleaned = self._managed_dict_for_session(additional_for)
                    if cleaned or not managed or common != Path(managed["common_dir"]):
                        raise Refused("This checkout points to external Git administration.")
            recorded_intent.update(intent)
            journal.upsert_entry(
                jpath,
                op_id,
                {
                    "state": "creating",
                    "session": None,
                    "request_owner": request_owner,
                    "request_id": request_id,
                    "request_digest": request_digest,
                    **recorded_intent,
                },
            )

        try:
            meta = create_worktree(
                workspace,
                wt_root,
                worktree_spec=worktree_spec,
                on_intent=record_creating,
            )
        except WorktreeError as exc:
            if recorded_intent:
                try:
                    has_wt_evidence = os.path.lexists(recorded_intent["target_dir"]) or bool(
                        _verified_admin_entries_for(
                            recorded_intent["common_dir"], recorded_intent["target_dir"]
                        )
                    )
                except WorktreeError:
                    has_wt_evidence = False
                allow_branch_delete = bool(recorded_intent.get("created_branch", True)) and (
                    bool(recorded_intent.get("branch_created_confirmed")) or has_wt_evidence
                )
                if artifacts_absent(
                    recorded_intent["repo_root"],
                    recorded_intent["common_dir"],
                    recorded_intent["target_dir"],
                    recorded_intent.get("branch"),
                    created_branch=allow_branch_delete,
                ):
                    journal.delete_entry(jpath, op_id)
            raise Refused(str(exc)) from None

        journal.upsert_entry(
            jpath,
            op_id,
            {
                "state": "creating",
                "session": None,
                "request_owner": request_owner,
                "request_id": request_id,
                "request_digest": request_digest,
                **recorded_intent,
                "branch_created_confirmed": True,
                "meta": meta.to_dict(),
            },
        )

        pins_patch = {
            "managed_worktree": meta.to_dict(),
            "managed_worktree_shared": False,
            "ceiling": {"workspace": meta.path},
        }

        def write_row(db, sid):
            # Keep the journal until the owner is durable.
            _insert_worktree_row(db, sid, meta, additional=additional_for is not None)

        def after_commit(sid, row_snapshot=None):
            if additional_for:
                journal.delete_entry(jpath, op_id)
                return
            journal.upsert_entry(
                jpath,
                op_id,
                {
                    "state": "active",
                    "session": sid,
                    "request_owner": request_owner,
                    "request_id": request_id,
                    "request_digest": request_digest,
                    **recorded_intent,
                    "branch_created_confirmed": True,
                    "meta": meta.to_dict(),
                    "session_row": _serialize_session_row(row_snapshot),
                },
            )

        def rollback():
            try:
                rollback_worktree(meta, worktrees_root=wt_root)
            except Exception as exc:
                journal.upsert_entry(
                    jpath,
                    op_id,
                    {
                        "state": "creating",
                        "session": None,
                        "request_owner": request_owner,
                        "request_id": request_id,
                        "request_digest": request_digest,
                        **recorded_intent,
                        "branch_created_confirmed": True,
                        "meta": meta.to_dict(),
                    },
                )
                print(
                    f"ZERO: rollback of uncommitted worktree {meta.path} left for boot retry: {exc}",
                    file=sys.stderr,
                    flush=True,
                )
            else:
                if artifacts_absent(
                    meta.repo_root,
                    meta.common_dir,
                    meta.path,
                    meta.branch,
                    created_branch=meta.created_branch,
                ):
                    journal.delete_entry(jpath, op_id)

        return PreparedWorkspace(
            workspace=meta.path,
            pins_patch=pins_patch,
            row_writer=write_row,
            after_commit=after_commit,
            rollback=rollback,
        )

    def _workspace_for(self, sid, info=None):
        if isinstance(info, Mapping) and info.get("workspace"):
            return info["workspace"]
        row = self.runtime.store.session(sid)
        return row.get("workspace") if row is not None else None

    def _creation_logged(self, sid, meta):
        records = self.runtime.log(sid).records()
        inherited = attribution.copied_through(records[0]) if records else 0
        return any(
            rec.seq > inherited and rec.entry.type == WORKTREE_CREATED_TYPE
            and ManagedWorktree.from_dict(rec.entry.get("managed")) == meta
            for rec in records
        )

    def _additional(self, sid):
        return self.runtime.store.query(
            "SELECT * FROM session_worktrees WHERE session=? AND additional=1 "
            "AND cleaned_at IS NULL ORDER BY path", sid,
        )

    def _mount_owned(self, sid, session):
        metadata = tuple(_row_to_managed(row).to_dict() for row in self._additional(sid))
        for name in ("sandbox", "write_sandbox", "outside"):
            box = session.tool_context.get(name)
            if box is not None:
                box.own_checkouts(metadata)

    def session_built(self, sid, session):
        if session.tool_context.get("git_workspace"):
            self._mount_owned(sid, session)
            session.tool_context["own_worktrees"] = (
                lambda action, **options: self.operate(sid, session, action, **options)
            )
        session.tool_context["start_comparison"] = lambda inbox, workspace: self.start_comparison(
            sid, inbox, workspace,
        )

    def operate(self, sid, session, action, *, branch=None, path=None, file=None, force=False):
        box = session.tool_context["sandbox"]
        if action == "list":
            return [_worktree_summary(row) for row in self._additional(sid)]
        if action in ("create", "remove"):
            if box.read_only or box.writable_paths is not None or box.no_changes:
                raise Refused("This session is restricted to its admitted write roots.")
            box.check_identities()
        if action == "create":
            return self._create_additional(sid, session, box, branch)
        row = self._row_by_path(path) if path else None
        if not row or not row["additional"] or row["session"] != sid or row["cleaned_at"] is not None:
            raise Refused("Choose the path of a worktree owned by this session.")
        meta = _row_to_managed(row)
        if action == "diff":
            box.check_identities()
            checkout = Checkout(path, self.runtime.paths, meta.to_dict())
            return Changes(checkout, Comparison("branch", (meta.base_sha,))).preview(file)
        if action == "remove":
            return self._remove_additional(sid, session, meta, force)
        raise Refused("Choose create, list, diff or remove.")

    def _create_additional(self, sid, session, box, branch):
        with self.runtime.membership_guard():
            current = self.runtime.store.session(sid)
            if not current or Path(current["workspace"]) != box.workspace:
                raise Refused("The workspace changed before creation.")
            prepared = self.prepare_workspace(
                box.workspace, {"worktree": True if branch is None else branch}, additional_for=sid,
            )
            meta = ManagedWorktree.from_dict(prepared.pins_patch["managed_worktree"])
            # Check the proposed mount before committing. Once logged, a failure
            # publishing SQLite must leave the checkout for recovery.
            try:
                box.verified_checkout(meta.to_dict())
            except Exception:
                prepared.rollback()
                raise
            session.write(make_worktree_created_entry(meta))
            session.log.sync()
            self.runtime.store.write(lambda db: prepared.row_writer(db, sid))
            prepared.after_commit(sid)
            self._mount_owned(sid, session)
            return _worktree_summary(self._row_by_path(meta.path))

    def _remove_additional(self, sid, session, meta, force):
        with self.runtime.membership_guard():
            if any(
                row["id"] != sid and Path(row["workspace"]).is_relative_to(meta.path)
                for row in self.runtime.store.sessions()
            ):
                raise Refused("Another session is using this worktree.")
            jobs = session.tool_context.get("jobs")
            if jobs and jobs.count():
                raise Refused("Wait for this session’s running jobs before removing a worktree.")
            with self._reservation_lock:
                self._require_unused(meta.path)
                if meta.path in self._cleaning_paths or meta.path in self._retired_paths:
                    raise Refused("Worktree removal is already in progress.")
                self._cleaning_paths.add(meta.path)
        try:
            result = self._clean_additional(sid, session, meta, force)
            self._mount_owned(sid, session)
            return result
        finally:
            with self._reservation_lock:
                self._cleaning_paths.discard(meta.path)

    def _clean_additional(self, sid, session, meta, force):
        plan = self._cleanup_plan(meta, None, force)
        self._clean_checkout(
            sid, plan, additional=True, force=force, log=session.log, append=session.write,
            cleaned_at=self._cleanup_time(sid),
        )
        return _worktree_summary(self._row_by_path(meta.path))

    def start_comparison(self, sid, inbox, workspace):
        if workspace and has_git_ancestor(workspace):
            try:
                initial = head_sha(workspace)
            except GitStateError:
                return
            if initial:
                with self._pending_lock:
                    self._starts[sid] = (inbox, workspace, initial)

    def needs_turn_end_fields(self, sid, *, info=None):
        """Fast check outside `state.lock`: only Git workspaces need `git_state`."""
        workspace = self._workspace_for(sid, info=info)
        return has_git_ancestor(workspace)

    def prepare_turn_end_fields(self, sid, records, end_fields, *, info=None):
        """Collect `git_state` outside `state.lock` before returning a pure finalizer."""
        workspace = self._workspace_for(sid, info=info)
        if not has_git_ancestor(workspace):
            return None
        managed, cleaned = self._managed_dict_for_session(sid, info=info)
        if cleaned:
            return None
        base_sha = managed.get("base_sha") if isinstance(managed, Mapping) else None
        try:
            state = collect_git_state(
                workspace,
                base_sha=base_sha,
                timeout_seconds=TURN_END_GIT_TIMEOUT_SECONDS,
            )
        except GitStateError as exc:
            print(
                f"ZERO: git_state probe failed at turn_end for {sid}: {exc}",
                file=sys.stderr,
                flush=True,
            )
            return lambda _db, _err=str(exc): {"git_state_error": _err}
        if state is None:
            return None
        # Per-path observations serve the live reader. Keep one checkout
        # digest in history instead of copying the map into every turn.
        state.pop("path_revisions", None)
        # A parked turn keeps its starting point. A resumed turn whose process
        # was replaced only has a closing commit, never a guessed comparison.
        with self._pending_lock:
            start = self._starts.get(sid)
        if state and start and start[:2] == (end_fields.get("inbox"), workspace):
            state["start_head_sha"] = start[2]
        return lambda _db, _state=state: {"git_state": _state}

    def turn_ended(self, sid, outcome, **kwargs):
        if outcome != "waiting":
            with self._pending_lock:
                self._starts.pop(sid, None)

    def worktree_summary(self, sid):
        """Return managed worktree DB summary for `sid` without running live Git probes."""
        return _worktree_summary(self._row(sid))

    def session_read_fields(self, sid):
        """Attach live `git_state` (or `git_state_error` without losing history) and `worktree`."""
        info = self.runtime.store.session(sid)
        if info is None:
            return {}
        wt_row = self._row(sid)
        managed, cleaned = self._managed_dict_for_session(sid, info=info)
        git_state = None
        git_state_error = None
        if not cleaned:
            base_sha = managed.get("base_sha") if isinstance(managed, Mapping) else None
            try:
                git_state = collect_git_state(info.get("workspace"), base_sha=base_sha)
            except GitStateError as exc:
                git_state = None
                git_state_error = str(exc)
        result = {
            "git_state": git_state,
            "worktree": _worktree_summary(wt_row),
        }
        if git_state_error is not None:
            result["git_state_error"] = git_state_error
        return result

    def annotate(self, rows):
        """Attach `worktree` summary (or None) onto every session list row."""
        if not rows:
            return
        by_sid = self._rows_for([row["id"] for row in rows])
        for row in rows:
            row["worktree"] = _worktree_summary(by_sid.get(row["id"]))

    def header_row_fields(self, sid, info=None):
        """Stamp worktree ownership (and pre-Turn-1 cleanup, if any) in the header row."""
        wt_row = self._row(sid)
        if wt_row is None:
            if isinstance(info, Mapping) and info.get("_owns_new_worktree"):
                return {"worktree_owner": True}
            return {}
        fields = {"worktree_owner": True}
        if wt_row["cleaned_at"] is not None:
            fields["worktree_cleaned"] = {
                "cleaned_at": wt_row["cleaned_at"],
                "branch_kept": bool(wt_row["branch_kept"]),
                "commits_ahead": int(wt_row["commits_ahead"] or 0),
            }
        return fields

    def fork_header_row_fields(self, parent_sid, info):
        """Stamp `worktree_owner` when a fork creates its own new managed worktree."""
        if isinstance(info, Mapping) and info.get("_owns_new_worktree"):
            return {"worktree_owner": True}
        return {}

    def rebuild(self, db, sid, records):
        """A fork sees its parent's history but owns only its own creations."""
        db.execute("DELETE FROM session_worktrees WHERE session = ?", (sid,))
        if not records or not entries.has(records[0].entry, "header"):
            return
        inherited = attribution.copied_through(records[0])
        row = records[0].entry.get("row") or {}
        pins = row.get("pins") or {}
        owned, cleaned = {}, {}
        if (pins.get("managed_worktree") and not pins.get("managed_worktree_shared")
                and row.get("worktree_owner", row.get("parent") is None)):
            main = ManagedWorktree.from_dict(pins["managed_worktree"])
            if self._committed_owners.get(main.path, sid) == sid:
                owned[main.path] = (main, False)
            if row.get("worktree_cleaned"):
                cleaned[main.path] = row["worktree_cleaned"]
        for record in records:
            if record.seq <= inherited:
                continue
            entry = record.entry
            if entry.type == WORKTREE_CREATED_TYPE:
                meta = ManagedWorktree.from_dict(entry.get("managed"))
                owned[meta.path] = (meta, True)
            elif entry.type == WORKTREE_CLEANED_TYPE:
                cleaned[entry.get("path")] = entry
        for path, (meta, additional) in owned.items():
            end = cleaned.get(path, {})
            _insert_worktree_row(
                db, sid, meta, additional=additional, cleaned_at=end.get("cleaned_at"),
                branch_kept=end.get("branch_kept"), commits_ahead=end.get("commits_ahead"),
            )
            if end.get("cleaned_at") is not None:
                with self._reservation_lock:
                    self._cleaned_paths.add(path)

    def _worktree_path_for_session(self, sid, *, info=None):
        wt_row = self._row(sid)
        if wt_row is not None:
            return wt_row["path"], wt_row["cleaned_at"] is not None
        managed, cleaned = self._managed_dict_for_session(sid, info=info)
        if isinstance(managed, Mapping) and isinstance(managed.get("path"), str):
            return managed["path"], cleaned
        return None, False

    def _reserved_snapshot(self):
        with self._reservation_lock:
            return (
                tuple(self._cleaning_paths),
                tuple(self._retired_paths),
                tuple(self._cleaned_paths),
            )

    def _path_matches_reserved_or_cleaned(self, target_path):
        cleaning, retired, cleaned = self._reserved_snapshot()
        if not cleaning and not retired and not cleaned:
            return None
        canon = _canonical_path(target_path)
        if canon is None:
            return None
        for wt_str in cleaning:
            wt_p = Path(wt_str)
            if canon == wt_p or canon.is_relative_to(wt_p):
                return "This managed worktree is currently being cleaned up."
        for wt_str in retired:
            wt_p = Path(wt_str)
            if canon == wt_p or canon.is_relative_to(wt_p):
                return "This managed worktree has already been cleaned up."
        for wt_str in cleaned:
            wt_p = Path(wt_str)
            if canon == wt_p or canon.is_relative_to(wt_p):
                return "This managed worktree has already been cleaned up."
        return None

    def refuse_admit(self, sid=None, *, info=None, workspace=None):
        """Refuse admission on any session/workspace bound to a cleaning, retired, or cleaned worktree."""
        # Fast O(1) path under state.lock: zero SQLite or disk I/O when no worktree is
        # cleaning, retired, or cleaned.
        cleaning, retired, cleaned = self._reserved_snapshot()
        if not cleaning and not retired and not cleaned:
            return None
        if workspace is not None:
            if why := self._path_matches_reserved_or_cleaned(workspace):
                return why
        if sid is None:
            return None
        with self._reservation_lock:
            if sid in self._cleaning_sids or sid in self._deleting_sids:
                return "This session's managed worktree is currently being cleaned up."
        if retired and any(row["path"] in retired for row in self._additional(sid)):
            return "This session's managed worktree is currently being cleaned up."
        wt_path, wt_cleaned = self._worktree_path_for_session(sid, info=info)
        if wt_path is not None:
            if wt_path in cleaning:
                return "This session's managed worktree is currently being cleaned up."
            if wt_path in retired or wt_path in cleaned or wt_cleaned:
                return "This session's managed worktree has already been cleaned up."
        ws = (
            info.get("workspace")
            if isinstance(info, Mapping)
            else None
        )
        if ws is None and wt_path is None:
            row = self.runtime.store.session(sid)
            ws = row.get("workspace") if row is not None else None
        if ws is not None:
            return self._path_matches_reserved_or_cleaned(ws)
        return None

    def refuse_fork(self, sid, *, info=None):
        """Refuse forks or child subagents on any session bound to a cleaning or cleaned worktree."""
        return self.refuse_admit(sid, info=info)

    def refuse_workspace_change(
        self, sid, new_workspace, *, current_workspace=None, info=None,
    ):
        """Refuse `session/set(workspace=...)` moving into or out of a cleaning/cleaned worktree."""
        if why := self.refuse_admit(sid, info=info):
            return why
        if current_workspace != new_workspace and self._additional(sid):
            return "Remove this session’s additional worktrees before moving the workspace."
        if current_workspace != new_workspace and self._in_use(sid):
            return "Close this session's terminal before changing its workspace."
        if current_workspace is not None:
            if why := self._path_matches_reserved_or_cleaned(current_workspace):
                return why
        if new_workspace is not None:
            if why := self._path_matches_reserved_or_cleaned(new_workspace):
                return why
        return None

    def _owned_rows(self, sid):
        return self.runtime.store.query(
            "SELECT * FROM session_worktrees WHERE session=? ORDER BY additional, path", sid,
        )

    def _sharing_sessions(self, sid, rows, *, deleting=False):
        found = {sid}
        for row in rows:
            if row["cleaned_at"] is not None:
                continue
            sharing = self._sessions_sharing_worktree(sid, row["path"], not row["additional"])
            if len(sharing) > 1 and (deleting or row["additional"]):
                raise Refused(
                    "Cannot clean up this session while other sessions share its managed "
                    "worktree; delete or clean up those sessions first."
                )
            found.update(sharing)
        return sorted(found)

    def _reserve_checkouts(self, sid, rows, *, deleting=False):
        paths = {row["path"] for row in rows if row["cleaned_at"] is None}
        with self._reservation_lock:
            if (sid in self._deleting_sids or sid in self._cleaning_sids
                    or paths & (self._cleaning_paths | self._retired_paths)):
                raise Refused("Worktree cleanup is already in progress for this worktree.")
            for path in paths:
                self._require_unused(path)
            self._cleaning_paths.update(paths)
            if deleting:
                self._deleting_sids[sid] = paths
            else:
                self._cleaning_sids.add(sid)
        return paths

    @contextmanager
    def reserve_delete(self, sid):
        """Reserve the entire owned set before taking the session lock."""
        with self.runtime.membership_guard():
            rows = self._owned_rows(sid)
            self._sharing_sessions(sid, rows, deleting=True)
            reserved = self._reserve_checkouts(sid, rows, deleting=True)
        try:
            yield
        finally:
            with self._reservation_lock:
                self._cleaning_paths.difference_update(reserved)
                del self._deleting_sids[sid]

    def refuse_delete(self, sid):
        if self._in_use(sid):
            return "Close this session's terminal before deleting it."
        rows = self._owned_rows(sid)
        with self._reservation_lock:
            paths = {row["path"] for row in rows if row["cleaned_at"] is None}
            reserved = self._deleting_sids.get(sid)
            if (paths & self._retired_paths or (reserved is not None and paths != reserved)
                    or (reserved is None and paths & self._cleaning_paths)):
                return "This session's managed worktree is currently being cleaned up."
        try:
            self._sharing_sessions(sid, rows, deleting=True)
            self._preflight(rows, None, False)
        except Refused as error:
            return str(error)
        return None

    def before_trash(self, sid):
        """Clean every reserved checkout before forgetting its ownership rows."""
        rows = self._owned_rows(sid)
        if not rows:
            return
        plans = self._preflight(rows, None, False)
        if plans:
            log = self.runtime.log(sid)
            self._clean_all(sid, plans, False, log if log.path.exists() else None)
        with self._pending_lock:
            self._pending_delete[sid] = [row["path"] for row in rows]

    def session_deleted(self, sid):
        """Retire the primary creation journal so deleted sessions never resurrect."""
        with self._pending_lock:
            self._starts.pop(sid, None)
            paths = self._pending_delete.pop(sid, ())
        jpath = self._journal_path()
        op_id, entry = journal.find_by_session(jpath, sid)
        if op_id is not None:
            retired = {k: v for k, v in entry.items() if k != "session_row"}
            journal.upsert_entry(jpath, op_id, {**retired, "session_deleted": True})
        with self._reservation_lock:
            self._cleaned_paths.difference_update(paths)

    def _sessions_sharing_worktree(self, owner_sid, wt_path, include_descendants=True):
        """Find sessions bound by inheritance, managed pins or workspace path."""
        wt_target = Path(wt_path)
        found = {owner_sid}
        if include_descendants:
            found.update(sid for sid in self.runtime.descendant_sessions(owner_sid)
                         if self.runtime.store.session(sid) is not None)
        for row in self.runtime.store.sessions():
            sid = row["id"]
            if sid in found:
                continue
            pins = _parse_pins(row.get("pins"))
            managed = pins.get("managed_worktree")
            if isinstance(managed, Mapping) and managed.get("path") == wt_path:
                found.add(sid)
                continue
            ws_canon = _canonical_path(row.get("workspace"))
            if ws_canon is not None and (ws_canon == wt_target or ws_canon.is_relative_to(wt_target)):
                found.add(sid)
        return sorted(found)

    def _verify_idle_under_state_locks(self, sharing_sids, busy_msg):
        """Check every sharing session is idle (no runner/queued/ask/active jobs)."""
        for target_sid in sharing_sids:
            row = self.runtime.store.session(target_sid)
            if row is None:
                continue
            state = self.runtime.state(target_sid)
            if (
                state.runner is not None
                or state.running is not None
                or row["state"] in ("running", "waiting")
                or self.runtime.store.has_queued(target_sid)
            ):
                raise Refused(busy_msg)
            if self.runtime.store.open_ask(target_sid) is not None:
                raise Refused(
                    f"Cannot clean up worktree while session {target_sid} has an open ask."
                )

    def cleanup_worktree_message(self, request, *, claim=None, principal=None,
                                 discard_created_branches=False):
        """Handle `session/cleanup_worktree` with optimistic `expected_seq` and leaf reservation."""
        sid = request.get("session")
        if not isinstance(sid, str) or not sid:
            raise Refused("session/cleanup_worktree needs a session string.")
        keep_branch = request.get("keep_branch")
        if keep_branch is not None and not isinstance(keep_branch, bool):
            raise Refused("keep_branch must be true, false, or null.")
        force = request.get("force", False)
        if not isinstance(force, bool):
            raise Refused("force must be true or false.")
        expected_seq = request.get("expected_seq")
        if expected_seq is not None and (type(expected_seq) is not int or expected_seq < 0):
            raise Refused("expected_seq must be a nonnegative integer.")
        if self.runtime.store.session(sid) is None:
            raise Refused(f"no session {sid!r}")

        busy = "Cannot clean up worktree while a turn is running or waiting; stop the session first."

        # Lock order: membership_guard -> state.lock (sorted sids) -> _reservation_lock (leaf).
        with self.runtime.membership_guard():
            owner_state = self.runtime.state(sid)
            with owner_state.lock:
                if owner_state.blocked:
                    raise Refused("This session's log is blocked.")
                if expected_seq is not None:
                    if mismatch := self.runtime.check_expected_seq(sid, expected_seq):
                        return {"ok": True, **mismatch}
            rows = self._owned_rows(sid)
            if not rows:
                raise Refused(f"Session {sid!r} does not have a managed worktree.")
            if all(row["cleaned_at"] is not None for row in rows):
                if claim is not None:
                    claim()
                latest = max(row["cleaned_at"] for row in rows)
                return self._cleanup_receipt(sid, [row for row in rows if row["cleaned_at"] == latest])
            sharing_sids = self._sharing_sessions(sid, rows)
            with ExitStack() as locks:
                for target_sid in sharing_sids:
                    locks.enter_context(self.runtime.state(target_sid).lock)
                if owner_state.blocked:
                    raise Refused("This session's log is blocked.")
                if expected_seq is not None:
                    if mismatch := self.runtime.check_expected_seq(sid, expected_seq):
                        return {"ok": True, **mismatch}
                self._verify_idle_under_state_locks(sharing_sids, busy)
                reserved = self._reserve_checkouts(sid, rows)

        requeued_after_abort = False
        try:
            # Re-verify queued notices and active jobs once more under the reservation so a
            # background job settling right before reservation cannot slip past cleanup.
            for target_sid in sharing_sids:
                for service in self.runtime.services.values():
                    if service is self:
                        continue
                    if why := service.refuse_worktree_cleanup(
                        target_sid, principal=principal,
                    ):
                        raise Refused(why)
                if self.runtime.store.has_queued(target_sid):
                    requeued_after_abort = True
                    raise Refused(busy)

            log_path = self.runtime.paths.sessions / f"{sid}.jsonl"
            lock = self.runtime.session_lock(sid) if log_path.exists() else None
            log = None
            has_header = False
            if lock is not None:
                try:
                    lock.acquire()
                except Busy as exc:
                    raise Refused(str(exc)) from None
            try:
                if lock is not None:
                    log = self.runtime.log(sid, lock)
                    try:
                        records = log.records()
                        if log.has_torn_tail():
                            raise DamagedLog(f"torn session log at {log.path}")
                        has_header = bool(records) and entries.has(records[0].entry, "header")
                    except timeline.UNOPENABLE_LOG_ERRORS as exc:
                        self.runtime.state(sid).block()
                        raise Refused(str(exc)) from None
                    except DamagedLog as exc:
                        raise Refused(str(exc)) from None

                plans = self._preflight(rows, keep_branch, force,
                                        discard_created_branches=discard_created_branches)
                if claim is not None:
                    claim()
                self._clean_all(sid, plans, force, log if has_header else None)
                return self._cleanup_receipt(sid, [
                    row for row in self._owned_rows(sid) if row["path"] in reserved
                ])
            finally:
                if lock is not None:
                    lock.release()
        finally:
            with self._reservation_lock:
                self._cleaning_paths.difference_update(reserved)
                self._cleaning_sids.remove(sid)
            if requeued_after_abort and self.runtime.started:
                for target_sid in sharing_sids:
                    self.runtime.dispatch(target_sid)

    def _cleanup_time(self, sid):
        # One durable transaction time for all its checkouts. Order successive
        # removals even on coarse clocks or when the wall clock moves back.
        last = self.runtime.store.query(
            "SELECT MAX(cleaned_at) AS latest FROM session_worktrees WHERE session=?", sid,
        )[0]["latest"]
        now = time.time()
        return now if last is None or last < now else math.nextafter(last, math.inf)

    @staticmethod
    def _cleanup_receipt(sid, rows):
        reply = {"ok": True, "session": sid, "cleaned": True}
        if len(rows) > 1:
            return {**reply, "worktrees": [_worktree_summary(row) for row in rows]}
        row, = rows
        return {**reply, "path": row["path"], "branch": row["branch"],
                "branch_kept": bool(row["branch_kept"]), "commits_ahead": int(row["commits_ahead"] or 0)}

    def _cleanup_plan(self, meta, keep_branch, force):
        ahead, tip, keep = check_cleanup_preconditions(
            meta, keep_branch=keep_branch, force=force, worktrees_root=self.runtime.paths.worktrees,
        )
        if os.path.lexists(Path(meta.admin_dir) / "locked"):
            raise WorktreeError(f"Cannot remove locked worktree {meta.path}.")
        return meta, ahead, tip, keep

    def _preflight(self, rows, keep_branch, force, *, discard_created_branches=False):
        # Check every path before claiming the request or removing the first one.
        plans = []
        try:
            for row in rows:
                if row["cleaned_at"] is not None:
                    continue
                meta = _row_to_managed(row)
                keep = False if discard_created_branches and meta.created_branch else keep_branch
                plans.append((bool(row["additional"]), self._cleanup_plan(meta, keep, force)))
        except WorktreeError as exc:
            raise Refused(str(exc)) from None
        return plans

    def _clean_all(self, sid, plans, force, log):
        cleaned_at = self._cleanup_time(sid)
        try:
            for additional, plan in plans:
                self._clean_checkout(
                    sid, plan, additional=additional, force=force, log=log,
                    append=log.append if log else None, cleaned_at=cleaned_at,
                )
        except WorktreeError as exc:
            raise Refused(str(exc)) from None
        finally:
            state = self.runtime.state(sid)
            with state.lock:
                state.clear_harness()
            self.runtime.store.touch_sessions([sid])

    def _clean_checkout(self, sid, plan, *, additional, force, log, append, cleaned_at):
        """Journal each physical operation until both the session log and store agree."""
        meta, ahead, tip, keep = plan
        jpath = self._journal_path()
        op_id, previous = (None, None) if additional else journal.find_by_session(jpath, sid)
        op_id = op_id or secrets.token_hex(8)
        existed = os.path.lexists(meta.path)
        branch_before = branch_exists(meta.common_dir, meta.branch) if (
            Path(meta.common_dir).is_dir() and meta.branch
        ) else False
        item = {
            **(previous or {}), "state": "cleaning", "session": sid, "meta": meta.to_dict(),
            "expected_tip_sha": tip, "keep_branch": keep, "force": force, "commits_ahead": ahead,
            "branch_kept": keep, "cleaned_at": cleaned_at,
            "physical_started": False, "physical_completed": False,
        }
        if additional:
            item["additional_for"] = sid
        journal.upsert_entry(jpath, op_id, item)
        try:
            result = cleanup_worktree(
                meta, keep_branch=keep, force=force, expected_tip_sha=tip,
                worktrees_root=self.runtime.paths.worktrees,
            )
        except WorktreeError:
            unchanged = os.path.lexists(meta.path) == existed and (
                not meta.branch or not Path(meta.common_dir).is_dir()
                or branch_exists(meta.common_dir, meta.branch) == branch_before
            )
            if unchanged:
                if previous is None:
                    journal.delete_entry(jpath, op_id)
                else:
                    journal.upsert_entry(jpath, op_id, previous)
            else:
                with self._reservation_lock:
                    self._retired_paths.add(meta.path)
                journal.upsert_entry(jpath, op_id, {**item, "physical_started": True})
            raise
        with self._reservation_lock:
            self._retired_paths.add(meta.path)
        end = dict(cleaned_at=cleaned_at, branch_kept=result["branch_kept"],
                   commits_ahead=result["commits_ahead"])
        completed = {**item, **end, "physical_started": True, "physical_completed": True}
        journal.upsert_entry(jpath, op_id, completed)
        if append is not None:
            append(make_worktree_cleaned_entry(meta.path, meta.branch, **end))
            log.sync()
        self.runtime.store.write(
            lambda db: _insert_worktree_row(db, sid, meta, additional=additional, **end)
        )
        with self._reservation_lock:
            self._cleaned_paths.add(meta.path)
            self._retired_paths.discard(meta.path)
        if additional:
            journal.delete_entry(jpath, op_id)
        else:
            journal.upsert_entry(jpath, op_id, {**completed, "state": "cleaned"})
