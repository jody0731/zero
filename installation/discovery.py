"""One signed release check shared by the server, offline CLI and Desktop.

Persist the check time in the installation. A restart, a new tab or a
different launch track cannot turn a daily check into one per connection.
"""

import hashlib
import json
import shlex
import os
from pathlib import Path
import tempfile
import time

from installation import releases
from installation.install_folder import DESKTOP, InstallError
from paths import read_bounded_inside, write_whole_inside


INTERVAL_SECONDS = 24 * 60 * 60
PREVIEW_CHARS = 48_000
PACKAGE_EXTENSIONS = {"appimage": "AppImage", "dmg": "dmg", "deb": "deb", "nsis": "exe"}


def source(store, current):
    info = store.checked(current)
    place = releases.source(info.get("source"))
    if not place:
        raise InstallError("No release source for the installed engine.")
    return place, info["public_key"]


def identity(place, key):
    return hashlib.sha256((place + "\n" + key).encode()).hexdigest()


def cached(store, current):
    try:
        value, clipped = read_bounded_inside(store.path, "updates/latest.json", 1 << 20)
        record = json.loads(value)
        if (not clipped and record["source"] == identity(*source(store, current))
                and type(record["last_checked_at"]) in (int, float)
                and record["generation"] == current):
            return record
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return {}


def due(record):
    age = time.time() - record.get("last_checked_at", 0)
    return age < 0 or age >= INTERVAL_SECONDS


def check(store, *, automatic=False):
    with store.update_lock("check", blocking=not automatic):
        current = store.current_version()
        prior = cached(store, current)
        if automatic and not due(prior):
            return prior
        place, key = source(store, current)
        record = dict(generation=current, source=identity(place, key), last_checked_at=time.time())
        try:
            latest = releases.newest(place)
            record.update(offer(store, place, key, current, latest), latest=latest)
        except (releases.ReleaseError, OSError, ValueError) as error:
            record["check_error"] = str(error)
        if current != store.current_version():
            raise InstallError("The engine changed during the check. Check again.")
        write_whole_inside(store.path, "updates/latest.json", json.dumps(record), 0o600)
        return record


def offer(store, place, key, current, latest):
    # Older tags can predate this platform. An equal tag is interesting only
    # when Desktop still trails an engine that the CLI has already updated.
    newer = available(current, latest)
    if not newer:
        shell = store.state().get("shell") if latest == current else None
        if not shell or not available(shell["version"], latest):
            return {}
    try:
        data, files = releases.metadata(place, latest, key)
    except releases.NoArchive:
        if newer:
            raise
        return {}
    releases.number(data.get(DESKTOP))
    changes = releases.changes(data["notes"], current, latest)
    return dict(changes=changes[:PREVIEW_CHARS], truncated=len(changes) > PREVIEW_CHARS,
                shell_version=data[DESKTOP], shell_revision=data.get("shell_revision"),
                signed_mac="latest-mac.yml" in files, digest=files[releases.archive_name(latest)])


def available(current, latest):
    return bool(latest and current and releases.number(latest) > releases.number(current))


def desktop_executable(shell):
    path = Path(shell["path"])
    return path.is_absolute() and path.is_file() and os.access(path, os.X_OK)


def shell_status(state, record):
    if not state["owners"][DESKTOP]:
        return dict(registered=False, present=False, launchable=False, installed=False, available=False)
    shell = state["shell"]
    current, latest = shell["version"], record.get("shell_version")
    kind = shell["kind"]
    changed = (not record.get("shell_revision")
               or record["shell_revision"] != shell.get("revision"))
    action = {"dmg": "download", "deb": "package"}.get(kind, "install")
    if kind == "dmg" and shell.get("signed") and record.get("signed_mac"):
        action = "install"
    present = Path(shell["path"]).is_file()
    launchable = desktop_executable(shell)
    return dict(registered=True, present=present, launchable=launchable, installed=present,
                current=current, latest=latest, kind=kind, action=action,
                available=launchable and changed and available(current, latest))


def status(store, running, *, checking=False):
    if store is None:
        return dict(installed=False, engine=dict(current=running, available=False),
                    shell=dict(installed=False, available=False), checking=False)
    state = store.state()
    current = state["current"].rsplit("/", 1)[-1]
    record = cached(store, current)
    latest = record.get("latest")
    return dict(installed=True, checking=checking, last_checked_at=record.get("last_checked_at"),
                check_error=record.get("check_error"), changes=record.get("changes", ""),
                truncated=record.get("truncated", False),
                engine=dict(current=current, running=running, latest=latest, digest=record.get("digest"),
                            available=available(current, latest)),
                shell=shell_status(state, record))


def desktop_update(store, running):
    """The renderer supplies neither a download URL nor a local command."""
    if not store:
        raise InstallError("Open an installed copy of ZERO Desktop.")
    state = store.state()
    current = store.current_version()
    record = cached(store, current)
    status = shell_status(state, record)
    if (not status["available"] or status["current"] != running or store.transaction.exists()):
        raise InstallError("Check for updates again in this copy of ZERO Desktop.")
    version = status["latest"]
    place, key = source(store, current)
    data, files = releases.metadata(place, version, key)
    if (data.get(DESKTOP) != version or data.get("shell_revision") != record["shell_revision"]
            or files[releases.archive_name(version)] != record["digest"]):
        raise InstallError("The release changed. Check for updates again.")
    extension = PACKAGE_EXTENSIONS[status["kind"]]
    if status["kind"] == "dmg" and status["action"] == "install":
        extension = "zip"
    name = f"zero-{version}-{releases.machine()}.{extension}"
    try:
        details = data["packages"][name]
        info = dict(version=version, name=name, sha256=files[name], sha512=details["sha512"],
                    size=details["size"], kind=status["kind"], action=status["action"])
        if not (type(info["size"]) is int and 0 < info["size"] <= 1024**3
                and isinstance(info["sha512"], str) and len(info["sha512"]) == 88):
            raise ValueError
    except (TypeError, ValueError, KeyError):
        raise InstallError("The release has no authenticated Desktop package for this platform.") from None
    if status["action"] == "install":
        return dict(info, url=releases.file_url(place, version, name))
    # A disk image or distribution package requires a human installation step.
    # Retain the verified bytes, and quote the exact package-manager argument.
    with store.update_lock("download"):
        store.prune_downloads()
        with tempfile.TemporaryDirectory(dir=store.updates, prefix="package-") as folder:
            downloaded = releases.fetch(place, version, folder, key=key, filename=name, expected_digest=files[name])
            target = store.updates / name
            downloaded.replace(target)
            store.prune_downloads(replacement=version)
    info["path"] = str(target)
    if status["action"] == "package":
        info["command"] = "sudo apt install " + shlex.quote(str(target))
    return info
