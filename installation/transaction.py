"""Durable authority for one shared engine and one explicitly bound home.

A verified, staged version remains invisible to normal dispatch until the
coordinator commits the home. The journal and per-operation receipts live
outside that home. Every phase change replaces one file and syncs its parent.
"""

import hashlib
import json
from pathlib import Path
import re
import shutil
import tempfile
import time

from installation import discovery, releases
from installation.install_folder import (
    Busy, InstallError, TRACKS, digest, release_file, require_version, verify_tree,
)
from operating_system import home_lock
import paths


PREPARED = "prepared"
HANDOFF = "handoff"
QUIESCE = "quiesce"
STOP = "stop"
MAINTAIN = "maintain"
COMMIT = "commit"
RESTART = "restart"
COLLECT = "collect"
PHASES = (PREPARED, HANDOFF, QUIESCE, STOP, MAINTAIN, COMMIT, RESTART, COLLECT)
BEFORE_MAINTENANCE = (PREPARED, HANDOFF, QUIESCE, STOP)
STARTABLE = (RESTART, COLLECT)
OPERATION = re.compile(r"[A-Za-z0-9._-]{1,128}")
KEYS = ("operation_id", "expected_generation", "target_version", "home")


def request(home, operation_id, expected_generation, target_version):
    if not isinstance(operation_id, str) or not OPERATION.fullmatch(operation_id):
        raise InstallError("Use a distinct operation ID of 1–128 letters, digits, dots, dashes or underscores.")
    return dict(home=str(home_lock.canonical_home(home)), operation_id=operation_id,
                expected_generation=require_version(expected_generation),
                target_version=require_version(target_version))


def summary(record):
    return {k: record[k] for k in ("operation_id", "expected_generation", "target_version",
                                   "phase", "error", "pending_cleanup") if k in record}


def receipt_path(home, operation_id):
    key = home_lock.home_id(home) + "\n" + operation_id
    return "updates/" + hashlib.sha256(key.encode()).hexdigest() + ".json"


def read(store, name):
    try:
        data, clipped = paths.read_bounded_inside(store.path, name, 65536)
    except FileNotFoundError:
        return None
    try:
        value = json.loads(data)
        if clipped or not isinstance(value, dict):
            raise ValueError
        return value
    except (ValueError, RecursionError) as error:
        raise InstallError(f"Unreadable update record {name}.") from error


def receipt(store, home, operation_id):
    return read(store, receipt_path(home, operation_id))


def pending(store):
    if store is None:
        return None
    journal = read(store, store.transaction.name)
    if journal is None:
        return None
    try:
        valid = request(*(journal[k] for k in ("home", "operation_id", "expected_generation", "target_version")))
        if (any(journal[k] != valid[k] for k in KEYS) or journal["phase"] not in PHASES
                or not releases.SHA256.fullmatch(journal["descriptor"])
                or not Path(journal["custody"]).is_absolute()
                or not isinstance(journal["owners"], dict)):
            raise ValueError
    except (KeyError, ValueError, TypeError, AttributeError) as error:
        raise InstallError("Invalid update journal. Keep both installed generations for recovery.") from error
    return journal


def save(store, journal, phase, **fields):
    updated = {**journal, "phase": phase, **fields}
    paths.write_whole_inside(store.path, store.transaction.name, json.dumps(updated), 0o600)
    journal.update(updated)


def finish(store, journal, error=None, **fields):
    record = {k: journal[k] for k in KEYS}
    record.update(phase="failed" if error else "complete", error=error,
                  finished_at=time.time(), backup=journal.get("backup"), **fields)
    paths.write_whole_inside(store.path, receipt_path(record["home"], record["operation_id"]),
                             json.dumps(record), 0o600)
    paths.remove_inside(store.path, store.transaction.name)
    return record


def stamp(home):
    path = paths.format_file(Path(home))
    return paths.read_document(path) if path.exists() or path.is_symlink() else None


def match(store, requested):
    home, operation_id = requested["home"], requested["operation_id"]
    previous = receipt(store, home, operation_id) or pending(store)
    if previous is None:
        return None
    if any(previous[k] != requested[k] for k in KEYS):
        if previous["home"] == home and previous["operation_id"] == operation_id:
            raise InstallError("The update ID already refers to a different request.")
        raise Busy("Finish the existing update before requesting another.")
    return previous


def compatible(state, before, after):
    """Every surviving launcher and the requesting client must still work."""
    try:
        for track, owned in state["owners"].items():
            if owned and after["tracks"][track] != TRACKS[track]:
                raise InstallError(f"Update the {track} launcher before switching the engine.")
        if (not after["oldest"] <= before["protocol"] <= after["protocol"]
                or not set(before["features"]).issubset(after["features"])):
            raise InstallError("The new engine cannot serve the current clients.")
        if (set(before["formats"]) != set(after["formats"])
                or any(type(value) is not int or value < before["formats"][name]
                       for name, value in after["formats"].items())):
            raise InstallError("The new engine cannot retain this home's formats.")
    except (TypeError, KeyError, AttributeError) as error:
        raise InstallError("Incomplete engine compatibility information.") from error


def target(store, journal, *, verify=False):
    """Never execute a path from the journal. Reconstruct it from verified names."""
    state = store.state()
    old, new = journal["expected_generation"], journal["target_version"]
    if state["owners"] != journal["owners"] or store.current_version() not in (old, new):
        raise InstallError("The installed tracks changed during the update.")
    folder = store.release(new)
    if (folder.is_symlink() or folder.is_junction() or store.versions.is_symlink()
            or store.versions.is_junction() or (folder / paths.RELEASE_FILE).is_symlink()
            or digest(folder / paths.RELEASE_FILE) != journal["descriptor"]):
        raise InstallError("The staged engine changed during the update.")
    if verify:
        anchor = store.checked(store.current_version(), state)
        info = verify_tree(folder, new, anchor["public_key"])
        if info["formats"] != journal["formats"]:
            raise InstallError("The staged home format changed during the update.")
        compatible(state, anchor, info)
    return folder


def prepare(store, locations, requested, expected_digest=None, *, out=None):
    """Fetch out of the pointer lock. Recheck admission immediately before publishing intent."""
    prior = match(store, requested)
    if prior is not None:
        return prior
    old, new = requested["expected_generation"], requested["target_version"]
    with store.update_lock("coordinator"):
        prior = match(store, requested)
        if prior is not None:
            return prior
        if store.current_version() != old or releases.number(old) > releases.number(new):
            raise InstallError("The installed engine changed. Check for updates again.")
        if not any(store.state()["owners"].values()):
            raise InstallError("The installation has no registered launch track.")
        place, key = discovery.source(store, old)
        before = store.checked(old)
        for old_download in store.updates.glob("stage-*"):
            if old_download.is_dir() and not old_download.is_symlink() and not old_download.is_junction():
                shutil.rmtree(old_download)
        with tempfile.TemporaryDirectory(dir=store.updates, prefix="stage-") as directory:
            if new != old:
                if not expected_digest or not releases.SHA256.fullmatch(expected_digest):
                    raise InstallError("Check for updates to select a verified release first.")
                archive = releases.fetch(place, new, directory, out, key=key, expected_digest=expected_digest)
            with store.locked():
                state = store.state()
                if store.current_version() != old or store.transaction.exists():
                    raise Busy("The installation changed during staging. Check for updates again.")
                store.sweep()
                try:
                    if old != new:
                        unpacked = store.unpack(archive)
                        compatible(state, before, release_file(unpacked))
                        folder = store.place(unpacked, new, trial=True)
                    else:
                        folder = store.release(new)
                        compatible(state, before, verify_tree(folder, new, key))
                    after = release_file(folder)
                finally:
                    store.sweep()
                journal = dict(requested, custody=str(locations.custody.resolve()),
                               source_formats=stamp(locations.home), formats=after["formats"],
                               owners=state["owners"], prepared_at=time.time(),
                               descriptor=digest(folder / paths.RELEASE_FILE))
                save(store, journal, PREPARED)
                return journal


def commit(store, journal):
    """An interruption on either side of the pointer rename resumes forward."""
    with store.locked(blocking=True):
        target(store, journal)
        store.switch(journal["target_version"])
        save(store, journal, RESTART)


def collect(store):
    """Return the versions a live process still leases, for a later collection."""
    with store.locked():
        store.tidy(set(), committed=True)
        return sorted(set(store.state()["verified"]) - {store.current_version()})
