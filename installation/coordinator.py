"""A short-lived supervisor independent of both processes it replaces.

The caller uses the selected generation's own interpreter and maintenance
entry. Only that entry imports the home converter and client launchers.
"""

from contextlib import ExitStack
import os
from pathlib import Path
import secrets
import subprocess
import time

from installation import transaction as tx
from installation.install_folder import Busy, InstallError
from installation.web_host import WebHost
from operating_system import home_lock, installation, process_identity, processes, services
import paths


STOP_SECONDS = 30
START_SECONDS = 120
COMPLETE_SECONDS = 900


def busy(store):
    try:
        with store.update_lock("coordinator"):
            return False
    except Busy:
        return True


def previous_engine(store, journal):
    version = journal["expected_generation"]
    if store.current_version() != version:
        raise InstallError("The previous engine is no longer selected.")
    engine = store.release(version)
    tx.verify_tree(engine, version, store.checked(version)["public_key"])
    return engine


def maintenance_command(engine):
    return [str(engine / installation.interpreter), "-I", "-B", "-X", "utf8",
            str(engine / paths.CODE_FOLDER / "maintenance.py")]


def spawn(store, journal, recovering):
    if recovering and journal["phase"] in tx.BEFORE_MAINTENANCE:
        engine = previous_engine(store, journal)
    else:
        try:
            engine = tx.target(store, journal, verify=True)
        except (OSError, InstallError):
            if journal["phase"] not in tx.BEFORE_MAINTENANCE:
                raise
            engine = previous_engine(store, journal)
            recovering = True
    locations = paths.Paths(journal["home"]).for_server(custody=Path(journal["custody"]))
    argv = [*maintenance_command(engine), "recover" if recovering else "apply", journal["operation_id"]]
    if (start := getattr(services, "separate_update", None)) and start(locations, argv, secrets.token_hex(10)):
        return None
    env = dict(os.environ)
    env.pop(paths.CUSTODY_DIR_ENV, None)
    env.update(locations.environment())
    return subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, env=env, **services.detached())


def handoff(store, home, operation_id, *, wait=False, recovering=False):
    """Confirm a real takeover. Allow the outgoing HTTP process to answer."""
    limit = time.monotonic() + (COMPLETE_SECONDS if wait or recovering else START_SECONDS)
    child = None
    managed = False
    while time.monotonic() < limit:
        record = tx.receipt(store, home, operation_id)
        if record:
            return record
        journal = tx.pending(store)
        if (not journal or operation_id != journal["operation_id"]
                or Path(journal["home"]) != home_lock.canonical_home(home)):
            record = tx.receipt(store, home, operation_id)
            if record:
                return record
            raise InstallError("The pending update belongs to another operation.")
        phase = journal["phase"]
        owned = busy(store)
        if recovering and owned and phase in tx.STARTABLE:
            return journal
        if (not wait and not recovering and owned
                and phase in (tx.STOP, tx.MAINTAIN, tx.COMMIT, *tx.STARTABLE)):
            return journal
        if not owned:
            if managed and time.monotonic() - launched_at > START_SECONDS:
                raise InstallError(journal.get("error") or "The independent update service did not finish.")
            if child is not None and child.poll() is not None:
                if record := tx.receipt(store, home, operation_id):
                    return record
                raise InstallError(journal.get("error") or "The update coordinator exited. Relaunch ZERO to recover.")
            if not managed and child is None and (not recovering or phase != tx.PREPARED
                                  or time.time() - journal["prepared_at"] > 10):
                child = spawn(store, journal, recovering or phase != tx.PREPARED)
                managed = child is None
                launched_at = time.monotonic()
        time.sleep(0.05)
    raise InstallError("Update still pending. Relaunch ZERO to check its result.")


def before_launch(store):
    """Precede home checks, even when the pointer still names the old version."""
    journal = tx.pending(store)
    if not journal:
        return
    result = handoff(store, journal["home"], journal["operation_id"], recovering=True)
    if result["phase"] in ("complete", "failed"):
        # A receipt may become visible during handoff, before its writer retires
        # the journal. Finish that operation only, even if its phase advanced.
        with store.update_lock("coordinator", blocking=True):
            current = tx.pending(store)
            if current and all(current[k] == journal[k] == result[k] for k in tx.KEYS):
                paths.remove_inside(store.path, store.transaction.name)
    ensure_startable(store)


def ensure_startable(store):
    """Existing clients cannot restart either listener inside the maintenance gap."""
    journal = tx.pending(store)
    if journal and (journal["phase"] not in tx.STARTABLE
                    or store.current_version() != journal["target_version"]):
        raise Busy("ZERO is applying an update. Reconnect when it finishes.")


def stop(store, locations, journal, hooks):
    """START and DOOR_START are held. No replacement may race shutdown."""
    server = hooks.hello()
    host = WebHost(store, locations.home)
    web = host.active()
    pids = processes.shutting_down(locations.home, server and server["pid"], web and web["pid"])
    with ExitStack() as held:
        pending = []
        for pid in pids:
            process = process_identity.pin(pid)
            held.callback(process.close)
            pending.append(process)
        tx.save(store, journal, tx.QUIESCE, restart_web=bool(web), restart_server=bool(server))
        if server:
            hooks.quiesce(server)
        tx.save(store, journal, tx.STOP)
        if web:
            host.retire(seconds=STOP_SECONDS)
        deadline = time.monotonic() + STOP_SECONDS
        for process in pending:
            if not process.wait_exited(max(0, deadline - time.monotonic())):
                raise Busy("A previous ZERO process is still closing. The home is unchanged.")


def committed(journal):
    stamp = tx.stamp(journal["home"])
    if journal["phase"] in (tx.COMMIT, *tx.STARTABLE):
        if stamp != journal["formats"]:
            raise InstallError("The committed home has an unexpected format.")
        return True
    if stamp == journal["source_formats"]:
        return False
    if journal["phase"] == tx.MAINTAIN and stamp == journal["formats"]:
        return True
    raise InstallError("The home stamp is indeterminate. Keep the backup and both engines.")


def maintain(store, locations, journal, hooks, recovering):
    """Only the target's offline updater decides whether a swap committed."""
    with home_lock.acquire_maintenance_lock(locations, wait_seconds=STOP_SECONDS):
        if recovering:
            restored = hooks.recover()
            if restored:
                journal["backup"] = str(restored)
            if not committed(journal):
                return False
        else:
            if tx.stamp(locations.home) != journal["source_formats"]:
                raise InstallError("The home changed while the engine was staged.")
            tx.save(store, journal, tx.MAINTAIN)
            backup = hooks.update()
            if backup:
                journal["backup"] = str(backup)
        hooks.verify()
        if tx.stamp(locations.home) != journal["formats"]:
            raise InstallError("The updated home does not match the staged engine.")
        tx.save(store, journal, tx.COMMIT)
        tx.commit(store, journal)
        return True


def run(store, locations, hooks, operation_id, *, recovering):
    """Single writer from takeover through receipt. Preserve ambiguous failures."""
    with store.update_lock("coordinator"):
        journal = tx.pending(store)
        if not journal or journal["operation_id"] != operation_id:
            return
        if tx.receipt(store, journal["home"], operation_id):
            paths.remove_inside(store.path, store.transaction.name)
            return
        previous, new = journal["expected_generation"], journal["target_version"]
        early = journal["phase"] in tx.BEFORE_MAINTENANCE
        # Recheck under the coordinator lock. Another writer may have progressed
        # since the launcher's snapshot. Never retire a later writer's journal.
        engine = store.release(previous if early and recovering else new)
        if engine != paths.release_folder():
            raise InstallError("The coordinator does not match the prepared engine.")
        same_home = (Path(journal["home"]) == locations.home.resolve()
                     and Path(journal["custody"]) == locations.custody.resolve())
        try:
            if not same_home:
                raise InstallError("The home or custody folder changed during this update.")
            if early and recovering:
                store.checked(previous)
            else:
                tx.target(store, journal)
            if not recovering:
                if journal["phase"] != tx.PREPARED:
                    raise InstallError("Only a prepared update can be started.")
                tx.save(store, journal, tx.HANDOFF, coordinator_pid=os.getpid())
            if journal["phase"] not in tx.STARTABLE:
                with (home_lock.acquire_start_lock(locations, wait_seconds=START_SECONDS),
                      home_lock.acquire_door_start_lock(locations, wait_seconds=START_SECONDS)):
                    if not recovering:
                        stop(store, locations, journal, hooks)
                    elif journal["phase"] in tx.BEFORE_MAINTENANCE:
                        raise InstallError("Interrupted before home maintenance. Kept the previous engine.")
                    if not maintain(store, locations, journal, hooks, recovering):
                        raise InstallError("Interrupted before home commit. Recovered the previous home.")
            if store.current_version() != new or not committed(journal):
                raise InstallError("The selected engine and committed home disagree.")
            hooks.restart(new, journal.get("restart_web"))
            tx.save(store, journal, tx.COLLECT)
        except Exception as error:
            # Never retire the journal across a partial swap or committed home.
            if (journal["phase"] in (tx.COMMIT, *tx.STARTABLE)
                    or (not early and not same_home)
                    or any(locations.home.glob(".update-staging-*/swap.json"))
                    or (journal["phase"] == tx.MAINTAIN and committed(journal))):
                tx.save(store, journal, journal["phase"], error=str(error))
                raise
            tx.finish(store, journal, str(error))
            if same_home and journal["phase"] in (tx.STOP, tx.MAINTAIN) and journal.get("restart_server"):
                hooks.restart(previous, journal.get("restart_web"))
            return

        try:
            pending = tx.collect(store)
        except (Busy, OSError, InstallError):
            pending = [previous]
        tx.finish(store, journal, pending_cleanup=pending)
