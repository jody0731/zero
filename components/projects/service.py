"""Server service for explicit Projects, session bindings, and live project grants."""

import json
import sys
import threading
import time
from collections.abc import Mapping
from pathlib import Path

from core import attribution, entries
from components.projects import store
from components.projects.entries import (
    SESSION_POSITION_TYPE, SESSION_PROJECT_SET_TYPE,
    make_position_entry, make_session_project_set_entry,
)
from server import replies
from server.services import Refused, Service

SCHEMA = """
CREATE TABLE IF NOT EXISTS session_projects (
    session TEXT PRIMARY KEY REFERENCES sessions(id) ON DELETE CASCADE,
    project_id TEXT,
    explicit INTEGER NOT NULL DEFAULT 1
);
"""


def _destination(request, source):
    anchor, position = request.get("anchor"), request.get("position")
    if not isinstance(anchor, str) or not anchor or anchor == source or position not in ("before", "after"):
        raise Refused("Choose a different row and a position before or after it.")
    return anchor, position


def _rank_near(rows, source, anchor, position):
    """Bisect one gap in the given order, changing only the dragged row.

    Even across later changes of scope or pin state there are no ties. At the
    top, stay inside the same microsecond so the next new session lands first.
    """
    keys = sorted(replies.session_order(row) for sid, row in rows.items() if sid != source)
    index = keys.index(replies.session_order(rows[anchor])) + (position == "before")
    low = keys[index - 1] if index else ""
    high = keys[index] if index < len(keys) else f"{int(low[:16].ljust(16, '0'), 16) + 1:016x}"
    width = max(len(low), len(high)) + 1
    middle = (int(low.ljust(width, "0"), 16) + int(high.ljust(width, "0"), 16)) // 2
    return f"{middle:0{width}x}".rstrip("0")


class SessionProjectGrants:
    """Live adapter wired into `session.tool_context['project_grants']`."""

    def __init__(self, service, sid):
        self._service = service
        self._sid = sid

    def project_id(self):
        """Return this session's current active project id, read live."""
        return self._service.project_id_for(self._sid)

    def grants(self, project_id=None):
        """Return live user grants for `project_id` (or this session's current project)."""
        pid = self.project_id() if project_id is None else project_id
        if not pid:
            return []
        return self._service.project_grants(pid)


class ProjectsService(Service):
    name = "projects"
    schema = SCHEMA
    tables = ("session_projects",)
    deferred_claim_messages = ("session/project_set",)

    def __init__(self, projects_path=None):
        self._projects_path = projects_path
        self._set_lock = threading.RLock()

    def membership_lock(self):
        """Lock serializing session creation and workspace moves with Project mutations."""
        return self._set_lock

    def projects_path(self):
        if self._projects_path is not None:
            raw = self._projects_path() if callable(self._projects_path) else self._projects_path
            return Path(raw)
        return self.runtime.paths.projects

    def messages(self):
        return {
            "project/list": self.list_projects_message,
            "project/add": self.add_project_message,
            "project/remove": self.remove_project_message,
            "project/rename": self.rename_project_message,
            "project/reorder": self.reorder_project_message,
            "session/pin": self.pin_message,
            "session/reorder": self.reorder_session_message,
            "session/project_set": self.set_session_project_message,
        }

    def session_read_fields(self, sid):
        return {"project_id": self.project_id_for(sid)}

    def begin(self):
        """Resume interrupted project removals and normalize stale explicit refs."""
        with self._set_lock:
            try:
                removing = store.read_removing_projects(self.projects_path(), strict=True)
            except (ValueError, OSError) as exc:
                print(
                    f"ZERO: could not inspect pending project removals at boot; "
                    f"preserving explicit session bindings: {exc}",
                    file=sys.stderr,
                    flush=True,
                )
                return
            for project_id in sorted(removing):
                try:
                    self._remove_project_locked(project_id)
                except (Refused, ValueError, OSError) as exc:
                    # Keep the removing tombstone intact so sessions stay Unassigned
                    # until any blocked/damaged log or registry error is fixed.
                    print(
                        f"ZERO: leaving removing project {project_id} pending: {exc}",
                        file=sys.stderr,
                        flush=True,
                    )
            try:
                live = store.read_projects(self.projects_path(), strict=True)
            except (ValueError, OSError) as exc:
                print(
                    f"ZERO: could not read projects registry at boot; "
                    f"preserving explicit session bindings: {exc}",
                    file=sys.stderr,
                    flush=True,
                )
                return
            rows = self.runtime.store.query(
                "SELECT session, project_id FROM session_projects "
                "WHERE explicit = 1 AND project_id IS NOT NULL"
            )
            stale = [row["session"] for row in rows if row["project_id"] not in live]
            if stale:
                def change(db):
                    db.executemany(
                        "UPDATE session_projects SET project_id = NULL WHERE session = ?",
                        [(sid,) for sid in stale],
                    )

                self.runtime.store.write(change)

    def project(self, project_id):
        """Return the live `ProjectRecord` for `project_id`, or None."""
        if not isinstance(project_id, str) or not project_id:
            return None
        return store.read_projects(self.projects_path()).get(project_id)

    def require_project(self, project_id):
        """Return the live `ProjectRecord` for `project_id`, or raise Refused."""
        found = self.project(project_id)
        if found is None:
            raise Refused(f"No project {project_id!r}.")
        return found

    def project_grants(self, project_id):
        """Return live project-scoped grants for `project_id`."""
        return store.read_project_grants(self.projects_path(), project_id)

    def save_grant(self, project_id, grant, *, session=None):
        """Save a project-scoped grant iff `project_id` still exists."""
        try:
            return store.save_project_grant(
                self.projects_path(), project_id, grant, session=session,
            )
        except ValueError as exc:
            raise Refused(str(exc)) from None

    def save_grant_for_session(self, sid, project_id, grant):
        """Atomically verify `sid` is still bound to `project_id` and save a grant."""
        with self._set_lock:
            try:
                return store.save_project_grant(
                    self.projects_path(),
                    project_id,
                    grant,
                    session=sid,
                    check=lambda live: self.project_id_for(sid, projects=live) == project_id,
                )
            except ValueError as exc:
                raise Refused(str(exc)) from None

    def forget_grant(self, project_id, grant_id):
        """Remove a project-scoped grant from `projects.json`."""
        try:
            return store.forget_project_grant(self.projects_path(), project_id, grant_id)
        except ValueError as exc:
            raise Refused(str(exc)) from None

    def set_explicit_in_tx(self, db, sid, project_id):
        """Record an explicit session project assignment inside an open DB transaction."""
        db.execute(
            "INSERT OR REPLACE INTO session_projects (session, project_id, explicit) "
            "VALUES (?, ?, 1)",
            (sid, project_id),
        )

    def _explicit_rows_for(self, sids):
        if not sids:
            return {}
        rows = self.runtime.store.query(
            "SELECT session, project_id, explicit FROM session_projects "
            "WHERE session IN (SELECT value FROM json_each(?))",
            json.dumps(list(sids)),
        )
        return {row["session"]: row for row in rows}

    def project_id_for(self, sid, *, workspace=None, projects=None, removing=None):
        """Compute `sid`'s active project id live (explicit override or path match)."""
        if projects is None:
            live, removing_map = store.read_projects_state(self.projects_path())
            if removing is not None:
                removing_map = removing
        else:
            live = projects
            removing_map = (
                store.read_removing_projects(self.projects_path())
                if removing is None
                else removing
            )
        explicit_rows = self.runtime.store.query(
            "SELECT project_id, explicit FROM session_projects WHERE session = ?", sid,
        )
        if explicit_rows and explicit_rows[0]["explicit"]:
            pid = explicit_rows[0]["project_id"]
            if pid is None or pid not in live:
                return None
            return pid
        if workspace is None:
            info = self.runtime.store.session(sid)
            if info is None:
                return None
            workspace = info.get("workspace")
        return store.resolve_project_for_path(workspace, live, removing=removing_map)

    def _validated_explicit_project_id(self, project_id, *, context):
        """Normalize a stale explicit `project_id` to None only after a strict registry read."""
        if project_id is None:
            return None
        try:
            live = store.read_projects(self.projects_path(), strict=True)
        except (ValueError, OSError) as exc:
            print(
                f"ZERO: could not verify project binding during {context}; "
                f"preserving recorded project_id: {exc}",
                file=sys.stderr,
                flush=True,
            )
            return project_id
        return project_id if project_id in live else None

    def header_row_fields(self, sid, info=None):
        """Stamp explicit `project_binding` into Turn 1's `sessions/header` row."""
        rows = self.runtime.store.query(
            "SELECT project_id, explicit FROM session_projects WHERE session = ?", sid,
        )
        if not rows or not rows[0]["explicit"]:
            return {}
        pid = self._validated_explicit_project_id(
            rows[0]["project_id"], context=f"header for {sid}",
        )
        return {"project_binding": {"project_id": pid, "explicit": True}}

    def fork_header_row_fields(self, parent_sid, info):
        """Snapshot parent's explicit `project_binding` once for the child's fork header."""
        return self.header_row_fields(parent_sid)

    def session_forked(self, db, parent_sid, child_sid, copied_records, *, header_row=None):
        """Mirror the child's header project binding into `session_projects`."""
        if header_row is not None:
            binding = (
                header_row.get("project_binding")
                if isinstance(header_row, Mapping)
                else None
            )
            if isinstance(binding, Mapping) and binding.get("explicit"):
                raw_pid = binding.get("project_id")
                pid = raw_pid if isinstance(raw_pid, str) else None
                pid = self._validated_explicit_project_id(pid, context=f"fork {child_sid}")
                self.set_explicit_in_tx(db, child_sid, pid)
            return
        row = db.execute(
            "SELECT project_id, explicit FROM session_projects WHERE session = ?",
            (parent_sid,),
        ).fetchone()
        if row is not None and row["explicit"]:
            pid = self._validated_explicit_project_id(
                row["project_id"], context=f"fork {child_sid}",
            )
            self.set_explicit_in_tx(db, child_sid, pid)

    def rebuild(self, db, sid, records):
        """Rebuild `session_projects` for `sid` from its header and own log records."""
        has_explicit = False
        pinned, order = False, None
        project_id = None
        inherited = 0
        if records and entries.has(records[0].entry, "header"):
            inherited = attribution.copied_through(records[0])
            header_row = records[0].entry.get("row") or {}
            binding = header_row.get("project_binding") if isinstance(header_row, Mapping) else None
            if isinstance(binding, Mapping) and binding.get("explicit"):
                has_explicit = True
                raw_pid = binding.get("project_id")
                project_id = raw_pid if isinstance(raw_pid, str) else None
        for record in records:
            if record.seq <= inherited:
                continue
            if record.entry.type == SESSION_POSITION_TYPE:
                pinned, order = record.entry.get("pinned"), record.entry.get("sort_order")
            if record.entry.type == SESSION_PROJECT_SET_TYPE:
                has_explicit = True
                raw_pid = record.entry.get("project_id")
                project_id = raw_pid if isinstance(raw_pid, str) else None
        db.execute("UPDATE sessions SET pinned = ?, sort_order = ? WHERE id = ?", (pinned, order, sid))
        if has_explicit:
            project_id = self._validated_explicit_project_id(
                project_id, context=f"rebuild {sid}",
            )
            self.set_explicit_in_tx(db, sid, project_id)
        else:
            db.execute("DELETE FROM session_projects WHERE session = ?", (sid,))

    def annotate(self, rows):
        """Attach the project and, for pinned sessions, a separate shortcut rank."""
        if not rows:
            return
        live, removing, ranks = store.read_sidebar(self.projects_path())
        explicit_map = self._explicit_rows_for([row["id"] for row in rows]) if live else {}
        for row in rows:
            sid = row["id"]
            if row.get("pinned"):
                row["pin_order"] = ranks.get(sid) or replies.creation_order(row)
            if not live:
                row["project_id"] = None
                continue
            explicit = explicit_map.get(sid)
            if explicit is not None and explicit["explicit"]:
                pid = explicit["project_id"]
                row["project_id"] = pid if pid in live else None
            else:
                row["project_id"] = store.resolve_project_for_path(
                    row.get("workspace"), live, removing=removing,
                )

    def session_built(self, sid, session):
        """Wire a live project-grant reader into the session's tool context."""
        session.tool_context["project_grants"] = SessionProjectGrants(self, sid)

    def _sessions_matching(self, projects_map, target_project_id=None, *, removing=None):
        """Return `{sid: resolved_project_id}` across all sessions under `projects_map`."""
        all_sessions = self.runtime.store.sessions()
        explicit_map = self._explicit_rows_for([row["id"] for row in all_sessions])
        resolved = {}
        for row in all_sessions:
            sid = row["id"]
            explicit = explicit_map.get(sid)
            if explicit is not None and explicit["explicit"]:
                pid = explicit["project_id"]
                current = pid if pid in projects_map else None
            else:
                current = store.resolve_project_for_path(
                    row.get("workspace"), projects_map, removing=removing,
                )
            if target_project_id is None or current == target_project_id:
                resolved[sid] = current
        return resolved

    def list_projects_message(self, request):
        projects = [item.to_dict() for item in store.list_projects(self.projects_path())]
        return {"ok": True, "projects": projects}

    def add_project_message(self, request):
        root = request.get("root")
        name = request.get("name")
        if not isinstance(root, str):
            raise Refused("project/add needs a root folder string.")
        if name is not None and not isinstance(name, str):
            raise Refused("project/add name must be a string.")
        with self._set_lock:
            before, removing_before = store.read_projects_state(self.projects_path())
            before_map = self._sessions_matching(before, removing=removing_before)
            try:
                record = store.add_project(self.projects_path(), root, name=name)
            except ValueError as exc:
                raise Refused(str(exc)) from None
            after, removing_after = store.read_projects_state(self.projects_path())
            after_map = self._sessions_matching(after, removing=removing_after)
            affected = [sid for sid, pid in after_map.items() if before_map.get(sid) != pid]
            self.runtime.store.touch_sessions(affected)
        return {"ok": True, "project": record.to_dict()}

    def rename_project_message(self, request):
        project_id = request.get("project_id")
        name = request.get("name")
        if not isinstance(project_id, str):
            raise Refused("project/rename needs a project_id string.")
        if not isinstance(name, str):
            raise Refused("project/rename needs a name string.")
        try:
            record = store.rename_project(self.projects_path(), project_id, name)
        except KeyError:
            raise Refused(f"No project {project_id!r}.") from None
        except ValueError as exc:
            raise Refused(str(exc)) from None
        live, removing = store.read_projects_state(self.projects_path())
        affected = list(
            self._sessions_matching(live, target_project_id=project_id, removing=removing)
        )
        self.runtime.store.touch_sessions(affected)
        return {"ok": True, "project": record.to_dict()}

    def reorder_project_message(self, request):
        pid = request.get("project_id")
        if not isinstance(pid, str):
            raise Refused("Choose a project to reorder.")
        anchor, position = _destination(request, pid)
        with self._set_lock:
            try:
                store.reorder_project(self.projects_path(), pid, anchor, position)
            except ValueError as exc:
                raise Refused(str(exc)) from None
        return {"ok": True}

    def pin_message(self, request):
        sid, pinned = request.get("session"), request.get("pinned")
        if not isinstance(sid, str) or not isinstance(pinned, bool):
            raise Refused("Choose a session and whether to pin it.")
        with self._set_lock:
            row = self.runtime.store.session(sid)
            if not row or row["archived"]:
                raise Refused("Choose an active session.")
            if pinned != row["pinned"]:
                self._position(sid, pinned, row["sort_order"])
        return {"ok": True}

    def reorder_session_message(self, request):
        sid = request.get("session")
        anchor, position = _destination(request, sid)
        section = request.get("section", "tree")
        if section not in ("tree", "pinned"):
            raise Refused("Choose the tree or pinned section.")
        with self._set_lock:
            rows = {row["id"]: row for row in self.runtime.store.query(
                "SELECT id, created_at, parent, workspace, archived, pinned, sort_order FROM sessions"
            )}
            if not isinstance(sid, str) or sid not in rows or anchor not in rows:
                raise Refused("Both sessions must exist.")
            source, target = rows[sid], rows[anchor]
            if source["archived"] or target["archived"]:
                raise Refused("Choose two active sessions.")
            if section == "pinned":
                if not source["pinned"] or not target["pinned"]:
                    raise Refused("Choose two pinned sessions.")
                try:
                    _, _, ranks = store.read_sidebar(self.projects_path(), strict=True)
                    pins = {key: {**row, "sort_order": ranks.get(key)}
                            for key, row in rows.items() if row["pinned"]}
                    order = _rank_near(pins, sid, anchor, position)
                    store.order_pin(self.projects_path(), sid, order, pins)
                except ValueError as exc:
                    raise Refused(str(exc)) from None
                self.runtime.store.touch_sessions([sid])
                return {"ok": True}
            self.annotate([source, target])
            if any(source[field] != target[field] for field in ("project_id", "parent")):
                raise Refused("Reorder within the same project and parent.")
            order = _rank_near(rows, sid, anchor, position)
            self._position(sid, bool(source["pinned"]), order)
        return {"ok": True}

    def _position(self, sid, pinned, order):
        record = self.runtime.append_side_record(sid, make_position_entry(pinned, order))
        # A move before the first turn also wrote the session header at seq 1.
        self.runtime.store.write(lambda db: db.execute(
            "UPDATE sessions SET pinned = ?, sort_order = ?, "
            "log_seq = CASE WHEN state != 'running' AND (log_seq = ? - 1 OR (? = 2 AND log_seq = 0)) "
            "THEN ? ELSE log_seq END WHERE id = ?",
            (pinned, order, record.seq, record.seq, record.seq, sid),
        ))

    def _persist_session_project_locked(self, sid, project_id, *, expected_seq=None,
                                        startup_timeout_seconds=2.0, ignore_missing=False,
                                        before_commit=None):
        """With `self._set_lock` held: durably persist an explicit project assignment."""
        state = self.runtime.state(sid)
        deadline = time.monotonic() + startup_timeout_seconds
        while True:
            with state.lock:
                row = self.runtime.store.session(sid)
                if row is None:
                    if ignore_missing:
                        return None
                    raise Refused(f"no session {sid!r}")
                if state.blocked:
                    raise Refused("This session's log is blocked.")
                if expected_seq is not None:
                    if mismatch := self.runtime.check_expected_seq(sid, expected_seq):
                        return mismatch
                first_record = self.runtime.inspect_session_header(sid)
                has_header = first_record is not None
                if not has_header:
                    forked_from = row.get("forked_from")
                    has_fork_parent = (
                        bool(forked_from)
                        if not isinstance(forked_from, str)
                        else bool(forked_from.strip() and forked_from.strip() != "null")
                    )
                    if int(row.get("log_seq") or 0) > 0 or has_fork_parent:
                        raise Refused("This session's log header is missing.")
                if not has_header and state.runner is None:
                    # Idle unlogged session: persist binding in SQLite for Turn 1's header.
                    if before_commit is not None:
                        before_commit()
                    self.runtime.store.write(
                        lambda db: self.set_explicit_in_tx(db, sid, project_id)
                    )
                    harness = state.harness
                    if harness is not None and isinstance(
                        getattr(harness, "header_fields", None), dict
                    ):
                        header_row = dict(harness.header_fields.get("row") or {})
                        header_row["project_binding"] = {
                            "project_id": project_id, "explicit": True,
                        }
                        harness.header_fields = {
                            **harness.header_fields, "row": header_row,
                        }
                    return {"session": sid, "project_id": project_id}
                if has_header:
                    break
            if time.monotonic() >= deadline:
                raise Refused("session is starting its first turn; retry once open")
            time.sleep(0.01)
        entry = make_session_project_set_entry(project_id)
        record = self.runtime.append_side_record(
            sid, entry, expected_seq=expected_seq, before_append=before_commit,
        )
        if isinstance(record, dict) and record.get("status") == "seq_advanced":
            return record

        def persist(db):
            self.set_explicit_in_tx(db, sid, project_id)
            if record is not None:
                db.execute(
                    "UPDATE sessions SET log_seq = ? "
                    "WHERE id = ? AND log_seq = ? AND state != 'running'",
                    (record.seq, sid, record.seq - 1),
                )

        self.runtime.store.write(persist)
        return {"session": sid, "project_id": project_id}

    def _remove_project_locked(self, project_id):
        """With `self._set_lock` held: durably tombstone, pin implicit sessions, and finish removal."""
        path = self.projects_path()
        try:
            live, removing = store.read_projects_state(path, strict=True)
        except ValueError as exc:
            raise Refused(str(exc)) from None
        if project_id not in live and project_id not in removing:
            raise Refused(f"No project {project_id!r}.")
        # Record the tombstone and drop project grants FIRST so a crash or failure
        # mid-pinning can never activate an enclosing parent Project's grants.
        try:
            record = store.begin_remove_project(path, project_id)
        except KeyError:
            raise Refused(f"No project {project_id!r}.") from None
        except ValueError as exc:
            raise Refused(str(exc)) from None
        try:
            live_after, removing_after = store.read_projects_state(path, strict=True)
        except ValueError as exc:
            raise Refused(str(exc)) from None
        match_projects = {**live_after, project_id: record}
        other_removing = {
            pid: rec for pid, rec in removing_after.items() if pid != project_id
        }
        all_sessions = self.runtime.store.sessions()
        explicit_map = self._explicit_rows_for([row["id"] for row in all_sessions])
        implicit_matched = []
        affected = set()
        for row in all_sessions:
            sid = row["id"]
            explicit = explicit_map.get(sid)
            if explicit is not None and explicit["explicit"]:
                if explicit["project_id"] == project_id:
                    affected.add(sid)
            else:
                matched = store.resolve_project_for_path(
                    row.get("workspace"), match_projects, removing=other_removing,
                )
                if matched == project_id:
                    implicit_matched.append(sid)
                    affected.add(sid)
        # Pin every implicitly matched session to explicit Unassigned BEFORE deleting
        # the tombstone so removing a nested project never falls back to a parent project.
        for sid in sorted(implicit_matched):
            self._persist_session_project_locked(sid, None, ignore_missing=True)
        try:
            store.finish_remove_project(path, project_id)
        except ValueError as exc:
            raise Refused(str(exc)) from None

        def clear_and_touch(db):
            db.execute(
                "UPDATE session_projects SET project_id = NULL, explicit = 1 "
                "WHERE project_id = ?",
                (project_id,),
            )
            if affected:
                db.executemany(
                    "INSERT OR IGNORE INTO _touched_sessions (id) VALUES (?)",
                    [(sid,) for sid in sorted(affected)],
                )

        self.runtime.store.write(clear_and_touch)

    def remove_project_message(self, request):
        project_id = request.get("project_id")
        if not isinstance(project_id, str):
            raise Refused("project/remove needs a project_id string.")
        with self._set_lock:
            self._remove_project_locked(project_id)
        return {"ok": True, "removed": project_id}

    def set_session_project_message(self, request, *, claim=None):
        sid = request.get("session")
        if not isinstance(sid, str):
            raise Refused("session/project_set needs a session string.")
        if "project_id" not in request:
            raise Refused("session/project_set needs project_id (string or null).")
        project_id = request["project_id"]
        if project_id is not None and not isinstance(project_id, str):
            raise Refused("project_id must be a string or null.")
        expected_seq = request.get("expected_seq")
        if expected_seq is not None and (type(expected_seq) is not int or expected_seq < 0):
            raise Refused("expected_seq must be a nonnegative integer.")
        return {"ok": True, **self.set_session_project(
            sid, project_id, expected_seq=expected_seq, before_commit=claim,
        )}

    def set_session_project(self, sid, project_id, *, expected_seq=None,
                            startup_timeout_seconds=2.0, before_commit=None):
        """Persist explicit project assignment without writing a headerless seq-1 record."""
        if self.runtime.store.session(sid) is None:
            raise Refused(f"no session {sid!r}")
        with self._set_lock:
            if project_id is not None:
                self.require_project(project_id)
            return self._persist_session_project_locked(
                sid,
                project_id,
                expected_seq=expected_seq,
                startup_timeout_seconds=startup_timeout_seconds,
                before_commit=before_commit,
            )
