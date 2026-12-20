"""Stage, admission, switch and crash durability using disposable installations."""

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import shlex
import threading
from types import SimpleNamespace

import pytest

from client.connection import Connection, ProtocolError
from components.updates.service import Updates
from core import attribution
from dev.engine_fixture import KEY, build
from installation import coordinator, discovery, releases, transaction as tx
from installation.install_folder import Busy, InstallError, TRACKS, digest
import paths as locations
from server.services import Principal, Refused
from test_install_folder import installed, publish, published, signed_command
from test_server import server


OLD, NEW = "0.8.0", "0.8.1"


@pytest.fixture
def update(paths, published, tmp_path):
    folder, mirror = published
    archive = publish(folder, NEW)
    store = installed(tmp_path, OLD, mirror.url)
    signed_command(store, tmp_path / "bin")
    return store, tx.request(paths.home, "operation", OLD, NEW), archive


def test_prepared_installation_selects_only_the_verified_old_engine_until_commit(update, paths):
    store, request, archive = update
    pointer = store.current.read_bytes()
    before = locations.format_file(paths.home).read_bytes()
    pending = tx.prepare(store, paths, request, digest(archive))
    assert pending == tx.pending(store)
    assert store.current.read_bytes() == pointer
    assert store.newest(paths.home) == store.release(OLD)
    assert tx.target(store, pending, verify=True) == store.release(NEW)
    assert tx.prepare(store, paths, request) == pending
    with pytest.raises(InstallError, match="different request"):
        tx.prepare(store, paths, dict(request, target_version="0.8.2"))
    with pytest.raises(Busy, match="existing update"):
        tx.prepare(store, paths, dict(request, operation_id="another"))
    with pytest.raises(InstallError, match="removable"):
        store.uninstall(lambda: pytest.fail("unregistered during staging"))
    with pytest.raises(Busy, match="in progress"):
        store.register(store.release(OLD), "cli")
    assert locations.format_file(paths.home).read_bytes() == before
    tx.commit(store, pending)
    assert store.checked(NEW)["version"] == store.current_version() == NEW
    done = tx.finish(store, pending)
    assert tx.prepare(store, paths, request) == done
    assert not store.transaction.exists()
    with pytest.raises(InstallError, match="installed engine changed"):
        tx.prepare(store, paths, dict(request, operation_id="stale"), digest(archive))


@pytest.mark.parametrize("kind", ["file", "descriptor", "publisher", "tracks", "downgrade", "protocol", "features"])
def test_a_mismatch_never_stops_the_server_or_publishes_a_version(update, paths, kind):
    store, request, archive = update
    previous = store.current.read_bytes()
    pending = tx.prepare(store, paths, request, digest(archive))
    folder = store.release(NEW)
    if kind in {"file", "descriptor"}:
        path = folder / ("release.json" if kind == "descriptor" else "zero/CHANGELOG.md")
        path.write_bytes(path.read_bytes() + b" ")
        with pytest.raises(InstallError):
            tx.target(store, pending, verify=True)
    else:
        before = store.checked(OLD)
        after = json.loads((folder / "release.json").read_bytes())
        if kind == "publisher":
            after["public_key"] = "replacement"
        elif kind == "tracks":
            after["tracks"]["cli"] += 1
        elif kind == "downgrade":
            after["formats"]["store_format"] -= 1
        elif kind == "protocol":
            after["oldest"] += 1
        else:
            after["features"].remove("updates")
        (folder / "release.json").write_text(json.dumps(after), encoding="utf-8")
        pending["descriptor"] = digest(folder / "release.json")
        with pytest.raises(InstallError):
            tx.target(store, pending, verify=True)
        assert before == store.checked(OLD)
    assert store.current.read_bytes() == previous


@pytest.mark.parametrize("entry", ["server", "web", "profile"])
def test_a_launcher_queued_behind_interrupted_maintenance_cannot_start(update, paths, entry, monkeypatch):
    from apps.http_door import desktop, launcher as web
    from client import launcher
    from installation import install_folder
    from operating_system import home_lock

    store, request, archive = update
    pending = tx.prepare(store, paths, request, digest(archive))
    store.transaction.unlink()
    name = "acquire_door_start_lock" if entry == "web" else "acquire_start_lock"
    acquire = getattr(home_lock, name)

    def race(*args, **kwargs):
        tx.save(store, pending, tx.MAINTAIN)
        return acquire(*args, **kwargs)

    monkeypatch.setattr(home_lock, name, race)
    monkeypatch.setattr(install_folder, "installed", lambda: store)

    def unexpected(*args, **kwargs):
        pytest.fail("attempted home access or process startup during conversion")

    monkeypatch.setattr(launcher, "server_entry", unexpected)
    monkeypatch.setattr(web, "knock", unexpected)
    monkeypatch.setattr(desktop, "prepare_home", unexpected)
    if entry == "profile":
        with pytest.raises(Busy, match="applying an update"):
            desktop.check_home(paths)
    else:
        ensure = web.ensure_door if entry == "web" else launcher.ensure_server
        with pytest.raises(launcher.NotRunning, match="applying an update"):
            ensure(paths, popen=unexpected)
    assert tx.pending(store)["phase"] == tx.MAINTAIN


def test_either_launcher_can_block_a_breaking_engine():
    before = dict(features=["updates"], protocol=14, formats={"store_format": 15})
    after = dict(before, oldest=14, tracks=dict(TRACKS, desktop=2))
    tx.compatible({"owners": {"cli": True, "desktop": False}}, before, after)
    with pytest.raises(InstallError, match="desktop launcher"):
        tx.compatible({"owners": {"cli": True, "desktop": True}}, before, after)


def test_desktop_refresh_is_independent_of_an_engine_release(tmp_path):
    app = tmp_path / "desktop"
    app.touch(mode=0o700)
    shell = dict(version=OLD, revision="stable", kind="appimage", path=str(app))
    state = {"owners": {"desktop": True}, "shell": shell}
    record = dict(shell_version=NEW, shell_revision="stable")
    assert not discovery.shell_status(state, record)["available"]
    record["shell_revision"] = "changed"
    for kind, action in (("appimage", "install"), ("nsis", "install"), ("deb", "package"), ("dmg", "download")):
        shell["kind"] = kind
        result = discovery.shell_status(state, record)
        assert result["action"] == action and result["available"]
    shell["signed"] = True
    assert discovery.shell_status(state, record)["action"] == "download"
    record["signed_mac"] = True
    assert discovery.shell_status(state, record)["action"] == "install"
    app.chmod(0o600)
    blocked = discovery.shell_status(state, record)
    assert blocked["registered"] and blocked["present"] and not blocked["launchable"]
    assert not blocked["available"]
    app.unlink()
    missing = discovery.shell_status(state, record)
    assert missing["registered"] and not missing["installed"] and not missing["present"]
    assert not missing["available"] and not missing["launchable"]


@pytest.mark.parametrize("kind,signed,extension", [
    ("deb", False, "deb"), ("dmg", False, "dmg"), ("dmg", True, "zip"),
    ("nsis", False, "exe"), ("appimage", False, "AppImage"),
])
def test_desktop_downloads_are_bound_to_the_publisher_and_preview(update, kind, signed, extension):
    store, request, archive = update
    state = store.state()
    state["owners"]["desktop"] = True
    state["shell"] = dict(version=OLD, revision="old", kind=kind, signed=signed, path=store.state()["command"])
    store.commit(OLD, state)
    metadata, = archive.parent.glob("*.json")
    package = archive.parent / f"zero-{NEW}-{releases.machine()}.{extension}"
    package.write_bytes(b"verified package")
    extras = [package]
    if signed:
        index = archive.parent / "latest-mac.yml"
        index.write_text("version: 0.8.1", encoding="utf-8")
        extras.append(index)
    data = json.loads(metadata.read_bytes())
    data.update(packages=build.desktop_files([package]), shell_revision="new")
    metadata.write_text(json.dumps(data), encoding="utf-8")
    build.seal(archive.parent, KEY, [archive, metadata, *extras], NEW)
    discovery.check(store)
    stale = store.updates / f"zero-0.7.9-{releases.machine()}.dmg"
    stale.touch()
    interrupted = store.updates / "package-interrupted"
    interrupted.mkdir()
    offer = discovery.desktop_update(store, OLD)
    assert offer["sha256"] == digest(package)
    assert offer["sha512"] == data["packages"][package.name]["sha512"]
    assert offer["size"] == package.stat().st_size and offer["name"] == package.name
    if extension in {"deb", "dmg"}:
        assert not stale.exists() and not interrupted.exists()
        output = Path(offer["path"])
        assert output.parent == store.updates and output.read_bytes() == package.read_bytes()
        if kind == "deb":
            assert shlex.split(offer["command"]) == ["sudo", "apt", "install", str(output)]
        else:
            assert "command" not in offer
        package.write_bytes(b"tampered")
        with pytest.raises(releases.ReleaseError, match="differs"):
            discovery.desktop_update(store, OLD)
        assert output.read_bytes() == b"verified package"
    else:
        assert offer["action"] == "install" and offer["url"].endswith("/" + package.name)
    with pytest.raises(InstallError, match="this copy"):
        discovery.desktop_update(store, NEW)
    data["shell_revision"] = "changed"
    metadata.write_text(json.dumps(data), encoding="utf-8")
    build.seal(archive.parent, KEY, [archive, metadata, *extras], NEW)
    with pytest.raises(InstallError, match="release changed"):
        discovery.desktop_update(store, OLD)


@pytest.mark.parametrize("latest", ["0.7.10.6", OLD], ids=["predates-platform", "same"])
def test_installed_engine_skips_obsolete_platform_archives(update, monkeypatch, latest):
    store, _, _ = update
    monkeypatch.setattr(releases, "newest", lambda _: latest)
    monkeypatch.setattr(releases, "metadata", lambda *_: pytest.fail("obsolete metadata lookup"))
    assert discovery.check(store)["latest"] == latest
    state = discovery.status(store, OLD)
    assert state["check_error"] is None
    assert not state["engine"]["available"] and not state["shell"]["available"]


def test_current_engine_still_offers_matching_release_to_older_desktop(update, monkeypatch):
    store, _, archive = update
    state = store.state()
    state["owners"]["desktop"] = True
    state["shell"] = dict(version="0.7.9", revision="old", kind="nsis", path=state["command"])
    store.commit(OLD, state)
    monkeypatch.setattr(releases, "newest", lambda _: OLD)

    def missing(*args):
        raise releases.NoArchive("no shell here")

    monkeypatch.setattr(releases, "metadata", missing)
    assert "check_error" not in discovery.check(store)
    monkeypatch.setattr(releases, "metadata", lambda *_: (
        dict(desktop=OLD, notes=""), {releases.archive_name(OLD): digest(archive)},
    ))
    discovery.check(store)
    assert discovery.status(store, OLD)["shell"]["available"]


def test_changed_archive_between_preview_and_apply_is_refused(update, paths):
    store, request, archive = update
    status = discovery.check(store)
    assert status["digest"] == digest(archive)
    assert status["changes"].startswith("## " + NEW)
    with pytest.raises(releases.ReleaseError, match="changed"):
        tx.prepare(store, paths, request, "1" * 64)
    assert not store.transaction.exists()
    assert store.current_version() == OLD
    metadata, = archive.parent.glob("*.json")
    metadata.write_text('{"notes": "fake"}', encoding="utf-8")
    result = discovery.check(store)
    assert "differs" in result["check_error"] and "latest" not in result
    assert not discovery.status(store, OLD)["engine"]["available"]


def test_opportunistic_check_once_across_sessions_and_restarts_without_holding_idle(update, monkeypatch):
    store, _, archive = update
    calls = []
    started, release = threading.Event(), threading.Event()
    newest = releases.newest

    def delayed(place):
        calls.append(place)
        started.set()
        assert release.wait(5)
        return newest(place)

    monkeypatch.setattr(releases, "newest", delayed)
    service = Updates()
    service.store = store
    config = dict(auto_check_updates=False)
    service.attach(SimpleNamespace(config=config.copy))
    service.after_start()
    assert not service.checking.locked()
    config["auto_check_updates"] = True
    service.session_built("draft", SimpleNamespace(tool_context={"preview": True}))
    assert not service.checking.locked() and not calls
    session = SimpleNamespace(tool_context={})
    service.session_built("session", session)
    assert started.wait(5)
    try:
        with ThreadPoolExecutor(12) as pool:
            list(pool.map(lambda n: service.session_built(str(n), session), range(150)))
        assert len(calls) == 1 and service.busy_with() == {}
    finally:
        release.set()
    assert service.checking.acquire(timeout=5)
    service.checking.release()
    second = Updates()
    second.store = store
    second.attach(service.runtime)
    second.after_start()
    assert not second.checking.locked()
    record = discovery.check(store, automatic=True)
    assert record["digest"] == digest(archive)
    assert len(calls) == 1
    monkeypatch.setattr(discovery, "INTERVAL_SECONDS", 0)
    discovery.check(store, automatic=True)
    assert len(calls) == 2


def test_status_check_apply_are_user_only_and_retries_bind_to_the_first_operation(update, paths):
    store, request, archive = update
    service = Updates()
    service.store = store
    service.attach(SimpleNamespace(paths=paths, config=lambda: {"auto_check_updates": False},
                                   busy_with=lambda: {}, services={}))
    user = Principal(actor=attribution.DEFAULT_USER_ACTOR)
    for action in ("check", "apply", "status"):
        for actor in (Principal(), Principal(actor=user.actor, max_mode="workspace"),
                      Principal(actor=user.actor, max_network="off")):
            with pytest.raises(Refused, match="user client"):
                service.update(dict(action=action), actor)
    with pytest.raises(Refused, match="another installation"):
        service.update(dict(action="apply", installation_id="other"), user)
    assert not store.transaction.exists()
    assert service.update(dict(action="check", installation_id=store.identity), user)["engine"]["digest"] == digest(archive)
    fields = {k: v for k, v in request.items() if k != "home"}
    fields["installation_id"] = store.identity
    with pytest.raises(Refused, match="changed"):
        service.update(dict(action="apply", digest="1"*64, **fields), user)
    for busy in ({"terminals": ["one"]}, {"turns": ["s"]}, {"queued": ["s"]}, {"jobs": ["j"]}):
        service.runtime.busy_with = lambda: busy
        with pytest.raises(Refused, match="active work"):
            service.update(dict(action="apply", **fields), user)
        assert not store.transaction.exists()
    service.runtime.busy_with = lambda: {}
    result = service.update(dict(action="apply", **fields), user)
    assert result["handoff"] and result["operation"]["phase"] == "prepared"
    assert service.update(dict(action="apply", **fields), user) == result
    tx.finish(store, tx.pending(store), "Still busy")
    prior = service.update(dict(action="apply", **fields), user)
    assert not prior["handoff"] and prior["operation"]["error"] == "Still busy"
    assert service.update(dict(action="status", operation_id="operation", installation_id=store.identity), user)["operation"] == prior["operation"]


def test_completed_receipt_survives_a_crash_retiring_the_journal(update, paths, monkeypatch):
    store, request, archive = update
    pending = tx.prepare(store, paths, request, digest(archive))
    with monkeypatch.context() as m:
        m.setattr(locations, "remove_inside", lambda *_: (_ for _ in ()).throw(OSError("interrupted")))
        with pytest.raises(OSError, match="interrupted"):
            tx.finish(store, pending, "refused")
    coordinator.before_launch(store)
    assert not store.transaction.exists()
    assert tx.match(store, request)["error"] == "refused"
    assert store.current_version() == OLD


@pytest.mark.parametrize("interrupted", [False, True])
def test_relaunch_during_rollback_receipt_publication(update, paths, monkeypatch, interrupted):
    store, request, archive = update
    journal = tx.prepare(store, paths, request, digest(archive))
    tx.save(store, journal, tx.STOP)
    lock = store.update_lock
    remove = locations.remove_inside
    polling, waiting = threading.Event(), threading.Event()

    def observe(name, *, blocking=False):
        (waiting if blocking else polling).set()
        return lock(name, blocking=blocking)

    def retire(root, name):
        # Hold the journal in place until the launcher has seen the receipt.
        assert waiting.wait(5)
        if interrupted:
            raise OSError("lost coordinator")
        remove(root, name)

    monkeypatch.setattr(store, "update_lock", observe)
    with ThreadPoolExecutor(1) as pool:
        with lock("coordinator"):
            launch = pool.submit(coordinator.before_launch, store)
            launch.add_done_callback(lambda _: waiting.set())
            assert polling.wait(5)
            tx.save(store, journal, tx.MAINTAIN)
            with monkeypatch.context() as m:
                m.setattr(locations, "remove_inside", retire)
                if interrupted:
                    with pytest.raises(OSError, match="lost coordinator"):
                        tx.finish(store, journal, "rolled back")
                else:
                    tx.finish(store, journal, "rolled back")
        launch.result(timeout=5)
    assert not store.transaction.exists()
    assert tx.match(store, request)["error"] == "rolled back"
    assert store.current_version() == OLD


def test_restart_fence_sees_admitted_service_calls_and_terminal_race(server, paths, monkeypatch):
    from client import launcher

    with server.changing_request("terminal/open"):
        assert not launcher.shutdown(paths, reason="restart")["stopping"]
    assert server.runtime.accepting
    original = server.runtime.busy_with

    def between_looks():
        result = original()
        service = server.runtime.services["terminals"]
        monkeypatch.setattr(service, "busy_with", lambda: {"terminals": ["opening"]})
        return result

    monkeypatch.setattr(server.runtime, "busy_with", between_looks)
    assert not launcher.shutdown(paths, reason="restart")["stopping"]
    assert server.runtime.accepting and not server.stopping.is_set()


def test_development_status_uses_protocol_without_any_network(server, paths, monkeypatch):
    monkeypatch.setattr(releases, "newest", lambda *_: pytest.fail("checked a dev release"))
    client = Connection(paths)
    assert "updates" in client.hello()["features"]
    status = client.call(dict(message="server/update", action="status"))
    assert not status["installed"] and not status["engine"]["available"]
    for action in ("check", "apply"):
        with pytest.raises(ProtocolError, match="development checkout"):
            client.call(dict(message="server/update", action=action))


@pytest.mark.parametrize("phase", tx.BEFORE_MAINTENANCE)
def test_relaunch_can_retire_a_broken_stage_before_home_maintenance(update, paths, monkeypatch, phase):
    store, request, archive = update
    external = paths.home.parent / "external"
    paths = paths.for_server(custody=external)
    journal = tx.prepare(store, paths, request, digest(archive))
    tx.save(store, journal, phase, prepared_at=0)
    (store.release(NEW) / "release.json").unlink()
    original = store.release(OLD)
    monkeypatch.setattr(locations, "release_folder", lambda: original)
    monkeypatch.setattr(coordinator.services, "separate_update", None)

    def recover(argv, *, env, **kw):
        assert argv[0].startswith(str(original))
        assert argv[-2:] == ["recover", "operation"]
        assert env["ZERO_CUSTODY_DIR"] == str(external)
        coordinator.run(store, paths, None, request["operation_id"], recovering=True)
        return SimpleNamespace(poll=lambda: 0)

    monkeypatch.setattr(coordinator.subprocess, "Popen", recover)
    coordinator.before_launch(store)
    assert tx.pending(store) is None and store.current_version() == OLD
    assert tx.match(store, request)["phase"] == "failed"
    store.collect_pending()
    assert not store.release(NEW).exists()


@pytest.mark.parametrize("phase", [tx.PREPARED, tx.MAINTAIN])
def test_identity_failure_preserves_a_possible_swap(update, paths, monkeypatch, phase):
    store, request, archive = update
    journal = tx.prepare(store, paths, request, digest(archive))
    tx.save(store, journal, phase)
    monkeypatch.setattr(locations, "release_folder", lambda: store.release(NEW))
    changed = paths.for_server(custody=paths.home.parent / "unexpected")
    if phase == tx.PREPARED:
        coordinator.run(store, changed, None, "operation", recovering=False)
        assert tx.pending(store) is None and "custody" in tx.match(store, request)["error"]
    else:
        with pytest.raises(InstallError, match="custody"):
            coordinator.run(store, changed, None, "operation", recovering=True)
        assert tx.pending(store)["phase"] == phase


def test_collection_retries_retired_and_unregistered_generations(update, paths, monkeypatch):
    from installation import install_folder

    store, request, archive = update
    journal = tx.prepare(store, paths, request, digest(archive))
    store.tidy(set())
    assert store.release(NEW).exists()
    tx.finish(store, journal, "busy")
    # A Windows move can complete while deletion fails. The recorded name
    # and directory identity must survive a fresh store instance.
    old = store.owned_paths(NEW, store.ownership()[NEW])[1]
    with monkeypatch.context() as m:
        def denied(paths, *, moves, **kwargs):
            assert paths == [store.release(NEW)]
            detached = paths[0].rename(moves[paths[0]])
            # Simulate a partial deletion, including the marker itself.
            (detached / (install_folder.OWNED_PREFIX + store.ownership()[NEW]["token"])).rmdir()
            raise PermissionError()
        m.setattr(install_folder.native, "retire", denied)
        with pytest.raises(PermissionError):
            store.collect_pending()
    store = install_folder.InstallFolder(store.path)
    assert old.is_dir() and NEW in store.ownership()
    store.collect_pending()
    assert not old.exists() and not store.release(NEW).exists()
    assert NEW not in store.ownership()
    # Uninstall also owns an interrupted second publication.
    store.place(store.unpack(archive), NEW)
    store.uninstall(lambda: None)
    assert not store.path.exists()


def test_incompatible_release_never_enters_versions(update, paths, monkeypatch):
    store, request, archive = update
    def incompatible(*args):
        raise InstallError("incompatible")
    monkeypatch.setattr(tx, "compatible", incompatible)
    with pytest.raises(InstallError, match="incompatible"):
        tx.prepare(store, paths, request, digest(archive))
    assert not store.release(NEW).exists() and not tx.pending(store)


def test_rollback_executes_the_previous_generations_own_restart(update, paths, monkeypatch):
    import maintenance
    store, _, _ = update
    commands = []
    monkeypatch.setattr(maintenance.install_folder, "installed", lambda: store)
    monkeypatch.setattr(maintenance.install_folder, "release_folder", lambda: store.release(NEW))
    monkeypatch.setattr(maintenance.subprocess, "run", lambda argv, **kw: commands.append(argv))
    maintenance.Services(paths).restart(OLD, True)
    assert commands[0][-3:] == [str(store.release(OLD) / "zero/maintenance.py"), "restart", "web"]
    (store.release(OLD) / "zero/maintenance.py").write_text("changed", encoding="utf-8")
    with pytest.raises(InstallError, match="No verified"):
        maintenance.Services(paths).restart(OLD, True)
    assert len(commands) == 1


def test_update_has_a_separate_one_shot_launchd_identity(tmp_path, paths, monkeypatch):
    from operating_system.macos import services
    import plistlib

    calls = []
    def launch(args, **kw):
        calls.append(args)
        if args[1] == "bootstrap":
            job = plistlib.loads(Path(args[-1]).read_bytes())
            assert job["LaunchOnlyOnce"] and not job["KeepAlive"]
            assert job["Label"] == "zero-update-run1"
            assert job["EnvironmentVariables"]["ZERO_CUSTODY_DIR"] == str(tmp_path / "external")
    monkeypatch.setattr(services.home_lock, "runtime_dir", lambda: tmp_path)
    monkeypatch.setattr(services.subprocess, "run", launch)
    monkeypatch.setattr(services, "available", lambda: True)
    assert services.separate_update(paths.for_server(custody=tmp_path / "external"), ["maintain"], "run1")
    assert all("http-door" not in str(args) for args in calls)
    assert not Path(calls[-1][-1]).exists()


def test_installed_keychain_identity_and_client_mirror(tmp_path, monkeypatch):
    import operating_system
    import sys
    from operating_system.keyring import keyring_launcher
    from client.local import ClientPaths

    monkeypatch.setattr(operating_system, "SYSTEM", "macos")
    for launcher in ("external", None):
        monkeypatch.setattr(sys, "_zero_launcher", launcher, raising=False)
        for version in (OLD, NEW):
            assert keyring_launcher(tmp_path / "versions" / version / "zero") == str(tmp_path / "launcher/zero")
        assert keyring_launcher(tmp_path / "src") == launcher
    monkeypatch.setenv("ZERO_RELEASES_URL", "https://mirror.test")
    assert ClientPaths(tmp_path).environment()["ZERO_RELEASES_URL"] == "https://mirror.test"


def test_busy_reasons_always_describe_active_work():
    from client import launcher
    for key in ("turns", "model_sign_in", "mcp_sign_in", "observing", "future"):
        assert launcher.busy_text({key: ["one"]}).endswith(" is running")


def test_lock_root_uses_private_native_creation(tmp_path, monkeypatch):
    from operating_system import shared_home_lock as lock

    root = tmp_path / "locks" / "private"
    monkeypatch.setattr(lock.files, "lock_root", lambda: root, raising=False)
    calls = []
    create = lock.files.mkdir

    def mkdir(folder, mode):
        calls.append((folder, mode))
        return create(folder, mode)

    monkeypatch.setattr(lock.files, "mkdir", mkdir)
    assert lock.runtime_dir() == root
    assert calls == [(root, 0o700)]
    assert lock.runtime_dir() == root


@pytest.mark.parametrize("name", ["agent/send", "agent/start"])
def test_deferred_mutations_reserve_both_shutdown_fences(server, paths, monkeypatch, name):
    from client import launcher

    sent = []

    def publish(*args):
        assert server.changing and server.runtime.admitting
        assert not server.runtime.close_if_idle()
        assert not launcher.shutdown(paths, reason="restart")["stopping"]
        return "reply", {"ok": True}

    service = server.runtime.deferred_wait_messages[name]
    monkeypatch.setattr(service, "prepare_deferred_wait", publish)
    send_out = server.send_out

    def capture(conn, key, value, proto):
        if conn is None:
            sent.append(value)
        else:
            send_out(conn, key, value, proto)

    monkeypatch.setattr(server, "send_out", capture)
    server.deferred_wait_service(None, name, {"message": name, "id": "change"}, None, Principal())
    assert sent == [{"ok": True}]
    assert not server.changing and not server.runtime.admitting


def test_newer_desktop_checks_home_with_selected_protocol(update, paths, monkeypatch, tmp_path):
    from apps.http_door import desktop
    from dev.engine_fixture import describe
    from test_install_folder import fake_release

    store, _, _ = update
    newer = fake_release(tmp_path, NEW)
    describe(newer, NEW, shell_revision="next", protocol=99, features=["updates", "future"])
    monkeypatch.setattr(desktop.install_folder, "release_folder", lambda: newer)
    monkeypatch.setattr(desktop.install_folder, "InstallFolder", lambda: store)
    calls = []
    launch = {"session": "bring-this-forward"}

    def execute(argv, **kw):
        assert json.loads(kw["input"]) == launch
        assert all(launch["session"] not in part for part in argv)
        calls.append(argv)
        return SimpleNamespace(stdout=b"{}")

    monkeypatch.setattr(desktop.subprocess, "run", execute)
    monkeypatch.setattr(desktop, "bridge", lambda: ["bridge"])
    selected = store.checked(OLD)
    # An incoming Desktop may require capabilities the selected engine lacks.
    from protocol import version
    monkeypatch.setattr(version, "PROTOCOL", selected["protocol"] + 1)
    monkeypatch.setattr(version, "REQUIRED_FEATURES", ("future",))
    scans = []
    content_hash = desktop.install_folder.content_hash

    def scan(folder):
        scans.append(folder)
        return content_hash(folder)

    monkeypatch.setattr(desktop.install_folder, "content_hash", scan)
    shell = {"kind": "deb", "path": str(tmp_path / "app"), "version": NEW}
    desktop.register(paths, shell, launch)
    assert scans == [store.release(OLD), newer]
    scans.clear()
    desktop.register(paths, shell, launch)
    assert scans == []
    assert calls[-1][-1] == "--startup"
    assert Path(calls[-1][0]).is_relative_to(store.release(OLD))
    assert store.current_version() == OLD
    locations.format_file(paths.home).write_text('{"store_format":123}', encoding="utf-8")
    with pytest.raises(InstallError, match="does not match"):
        desktop.register(paths, shell, launch)
    assert len(calls) == 2
