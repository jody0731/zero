"""The session list as a face shows it: who needs you, the groups by project
or folder, nested session trees, each row's state and mark, which session a
bare `zero` opens."""

import os
import time
from pathlib import Path, PureWindowsPath


def is_waiting(row):
    """Whether a session row is waiting for human approval or input."""
    return bool(row.get("ask") is not None or row.get("state") == "waiting")


def sort_key(row):
    """The server's order, independent of attention state and ongoing activity."""
    return row.get("sort_order", ""), row.get("created_at", 0)


def pinned_sessions(rows):
    """Pinned shortcuts are a flat view across projects and depths."""
    return sorted((row for row in rows if row.get("pinned") and not row.get("archived")),
                  key=lambda row: (row.get("pin_order", ""), row.get("created_at", 0)), reverse=True)


def _should_accept_row(existing, incoming):
    """Enforce monotonic summary_revision on incremental session upserts."""
    if existing is None:
        return True
    old_rev = existing.get("summary_revision")
    new_rev = incoming.get("summary_revision")
    if isinstance(old_rev, int) and isinstance(new_rev, int) and new_rev < old_rev:
        return False
    return True


def apply_list_event(by_id, event):
    """Apply a `session/list` watch event (`sessions`, `upsert`, `remove`) to
    `by_id` in place and return rows in server order, or None if `event`
    carried no list update (or only stale lower-revision upserts)."""
    changed = False
    if "sessions" in event:
        by_id.clear()
        for row in event["sessions"]:
            by_id[row["id"]] = row
        changed = True
    elif "upsert" in event or "remove" in event:
        for sid in event.get("remove") or ():
            if by_id.pop(sid, None) is not None:
                changed = True
        for row in event.get("upsert") or ():
            if _should_accept_row(by_id.get(row["id"]), row):
                by_id[row["id"]] = row
                changed = True
    else:
        return None
    if not changed:
        return None
    return sorted(by_id.values(), key=sort_key, reverse=True)


def via_badges(row):
    """Return attribution badges (`via <workscheme>`, `via <caller>`) for a row."""
    badges = []
    workscheme = row.get("workscheme")
    commissioned = row.get("commissioned_by")
    if isinstance(workscheme, dict) and workscheme.get("name"):
        status = workscheme.get("status")
        suffix = f" ({status})" if status else ""
        badges.append(f"Python run · {workscheme['name']}{suffix}")
    elif isinstance(commissioned, dict) and commissioned.get("kind") == "workscheme":
        label = commissioned.get("label") or commissioned.get("id") or "orchestration"
        badges.append(f"via {label}")
    if (isinstance(commissioned, dict) and commissioned.get("kind") == "caller"
            and (not row.get("parent") or commissioned.get("id") != row["parent"])):
        label = commissioned.get("label") or commissioned.get("id") or "caller"
        badges.append(f"via {label}")
    return badges


def needs_you(sessions, current=None):
    """The other sessions that need the user, in Alt+↓'s order: open asks
    first, the oldest first; then news (a turn ended since they last
    looked), the oldest first. Archived sessions don't count."""
    asks, news = [], []
    for row in sessions:
        if row["id"] == current or row.get("archived"):
            continue
        if row.get("ask") is not None:
            asks.append(row)
        elif row.get("unseen"):
            news.append(row)
    asks.sort(key=lambda row: row["ask"]["created_at"])
    news.sort(key=lambda row: row["updated_at"])
    return asks + news


def _matches_filter(row, typed, project_names=None):
    if not typed:
        return True
    haystacks = [
        row.get("title") or "",
        row.get("workspace") or "",
        *via_badges(row),
    ]
    pid = row.get("project_id")
    if project_names and pid in project_names:
        haystacks.append(project_names[pid])
    return any(typed in text.lower() for text in haystacks)


def nested_rows(rows, *, pre_sorted=False):
    """Order rows into a nested parent -> child tree as `(row, depth)` pairs."""
    if not rows:
        return []
    if not any(row.get("parent") for row in rows):
        ordered_rows = rows if pre_sorted else sorted(rows, key=sort_key, reverse=True)
        return [(row, 0) for row in ordered_rows]
    ids = {row["id"] for row in rows}
    children = {}
    for row in rows:
        parent = row.get("parent")
        if parent and parent in ids and parent != row["id"]:
            children.setdefault(parent, []).append(row)
    for kids in children.values():
        kids.sort(key=sort_key, reverse=True)
    tops = [
        row for row in rows
        if not row.get("parent") or row.get("parent") not in ids or row.get("parent") == row["id"]
    ]
    tops.sort(key=sort_key, reverse=True)
    ordered = []
    seen = set()

    # Use a stack even for very deep imported trees. Visit an unrooted
    # cycle once as a separate branch so a broken link cannot hide a session.
    for top in (*tops, *rows):
        if top["id"] in seen:
            continue
        pending = [(top, 0)]
        while pending:
            node, depth = pending.pop()
            sid = node["id"]
            if sid in seen:
                continue
            seen.add(sid)
            ordered.append((node, depth))
            pending.extend((kid, depth + 1) for kid in reversed(children.get(sid, ())))
    return ordered


def agent_tree(sessions, session):
    """The selected agent's lifecycle tree, including its workscheme peers."""
    rows = {row["id"]: row for row in sessions}
    if session not in rows:
        return []
    children = {}
    parents = {sid: row["parent"] for sid, row in rows.items()
               if row.get("started_by") == "zero" and row.get("parent") in rows}
    for sid, parent in parents.items():
        children.setdefault(parent, []).append(sid)
    ancestors = set()
    root = session
    while root in parents and root not in ancestors:
        ancestors.add(root)
        root = parents[root]
    # Keep the path to the current session. Show archived branches when
    # visiting the archive, while the active tree stays focused on live work.
    pending = [(root, 0)]
    seen = set()
    result = []
    while pending:
        sid, depth = pending.pop()
        if sid in seen:
            continue
        seen.add(sid)
        result.append((rows[sid], depth))
        ordered = sorted(children.get(sid, ()), key=lambda key: sort_key(rows[key]), reverse=True)
        pending.extend((child, depth + 1) for child in reversed(ordered)
                       if child in ancestors or not rows[child].get("archived") or rows[session].get("archived"))
    return result


def session_title(row):
    title = row["title"]
    run = row.get("workscheme")
    if run and title == f"Orchestration · {run['name']}":
        if run["scope"] == "inline":
            return "Inline run · " + time.strftime("%H:%M", time.localtime(row["created_at"]))
        return run["name"]
    return title


def scope_name(scope):
    return {"user": "Global", "project": "Project", "builtin": "Built-in", "inline": "Inline"}.get(scope, scope)


def agent_kind(row):
    if row.get("workscheme"):
        return "Python run"
    if row.get("started_by") == "zero":
        return "Subagent"
    return "Agent"


def project_groups(sessions, projects, typed=""):
    """Keep parent/child nesting within each project's saved order."""
    typed = typed.strip().lower()
    if typed:
        project_names = {proj["project_id"]: proj["name"] for proj in projects}
        rows = [row for row in sessions if _matches_filter(row, typed, project_names)]
    else:
        rows = sessions

    by_project = {proj["project_id"]: [] for proj in projects}
    unassigned_rows = []
    for row in rows:
        pid = row.get("project_id")
        if pid in by_project:
            by_project[pid].append(row)
        else:
            unassigned_rows.append(row)

    sections = []
    for proj in projects:
        proj_rows = by_project[proj["project_id"]]
        if (
            typed
            and not proj_rows
            and typed not in proj["name"].lower()
            and typed not in proj["root"].lower()
        ):
            continue
        sections.append((proj, nested_rows(proj_rows)))
    if unassigned_rows or not sections:
        sections.append((None, nested_rows(unassigned_rows)))

    return sections


def workspace_root(folder=None):
    """Keep the drive or UNC share of a Windows workspace."""
    path = folder or Path.cwd()
    windows = PureWindowsPath(path)
    return windows.anchor if windows.drive else Path(path).anchor


def session_to_open(cwd, last, sessions):
    """Which session a bare `zero` opens: at a volume root, the last one
    the user worked in, else the list; anywhere else, the latest session
    whose workspace is exactly that folder, else a new one made on the first
    message. Returns (session id or None, whether to show the list)."""
    live = [row for row in sessions if not row.get("archived")]
    if str(cwd) == workspace_root(cwd):
        if last is not None and any(row["id"] == last for row in live):
            return last, False
        return None, bool(live)
    here = [row for row in live if row["workspace"] == cwd]
    if not here:
        return None, False
    return max(here, key=lambda row: row["updated_at"])["id"], False


def tilde_path(path, home=None):
    """A folder as the user would write it: ~ for their home."""
    home = home or os.path.expanduser("~")
    kind = PureWindowsPath if PureWindowsPath(home).drive else Path
    value = kind(path)
    if value == kind(home):
        return "~"
    if value.is_relative_to(kind(home)):
        return str(kind("~") / value.relative_to(kind(home)))
    return path


def short_path(path, width=28, home=None):
    """A folder short enough for a line: ~ for home, then its end kept."""
    text = tilde_path(path, home)
    if len(text) <= width:
        return text
    return "…" + text[-(width - 1):]


def ago(seconds):
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds} s"
    if seconds < 3600:
        return f"{seconds // 60} min"
    if seconds < 86400 * 2:
        return f"{seconds // 3600} h"
    return f"{seconds // 86400} days"


def row_state(row, now=None):
    """A list row's state and how long: 'waiting 12 min', 'running 40 s'."""
    now = time.time() if now is None else now
    if row.get("ask") is not None:
        return f"waiting {ago(now - row['ask']['created_at'])}"
    state = (row.get("workscheme") or {}).get("status") or row["state"]
    if state in ("idle", "failed", "completed", "stopped"):
        word = "done" if state == "idle" and row.get("unseen") else state
        return f"{word} {ago(now - row['updated_at'])} ago"
    return f"{state} {ago(now - row['updated_at'])}"


def row_title(row):
    """A list row's title, with subagent/fork markers and caller/workscheme badges."""
    workscheme = row.get("workscheme")
    parent = row.get("parent")
    commissioned = row.get("commissioned_by")
    if (
        not workscheme
        and not parent
        and row.get("started_by") != "zero"
        and not (isinstance(commissioned, dict) and commissioned.get("kind") in ("caller", "workscheme"))
    ):
        return row["title"]
    title = row["title"]
    tags = []
    if not workscheme:
        if row.get("started_by") == "zero":
            tags.append("(subagent)")
        elif parent:
            tags.append("(fork)")
    if workscheme and title == f"Orchestration · {workscheme.get('name')}":
        return " ".join(via_badges(row))
    for badge in via_badges(row):
        tags.append(f"[{badge}]")
    return " ".join([title, *tags]) if tags else title
