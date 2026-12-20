"""A page of workspace choices, including native volume roots."""

import heapq
import os
from pathlib import Path

import operating_system

PAGE_FOLDERS = 200


def name_order(name):
    return name.casefold(), name


def page(given, after):
    path = Path(given) if given is not None else Path.home()
    if not path.is_absolute():
        raise ValueError("path must be an absolute folder path")
    path = path.resolve(strict=True)
    with os.scandir(path) as entries:
        names = heapq.nsmallest(PAGE_FOLDERS + 1,
            (entry.name for entry in entries if entry.is_dir()
             and name_order(entry.name) > name_order(after)), key=name_order)
    more = len(names) > PAGE_FOLDERS
    names = names[:PAGE_FOLDERS]
    return {"ok": True, "path": str(path),
            "drives": operating_system.drive_roots(),
            "parent": str(path.parent) if path.parent != path else None,
            "breadcrumbs": [{"name": part.name or part.anchor, "path": str(part)}
                            for part in (*reversed(path.parents), path)],
            "folders": [{"name": name, "path": str(path / name)}
                        for name in names],
            "next_after": names[-1] if more else None}
