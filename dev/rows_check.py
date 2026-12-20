"""Whether a home's database matches its session logs (design rule 9).

A copy of the database, beside the home's logs, has every session's
`log_seq` cleared and is rebuilt by the runtime's own start step
(Runtime.rebuild_ahead); then the two are compared table by table. What
differs is what the logs don't say: the moment a row was last touched
(`updated_at`) and an ask's closing to the second (`closed_at`, the log's
answer time). Used by the crash-point tests and the home-copy check.
"""

import shutil
import sqlite3
import tempfile
from pathlib import Path

from paths import Paths

# Columns the log says only roughly: table → names left out of the compare
ROUGH = {"sessions": ("updated_at", "summary_revision"), "asks": ("closed_at",)}


def tables(db_path):
    """Every table's rows, as {table: sorted tuples of (column, value)}."""
    db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        names = [row[0] for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name NOT LIKE 'sqlite_%'")]
        found = {}
        for name in names:
            cursor = db.execute(f'SELECT * FROM "{name}"')
            columns = [c[0] for c in cursor.description]
            rough = ROUGH.get(name, ())
            found[name] = sorted(
                tuple((c, v) for c, v in zip(columns, row) if c not in rough)
                for row in cursor)
        return found
    finally:
        db.close()


def rebuilt(paths, build_runtime):
    """The home's database as its logs rebuild it: a copy beside them, in a
    scratch home with its own copies of the logs and project registry.
    `build_runtime(paths)`: the runtime under check, on those paths."""
    scratch = Path(tempfile.mkdtemp(prefix="rows-check-"))
    try:
        copy = Paths(scratch)
        copy.make()
        source = sqlite3.connect(f"file:{paths.db}?mode=ro", uri=True)
        target = sqlite3.connect(copy.db)
        with target:
            source.backup(target)
        source.close()
        with target:
            target.execute("UPDATE sessions SET log_seq = 0")
        target.close()
        shutil.copytree(paths.sessions, copy.sessions, dirs_exist_ok=True)
        if paths.projects.exists():
            shutil.copy2(paths.projects, copy.projects)
        runtime = build_runtime(copy)
        runtime.rebuild_ahead()
        runtime.store.close()
        return tables(copy.db)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def differences(paths, build_runtime):
    """[(table, row)] in the home's database or its rebuild but not both."""
    now, again = tables(paths.db), rebuilt(paths, build_runtime)
    found = []
    for name in sorted(set(now) | set(again)):
        rows, others = now.get(name, []), again.get(name, [])
        found += [(name, "only in the database", row) for row in rows
                  if row not in others]
        found += [(name, "only in the rebuild", row) for row in others
                  if row not in rows]
    return found
