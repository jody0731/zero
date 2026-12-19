"""Durable storage (`ZERO_HOME/projects.json`) and path resolution for Projects."""

import json
import os
import re
import secrets
import subprocess
import sys
import time
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

import paths

FILE_FORMAT = 1


@dataclass(frozen=True, slots=True)
class ProjectRecord:
    """One registered Project bound to a single canonical non-root directory."""

    project_id: str
    name: str
    root: str
    created_at: float
    sort_order: int

    def to_dict(self):
        return {
            "project_id": self.project_id,
            "name": self.name,
            "root": self.root,
            "created_at": self.created_at,
            "sort_order": self.sort_order,
        }


def _empty_document():
    return {
        paths.FILE_FORMAT_KEY: FILE_FORMAT,
        "projects": {},
        "project_grants": {},
        "removing_projects": {},
    }


def _report_note(message, notes):
    if notes is not None:
        notes.append(message)
    else:
        print(f"ZERO: {message}", file=sys.stderr, flush=True)


def _read_document(path, notes=None, *, strict=False):
    """Read `projects.json` preserving unknown keys; missing files return empty state.

    When `strict=True`, unreadable, corrupt, or invalid documents raise `ValueError`
    so mutators refuse instead of overwriting an existing registry.
    """
    path = Path(path)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return _empty_document()
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        if strict:
            raise ValueError(f"{path} could not be read: {exc}") from None
        _report_note(f"{path} could not be read, so no projects are loaded: {exc}", notes)
        return _empty_document()
    if not isinstance(raw, dict):
        if strict:
            raise ValueError(f"{path} is not a JSON object.")
        _report_note(f"{path} is not a JSON object, so no projects are loaded.", notes)
        return _empty_document()
    found = raw.get(paths.FILE_FORMAT_KEY, FILE_FORMAT)
    if isinstance(found, int) and found > FILE_FORMAT:
        _report_note(paths.newer_note(path, found, FILE_FORMAT), notes)
    data = dict(raw)
    data[paths.FILE_FORMAT_KEY] = (
        found if isinstance(found, int) and found > FILE_FORMAT else FILE_FORMAT
    )
    if "projects" in data and not isinstance(data["projects"], dict):
        if strict:
            raise ValueError(f"{path} has an invalid 'projects' map.")
        data["projects"] = {}
    elif "projects" not in data:
        data["projects"] = {}
    if strict:
        for pid, item in data["projects"].items():
            if _parse_project(pid, item) is None:
                raise ValueError(f"{path} has an invalid 'projects' entry for {pid!r}.")
    if "project_grants" in data and not isinstance(data["project_grants"], dict):
        if strict:
            raise ValueError(f"{path} has an invalid 'project_grants' map.")
        data["project_grants"] = {}
    elif "project_grants" not in data:
        data["project_grants"] = {}
    if strict:
        for pid, raw_grants in data["project_grants"].items():
            if not isinstance(raw_grants, list):
                raise ValueError(f"{path} has an invalid 'project_grants' list for {pid!r}.")
    if "removing_projects" in data and not isinstance(data["removing_projects"], dict):
        if strict:
            raise ValueError(f"{path} has an invalid 'removing_projects' map.")
        data["removing_projects"] = {}
    elif "removing_projects" not in data:
        data["removing_projects"] = {}
    if strict:
        for pid, item in data["removing_projects"].items():
            if _parse_project(pid, item) is None:
                raise ValueError(f"{path} has an invalid 'removing_projects' entry for {pid!r}.")
    ranks = data.get("pin_order", {})
    if not isinstance(ranks, dict) or any(
        not isinstance(rank, str) or not re.fullmatch(r"[0-9a-f]*[1-9a-f]", rank)
        for rank in ranks.values()
    ) or len(set(ranks.values())) != len(ranks):
        if strict:
            raise ValueError(f"{path} has an invalid 'pin_order' map.")
        _report_note(f"{path} has an invalid shortcut order. Showing pins by creation time.", notes)
        data.pop("pin_order")
    return data


def _write_document(path, data):
    encoded = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    paths.write_whole(path, encoded, mode=0o600, force_mode=True)


def _parse_project(project_id, item):
    if not isinstance(item, dict):
        return None
    pid = item.get("project_id") or project_id
    name = item.get("name")
    root = item.get("root")
    created_at = item.get("created_at")
    order = item.get("sort_order")
    if (
        not isinstance(pid, str) or not pid
        or not isinstance(name, str) or not name.strip()
        or not isinstance(root, str) or not root
        or type(order) is not int or order < 0
        or not isinstance(created_at, (int, float)) or isinstance(created_at, bool)
    ):
        return None
    return ProjectRecord(
        project_id=pid,
        name=name,
        root=root,
        created_at=float(created_at),
        sort_order=order,
    )


def _projects_from_mapping(mapping):
    found = {}
    for key, item in mapping.items():
        record = _parse_project(key, item)
        if record is not None:
            found[record.project_id] = record
    return found


def _projects_from_document(data):
    return _projects_from_mapping(data["projects"])


def read_projects(path, notes=None, *, strict=False):
    """Return `{project_id: ProjectRecord}` from `projects.json`."""
    data = _read_document(path, notes=notes, strict=strict)
    return _projects_from_document(data)


def read_removing_projects(path, notes=None, *, strict=False):
    """Return `{project_id: ProjectRecord}` currently recorded in `removing_projects`."""
    data = _read_document(path, notes=notes, strict=strict)
    return _projects_from_mapping(data["removing_projects"])


def read_projects_state(path, notes=None, *, strict=False):
    """Return `(live_projects, removing_projects)` from a single read of `projects.json`."""
    live, removing, _ = read_sidebar(path, notes, strict=strict)
    return live, removing


def read_sidebar(path, notes=None, *, strict=False):
    """Read projects and the independent order of manually moved shortcuts together."""
    data = _read_document(path, notes=notes, strict=strict)
    return (
        _projects_from_mapping(data["projects"]),
        _projects_from_mapping(data["removing_projects"]),
        data.get("pin_order", {}),
    )


def list_projects(path, notes=None):
    """Return all registered projects in their saved sidebar order."""
    records = list(read_projects(path, notes=notes).values())
    records.sort(key=lambda item: (item.sort_order, item.project_id))
    return records


def canonical_project_root(root):
    """Validate and return the canonical realpath for a Project root folder."""
    if not isinstance(root, str) or not root.strip():
        raise ValueError("A project root must be an absolute directory path.")
    candidate = Path(root)
    if not candidate.is_absolute():
        raise ValueError(f"A project root must be an absolute directory path, not {root!r}.")
    if not candidate.is_dir():
        raise ValueError(f"Project folder does not exist: {root}")
    canonical = os.path.realpath(candidate)
    if Path(canonical) == Path(canonical).parent:
        raise ValueError(f"A project root cannot be the filesystem root {canonical!r}.")
    return canonical


def add_project(path, root, name=None):
    """Register a new Project atomically in `projects.json` (mode 0600)."""
    canonical = canonical_project_root(root)
    if name is None:
        display_name = Path(canonical).name
    else:
        if not isinstance(name, str) or not name.strip():
            raise ValueError("A project name must be a nonempty string.")
        display_name = name.strip()
    path = Path(path)
    with paths.changing(path):
        data = _read_document(path, strict=True)
        existing = {}
        for key, item in data["projects"].items():
            record = _parse_project(key, item)
            if record is not None:
                existing[record.project_id] = record
                if os.path.realpath(record.root) == canonical:
                    raise ValueError(f"A project already exists for {canonical}.")
        removing = _projects_from_mapping(data["removing_projects"])
        for record in removing.values():
            if os.path.realpath(record.root) == canonical:
                raise ValueError(f"A project for {canonical} is currently being removed.")
        project_id = f"proj_{secrets.token_hex(6)}"
        while project_id in existing or project_id in removing:
            project_id = f"proj_{secrets.token_hex(6)}"
        record = ProjectRecord(
            project_id=project_id,
            name=display_name,
            root=canonical,
            created_at=time.time(),
            sort_order=max((item.sort_order for item in existing.values()), default=-1) + 1,
        )
        projects_map = dict(data["projects"])
        projects_map[project_id] = record.to_dict()
        data["projects"] = projects_map
        _write_document(path, data)
    return record


def order_pin(path, session, rank, pinned):
    """The session logs own membership. This map only remembers placement."""
    with paths.changing(path):
        data = _read_document(path, strict=True)
        ranks = data.get("pin_order", {})
        ranks[session] = rank
        data["pin_order"] = {sid: rank for sid, rank in ranks.items() if sid in pinned}
        _write_document(path, data)


def reorder_project(path, project_id, anchor, position):
    """Write the complete project order in one atomic document replacement."""
    with paths.changing(path):
        data = _read_document(path, strict=True)
        projects = _projects_from_document(data)
        if project_id not in projects or anchor not in projects:
            raise ValueError("Both projects must still exist.")
        order = sorted(projects, key=lambda key: (projects[key].sort_order, key))
        order.remove(project_id)
        order.insert(order.index(anchor) + (position == "after"), project_id)
        for index, key in enumerate(order):
            data["projects"][key]["sort_order"] = index
        _write_document(path, data)


def rename_project(path, project_id, name):
    """Rename a registered Project atomically in `projects.json`."""
    if not isinstance(project_id, str) or not project_id:
        raise ValueError("project_id must be a nonempty string.")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("A project name must be a nonempty string.")
    clean_name = name.strip()
    path = Path(path)
    with paths.changing(path):
        data = _read_document(path, strict=True)
        item = data["projects"].get(project_id)
        record = _parse_project(project_id, item)
        if record is None:
            raise KeyError(project_id)
        updated = replace(record, name=clean_name)
        projects_map = dict(data["projects"])
        projects_map[project_id] = updated.to_dict()
        data["projects"] = projects_map
        _write_document(path, data)
    return updated


def begin_remove_project(path, project_id):
    """Atomically move `project_id` into `removing_projects` and delete its grants.

    Idempotent when `project_id` is already in `removing_projects` so an interrupted
    removal can be resumed cleanly.
    """
    if not isinstance(project_id, str) or not project_id:
        raise ValueError("project_id must be a nonempty string.")
    path = Path(path)
    with paths.changing(path):
        data = _read_document(path, strict=True)
        live_record = _parse_project(project_id, data["projects"].get(project_id))
        removing_record = _parse_project(
            project_id, data["removing_projects"].get(project_id),
        )
        record = live_record or removing_record
        if record is None:
            raise KeyError(project_id)
        projects_map = dict(data["projects"])
        projects_map.pop(project_id, None)
        removing_map = dict(data["removing_projects"])
        removing_map[project_id] = record.to_dict()
        grants_map = dict(data["project_grants"])
        grants_map.pop(project_id, None)
        data["projects"] = projects_map
        data["removing_projects"] = removing_map
        data["project_grants"] = grants_map
        _write_document(path, data)
    return record


def finish_remove_project(path, project_id):
    """Atomically remove `project_id` from `removing_projects` and any residual maps."""
    if not isinstance(project_id, str) or not project_id:
        raise ValueError("project_id must be a nonempty string.")
    path = Path(path)
    with paths.changing(path):
        data = _read_document(path, strict=True)
        removing_record = _parse_project(
            project_id, data["removing_projects"].get(project_id),
        )
        live_record = _parse_project(project_id, data["projects"].get(project_id))
        record = removing_record or live_record
        projects_map = dict(data["projects"])
        projects_map.pop(project_id, None)
        removing_map = dict(data["removing_projects"])
        removing_map.pop(project_id, None)
        grants_map = dict(data["project_grants"])
        grants_map.pop(project_id, None)
        data["projects"] = projects_map
        data["removing_projects"] = removing_map
        data["project_grants"] = grants_map
        _write_document(path, data)
    return record


def remove_project(path, project_id):
    """Atomically remove a Project and all of its project grants from `projects.json`."""
    if not isinstance(project_id, str) or not project_id:
        raise ValueError("project_id must be a nonempty string.")
    path = Path(path)
    with paths.changing(path):
        data = _read_document(path, strict=True)
        item = data["projects"].get(project_id)
        record = _parse_project(project_id, item)
        if record is None:
            raise KeyError(project_id)
        projects_map = dict(data["projects"])
        projects_map.pop(project_id, None)
        removing_map = dict(data["removing_projects"])
        removing_map.pop(project_id, None)
        grants_map = dict(data["project_grants"])
        grants_map.pop(project_id, None)
        data["projects"] = projects_map
        data["removing_projects"] = removing_map
        data["project_grants"] = grants_map
        _write_document(path, data)
    return record


def read_project_grants(path, project_id, notes=None):
    """Return live user grants for `project_id`, or `[]` if missing/removed."""
    if not isinstance(project_id, str) or not project_id:
        return []
    data = _read_document(path, notes=notes)
    if _parse_project(project_id, data["projects"].get(project_id)) is None:
        return []
    raw_items = data["project_grants"].get(project_id)
    if not isinstance(raw_items, list):
        return []
    found = []
    for entry in raw_items:
        if not isinstance(entry, dict) or entry.get("by") == "judge":
            continue
        grant = entry.get("grant")
        if not isinstance(grant, dict) or not isinstance(grant.get("tool"), str):
            continue
        found.append({
            "id": str(entry.get("id", "")),
            "by": "user",
            "scope": "project",
            "project_id": project_id,
            "grant": dict(grant),
            "time": entry.get("time"),
        })
    return found


def save_project_grant(path, project_id, grant, *, session=None, check=None):
    """Save a user grant under `project_id` iff that project still exists and `check` passes."""
    if not isinstance(project_id, str) or not project_id:
        return None
    if not isinstance(grant, dict) or not isinstance(grant.get("tool"), str):
        raise ValueError("A project grant requires a tool name.")
    path = Path(path)
    with paths.changing(path):
        data = _read_document(path, strict=True)
        if _parse_project(project_id, data["projects"].get(project_id)) is None:
            return None
        if check is not None and not check(_projects_from_document(data)):
            return None
        grant_id = f"pg-{secrets.token_hex(3)}"
        record = {
            "id": grant_id,
            "by": "user",
            "scope": "project",
            "project_id": project_id,
            "grant": dict(grant),
            "time": datetime.now().astimezone().isoformat(),
        }
        if session is not None:
            record["session"] = session
        grants_map = dict(data["project_grants"])
        raw_items = grants_map.get(project_id)
        if raw_items is not None and not isinstance(raw_items, list):
            raise ValueError(f"{path} has an invalid 'project_grants' list for {project_id!r}.")
        existing = list(raw_items) if raw_items is not None else []
        existing.append(record)
        grants_map[project_id] = existing
        data["project_grants"] = grants_map
        _write_document(path, data)
    return grant_id


def forget_project_grant(path, project_id, grant_id):
    """Remove `grant_id` from `project_id`'s grants; return whether it existed."""
    if not isinstance(project_id, str) or not project_id:
        return False
    path = Path(path)
    if not path.exists():
        return False
    with paths.changing(path):
        data = _read_document(path, strict=True)
        raw_items = data["project_grants"].get(project_id)
        if raw_items is None:
            return False
        if not isinstance(raw_items, list):
            raise ValueError(f"{path} has an invalid 'project_grants' list for {project_id!r}.")
        kept = [
            entry for entry in raw_items
            if not (isinstance(entry, dict) and str(entry.get("id", "")) == grant_id)
        ]
        if len(kept) == len(raw_items):
            return False
        grants_map = dict(data["project_grants"])
        if kept:
            grants_map[project_id] = kept
        else:
            grants_map.pop(project_id, None)
        data["project_grants"] = grants_map
        _write_document(path, data)
    return True


def _has_git_ancestor(folder):
    """Fast filesystem check: whether `folder` or any ancestor has a `.git` entry."""
    current = Path(os.fsdecode(folder))
    for candidate in (current, *current.parents):
        if (candidate / ".git").exists():
            return True
    return False


def _strip_single_newline(raw):
    if raw.endswith(b"\r\n"):
        return raw[:-2]
    if raw.endswith(b"\n"):
        return raw[:-1]
    return raw


def _git_rev_parse_path(folder, flag):
    try:
        proc = subprocess.run(
            ["git", "-C", os.fsencode(folder), "rev-parse", "--path-format=absolute", flag],
            capture_output=True,
            text=False,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    raw = _strip_single_newline(proc.stdout)
    if not raw:
        return None
    return Path(os.path.realpath(os.fsdecode(raw)))


def _git_worktree_info(folder):
    """Return `(common_dir, toplevel)` as canonical Paths, or None if not a Git worktree."""
    folder = Path(os.fsdecode(folder))
    if not folder.is_dir():
        return None
    common_dir = _git_rev_parse_path(folder, "--git-common-dir")
    if common_dir is None:
        return None
    toplevel = _git_rev_parse_path(folder, "--show-toplevel")
    if toplevel is None:
        return None
    return common_dir, toplevel


def _git_registered_worktrees(folder):
    """Return canonical Paths of non-bare, non-prunable worktrees registered with `folder`'s repo."""
    folder = Path(os.fsdecode(folder))
    if not folder.is_dir():
        return frozenset()
    try:
        proc = subprocess.run(
            ["git", "-C", os.fsencode(folder), "worktree", "list", "--porcelain", "-z"],
            capture_output=True,
            text=False,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return frozenset()
    if proc.returncode != 0:
        return frozenset()
    registered = set()
    current_path = None
    is_bare = False
    is_prunable = False

    def flush():
        if current_path is not None and not is_bare and not is_prunable:
            registered.add(Path(os.path.realpath(os.fsdecode(current_path))))

    for entry in proc.stdout.split(b"\x00"):
        if entry == b"":
            flush()
            current_path = None
            is_bare = False
            is_prunable = False
            continue
        if entry.startswith(b"worktree "):
            flush()
            current_path = entry[len(b"worktree "):]
            is_bare = False
            is_prunable = False
        elif entry == b"bare":
            is_bare = True
        elif entry == b"prunable" or entry.startswith(b"prunable "):
            is_prunable = True
    flush()
    return frozenset(registered)


def resolve_project_for_path(candidate_path, projects, *, removing=None):
    """Resolve `candidate_path` to a `project_id` or `None` (`Unassigned`).

    Step 1: deepest canonical root containment (including any `removing` tombstones;
    if the deepest match is being removed, return `None` so sessions never fall back
    to an enclosing parent Project).
    Step 2: genuine linked Git worktree match (same git common-dir, different
    toplevel, candidate toplevel registered in the trusted repository's worktree
    list, and candidate sits at or inside `toplevel(S) / rel(P.root, toplevel(P.root))`).
    Step 3: None (never auto-creates a Project).
    """
    if not candidate_path:
        return None
    live_records = list(projects.values()) if isinstance(projects, dict) else list(projects or ())
    removing_records = (
        list(removing.values()) if isinstance(removing, dict) else list(removing or ())
    )
    if not live_records and not removing_records:
        return None
    removing_ids = {project.project_id for project in removing_records}
    records_by_id = {project.project_id: project for project in live_records}
    for project in removing_records:
        records_by_id[project.project_id] = project
    records = list(records_by_id.values())
    cand = Path(os.path.realpath(os.fsdecode(candidate_path)))

    # Step 1: deepest canonical root containment.
    best_direct = None
    for project in records:
        proot = Path(os.path.realpath(os.fsdecode(project.root)))
        if cand == proot or cand.is_relative_to(proot):
            rank = (len(proot.parts), len(str(proot)), project.project_id)
            if best_direct is None or rank > best_direct[0]:
                best_direct = (rank, project.project_id)
    if best_direct is not None:
        return None if best_direct[1] in removing_ids else best_direct[1]

    # Step 2: genuine linked Git worktree match only when an ancestor has `.git`.
    if not _has_git_ancestor(cand):
        return None
    cand_git = _git_worktree_info(cand)
    if cand_git is None:
        return None
    cand_common, cand_top = cand_git

    best_worktree = None
    registered_by_common = {}
    for project in records:
        proot = Path(os.path.realpath(os.fsdecode(project.root)))
        if not _has_git_ancestor(proot):
            continue
        proj_git = _git_worktree_info(proot)
        if proj_git is None:
            continue
        proj_common, proj_top = proj_git
        if cand_common != proj_common or cand_top == proj_top:
            continue
        if not proot.is_relative_to(proj_top):
            continue
        registered = registered_by_common.get(proj_common)
        if registered is None:
            registered = _git_registered_worktrees(proot)
            registered_by_common[proj_common] = registered
        if cand_top not in registered:
            continue
        rel = proot.relative_to(proj_top)
        mapped_root = cand_top if rel == Path(".") else cand_top / rel
        if cand == mapped_root or cand.is_relative_to(mapped_root):
            rank = (len(mapped_root.parts), len(str(mapped_root)), project.project_id)
            if best_worktree is None or rank > best_worktree[0]:
                best_worktree = (rank, project.project_id)
    if best_worktree is not None:
        return None if best_worktree[1] in removing_ids else best_worktree[1]

    return None
