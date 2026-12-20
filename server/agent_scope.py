"""Agent contacts are directional. Lifecycle edges grant no timeline access."""

import json
from pathlib import Path

from server.services import Refused


def agent(sid):
    return f"agent:{sid}"


def ids(values, field):
    if values is None:
        return []
    if not isinstance(values, (list, tuple)) or any(
        not isinstance(v, str) or not v.strip() for v in values
    ):
        raise Refused(f"{field} must be a list of ids.")
    return list(dict.fromkeys(values))


def read_pins(row):
    pins = row.get("pins") if row else None
    if isinstance(pins, str):
        pins = json.loads(pins)
    return pins or {}


def visible(store, scope):
    """The human can see all agents. Each commissioner sees the agents it started."""
    if not scope:
        return set(store.session_ids())
    contacts = set()
    kind, _, sid = scope.partition(":")
    if kind == "agent":
        row = store.session(sid)
        if row is None:
            return set()
        contacts.add(sid)
        contacts.update(read_pins(row).get("agent", {}).get("contacts", []))
    contacts.update(row["id"] for row in store.query(
        "SELECT id FROM sessions WHERE json_extract(pins, '$.agent.owner') = ?", scope,
    ))
    return contacts


# Lifecycle ids for control and human inspection. Forks start independent trees.
BRANCH = """
    WITH RECURSIVE family(id) AS (
        SELECT id FROM sessions WHERE id=?
        UNION SELECT s.id FROM sessions s JOIN family f ON f.id=s.parent
        WHERE s.started_by='zero'
    )
"""


def branch(db, sid):
    return [row[0] for row in db.execute(BRANCH + "SELECT id FROM family", (sid,))]


def require(store, scope, targets):
    if not targets:
        return
    allowed = visible(store, scope)
    for sid in targets:
        if sid not in allowed:
            raise Refused(f"Agent {sid!r} is outside the available contacts.")


def commission(store, scope, contacts=None):
    contacts = ids(contacts, "contacts")
    require(store, scope, contacts)
    return {"owner": scope, "contacts": contacts}


def fork_source(store, scope, context):
    if context == "fresh":
        return None, None
    if not isinstance(context, dict) or set(context) - {"fork_from", "fork_seq"}:
        raise Refused('context is "fresh" or an object with fork_from and optional fork_seq.')
    sid, seq = context.get("fork_from"), context.get("fork_seq")
    if not isinstance(sid, str) or not sid:
        raise Refused("fork_from must name an agent or session.")
    if seq is not None and (type(seq) is not int or seq < 1):
        raise Refused("fork_seq must be a positive integer.")
    require(store, scope, [sid])
    return sid, seq


def resolve_place(place, workspace, *, allowed_roots=None):
    """Return the base directory and optional managed checkout request."""
    if not isinstance(place, str) or not place.strip():
        raise Refused("place needs a directory, inherit, worktree or worktree:<branch>.")
    worktree = None
    if place == "worktree":
        worktree = True
    elif place.startswith("worktree:"):
        worktree = place.partition(":")[2]
        if not worktree.strip():
            raise Refused("A named worktree needs a branch.")
    path = workspace if place == "inherit" or worktree else place
    if not path or not Path(path).is_absolute():
        raise Refused("The agent needs an absolute working directory.")
    root = Path(path).resolve()
    if root == root.parent or not root.is_dir():
        raise Refused("The agent needs an existing directory below the filesystem root.")
    if allowed_roots is not None and not any(
        root.is_relative_to(Path(bound).resolve()) for bound in allowed_roots
    ):
        raise Refused("The agent's place is outside the available checkouts.")
    return str(root), worktree


def translate_bounds(pins, previous, current):
    """Map relative directories into a new checkout without widening the original scope."""
    if previous == current or not pins:
        return pins
    result = dict(pins)
    base, checkout = Path(previous).resolve(), Path(current).resolve()
    if (allowed := result.get("writable_paths")) is not None:
        translated = []
        for item in allowed:
            path = Path(item).resolve()
            if not path.is_relative_to(base):
                raise Refused("A writable directory cannot be mapped into the checkout.")
            destination = (checkout / path.relative_to(base)).resolve()
            if not destination.is_relative_to(checkout) or not destination.is_dir():
                raise Refused("A writable directory is missing or outside the checkout.")
            translated.append(str(destination))
        result["writable_paths"] = translated
    if "workspace" in result:
        result["workspace"] = str(checkout)
    if result.get("ceiling"):
        result["ceiling"] = translate_bounds(result["ceiling"], previous, current)
    return result


def dedicated_workspace(home, sid):
    """Reserve an unbound agent's private working folder."""
    base = Path(home) / "workspaces"
    base.mkdir(exist_ok=True, mode=0o700)
    if base.is_symlink() or base.resolve().parent != Path(home).resolve():
        raise Refused("The agent workspace root must be a real directory in the home.")
    path = base / sid
    path.mkdir(mode=0o700)
    return path


def inherited_pins(pins, parent, workspace, *, new_worktree):
    """Carry authority through a fork, leaving the new agent's identity to its starter."""
    base = dict(pins)
    for key in ("agent", "frame"):
        base.pop(key, None)
    if new_worktree:
        base.pop("managed_worktree", None)
        base.pop("managed_worktree_shared", None)
        if parent:
            base = translate_bounds(base, parent["workspace"], workspace)
    return base
