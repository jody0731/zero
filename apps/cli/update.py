"""Present the shared update protocol, including offline repair before server boot."""

import uuid

from client import launcher
from client.connection import Connection, NotRunning, ProtocolError
from installation import coordinator, discovery, releases, transaction
from installation.install_folder import Busy, InstallError, store_for
from paths import Paths, check_home, release_folder


def update(root, out=print, *, check_only=False):
    release = release_folder(root)
    if release is None:
        out("This is a development checkout. Use zero update --home PATH for an offline home.")
        return 1
    return update_release(release, out, check_only=check_only)


def show(status, out):
    engine, shell = status["engine"], status["shell"]
    out(f"Engine  {engine['current']}  ·  latest {engine['latest']}")
    if shell.get("registered") and not shell["launchable"]:
        reason = "cannot launch" if shell["present"] else "moved or removed"
        out(f"Desktop  ·  {reason}. Reopen or reinstall ZERO Desktop.")
    elif shell["installed"]:
        out(f"Desktop  {shell['current']}  ·  latest {shell['latest']}  ·  {shell['kind']}")
        if shell["available"]:
            out("Open Settings → Updates in ZERO Desktop for the shell update.")
    else:
        out("Desktop  ·  not installed")
    if status.get("changes"):
        out(status["changes"])
        if status.get("truncated"):
            out("More changes in the release changelog.")


def update_release(release, out, *, check_only=False):
    store = store_for(release)
    if store is None:
        out("Run zero update from the installed command.")
        return 1
    locations = Paths()
    try:
        coordinator.before_launch(store)
        online = launcher.hello(locations)
        if online:
            connection = Connection(locations, source="cli")
            status = connection.updates(check=True)
        else:
            # A changed home format can prevent any server from starting.
            discovery.check(store)
            status = discovery.status(store, release.name)
        if status.get("check_error"):
            raise InstallError(status["check_error"])
        if not status["installed"]:
            raise InstallError("Stop the development server before updating.")
        show(status, out)
        if check_only:
            return 0
        engine = status["engine"]
        current = engine["current"]
        target = engine["latest"] if engine["available"] else current
        if target == current:
            try:
                if online or check_home(locations.home):
                    out(f"ZERO {current} is the newest release.")
                    return 0
            except ValueError:
                # The coordinator uses the target's offline home updater.
                pass
        operation = uuid.uuid4().hex
        if online:
            result = connection.update_engine(engine, operation_id=operation)
        else:
            request = transaction.request(locations.home, operation, current, target)
            transaction.prepare(store, locations, request, engine["digest"], out=out)
            result = coordinator.handoff(store, locations.home, operation, wait=True)
        if result.get("error"):
            raise InstallError(result["error"])
        if result.get("backup"):
            out(f"Home backup in {result['backup']}")
        out(f"Updated ZERO {current} → {target}." if target != current else f"Verified home for ZERO {target}.")
        out("The updated server is running.")
        return 0
    except (Busy, InstallError, releases.ReleaseError, NotRunning, ProtocolError, ValueError, OSError) as error:
        out(f"ZERO couldn't complete the update. {error}")
        return 1
