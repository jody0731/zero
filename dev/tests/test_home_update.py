"""Live layouts, offline one-hop verification, and write boundaries."""

import fcntl
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tomllib
from contextlib import closing

import pytest

from operating_system import home_lock
import home_update
import paths as locations
from datetime import datetime
from uuid import uuid4

from core.entries import Entry
from components.permissions import grants
from components.projects.store import read_project_grants
from core import timeline
from custody import CustodyStore
from dev.evalkit.scripted import ScriptedModel
from server import store
from sessions.log import Log
from test_custody import MemoryKeyring, labels, values
from test_siwc import account_ref, install_account, make_kernel


def tree(top):
    return {str(p.relative_to(top)): (p.stat().st_mode, hashlib.sha256(p.read_bytes()).hexdigest()
                                     if p.is_file() else None) for p in top.rglob("*")}


def earlier_home(paths, *, keyring=None):
    top = paths.home
    paths.make()
    locations.format_file(top).write_text(json.dumps({**locations.home_formats(), "store_format": 13}))
    log = Log(paths.sessions / "sample.jsonl")
    log.append("session", model="scripted", mode="workspace", format=13, settings={
        "mode": "workspace", "network": "web", "workspace": str(top),
    })
    log.append("user", text="Project question", source="cli", inbox="sent")
    log.append("turn_end", outcome="answered", answer="Stored answer", inbox="sent")
    with closing(sqlite3.connect(paths.db)) as db, db:
        db.executescript(store.SCHEMA)
        db.execute("PRAGMA user_version = 13")
        db.execute("INSERT INTO sessions (id,title,source,model,mode,workspace,state,created_at,updated_at)"
                   " VALUES ('saved','Saved title','cli','scripted','ask','/','idle',1,1)")
        db.execute("INSERT INTO inbox (id,session,kind,source,payload,status,created_at,owner_key)"
                   " VALUES ('queued','saved','user','cli','{}','queued',1,'caller:alice')")
    paths.projects.write_text('{"file_format": 1, "projects": {}}')
    (top / "config.toml").write_text('mode = "workspace"\n')
    worktree = paths.worktrees / "sample"
    worktree.mkdir(parents=True)
    (worktree / ".git").write_text("gitdir: /fixture/admin\n")
    credentials = CustodyStore(paths.custody, keyring=keyring)
    kernel = make_kernel(store=credentials)
    # Match the two lock domains of a real new-account exchange.
    with credentials.changing_registration(kernel._unbound_lock_id):
        identifier = install_account(kernel, subject="earlier")
    ref = account_ref(kernel, identifier)
    credentials.save("add", labels(), values("api-secret"))
    _, slots = credentials._snapshot(secrets=True)
    return ref, slots


def test_fresh_and_config_only_stamp_all_current_formats(tmp_path):
    for name in ("fresh", "empty", "configured"):
        top = tmp_path / name
        if name != "fresh":
            top.mkdir()
        if name == "configured":
            for item in locations.USER_FILES:
                path = top / item
                if item in ("skills", "workschemes"):
                    path.mkdir()
                else:
                    path.touch()
        locations.prepare_home(top)
        assert json.loads(locations.format_file(top).read_text()) == {
            "home_format": 1, "store_format": store.FILE_FORMAT, "session_log_format": timeline.LOG_FORMAT,
            "projects_format": 1, "custody_format": 3,
        }
        assert top.stat().st_mode & 0o777 == 0o700


def test_an_admitted_home_cannot_open_another_database(paths, tmp_path):
    admitted = paths.make()
    other = tmp_path / "different" / "state" / "state.sqlite"
    with pytest.raises(ValueError, match="different database"):
        store.Store(other, prepared_home=admitted)
    assert not other.parent.exists()
    with closing(sqlite3.connect(paths.db)) as db:
        db.execute("PRAGMA user_version=8")
    with pytest.raises(ValueError, match="untouched"):
        store.Store(paths.db, prepared_home=admitted)


@pytest.mark.parametrize("event,fields", [
    ("sessions/switch_note", {"to": {"mode": "ask"}}),
    ("sessions/harness_note", {"kind": "switch", "to": {"network": "web"}}),
    ("sessions/switch_note", {"from": {"network": "web"}}),
])
@pytest.mark.parametrize("escaped", [False, True])
def test_admission_skips_ordinary_turns_but_always_checks_authority(paths, monkeypatch, event, fields, escaped):
    paths.make()
    log = Log(paths.sessions / "journal.jsonl")
    log.append("session", model="scripted", mode="workspace")
    log.append("user", text="ordinary message", inbox="t")
    line = json.dumps({"entry": {"type": event, "fields": fields}})
    if escaped:
        line = line.replace("_note", r"_no\u0074e")
    with log.path.open("a") as out:
        out.write(line + "\n")
    parse = json.loads

    def inspected(raw):
        assert b"ordinary message" not in raw
        return parse(raw)

    monkeypatch.setattr(locations.json, "loads", inspected)
    with pytest.raises(ValueError, match="retired"):
        locations.check_session_file(log.path, timeline.LOG_FORMAT)


@pytest.mark.parametrize("damage", [
    "state", "custody", "vault.enc", "vault.json", "siwc.json", "projects.json",
    "default", "auto", "auto+", "bypassPermissions", "broken", "bool", "extra", "missing",
    "database", "old_log", "new_log", "custody_version", "malformed_database",
    "blank_before_old_header", "retired_switch", "fork_staging", "later_switch", "later_fork_switch",
])
def test_boot_refuses_before_any_home_change(paths, damage):
    top = paths.home
    marker = locations.format_file(top)
    if damage in ("broken", "bool", "extra", "missing"):
        spec = locations.home_formats()
        spec["home_format"] = True if damage == "bool" else 1
        if damage == "extra":
            spec["extra"] = 1
        if damage == "missing":
            del spec["custody_format"]
        marker.write_text("{" if damage == "broken" else json.dumps(spec))
    elif damage in ("database", "malformed_database"):
        paths.state.mkdir()
        if damage == "database":
            with closing(sqlite3.connect(paths.db)) as db:
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("PRAGMA user_version=8")
        else:
            paths.db.write_bytes(b"not SQLite")
    elif damage in ("fork_staging", "later_switch", "later_fork_switch"):
        paths.make()
        log = Log(paths.sessions / ("s.jsonl" if damage == "later_switch" else ".s.fork.tmp"))
        log.append("session", model="scripted", mode="workspace")
        if damage == "fork_staging":
            header = json.loads(log.path.read_bytes())
            header["format"] = header["entry"]["fields"]["format"] = 12
            log.path.write_bytes(json.dumps(header).encode() + b"\n")
        else:
            log.append("user", text="Current opening", inbox="t")
            log.append("switch", **{"from": {"mode": "workspace"}, "to": {"mode": "auto+"}})
    elif damage == "blank_before_old_header":
        paths.make()
        log = Log(paths.sessions / "s.jsonl")
        log.append("session", model="scripted", mode="workspace")
        header = json.loads(log.path.read_bytes())
        header["format"] = 12
        log.path.write_bytes(b"\n \t\n" + json.dumps(header).encode() + b"\n")
    elif damage == "retired_switch":
        paths.make()
        with closing(store.Store(paths.db)) as current:
            current.write(lambda db: db.execute(
                "INSERT INTO sessions (id,title,source,model,mode,workspace,state,created_at,updated_at,switch)"
                " VALUES ('s','Test','cli','scripted','workspace','/','idle',1,1,?)", (json.dumps({"mode": "auto+"}),),
            ))
    elif damage == "custody_version":
        paths.custody.mkdir()
        (paths.custody / "auth.json").write_text('{"file_format":2}')
    elif damage in ("old_log", "new_log"):
        paths.sessions.mkdir(parents=True)
        (paths.sessions / "s.jsonl").write_text(json.dumps({"format": 12 if damage == "old_log" else 14}))
    else:
        marker.unlink()
        if damage in ("state", "custody"):
            (top / damage).mkdir()
        elif damage in locations.RETIRED_MODES:
            (top / "config.toml").write_text(f'mode = "{damage}"\n')
        else:
            (top / damage).touch()
    before = tree(top)
    for call in (paths.make, lambda: store.Store(paths.db)):
        with pytest.raises(ValueError, match="zero update --home") as error:
            call()
        assert str(top) in str(error.value)
        assert tree(top) == before


@pytest.mark.parametrize("external", [False, True])
def test_update_preserves_all_slots_database_and_worktree_identity(paths, tmp_path, monkeypatch, external):
    if external:
        tmp_path.chmod(0o700)
        monkeypatch.setenv("ZERO_CUSTODY_DIR", str(tmp_path / "credentials"))
    ref, slots = earlier_home(paths)
    top = paths.home
    worktree = paths.worktrees / "sample"
    identities = [(item, item.stat()) for item in (top, paths.worktrees, worktree, worktree / ".git")]
    before = tree(worktree)
    saved = tree(paths.custody)
    backup = home_update.update(top)
    assert not (backup / "custody").exists()
    assert tree(paths.custody) == saved
    assert backup.stat().st_mode & 0o777 == 0o700
    assert not list(top.glob(".update-staging-*"))
    assert all(os.path.samestat(item.stat(), previous) for item, previous in identities)
    assert tree(worktree) == before
    assert json.loads((paths.custody / "auth.local.json").read_bytes()) == slots
    active = CustodyStore(paths.custody)
    assert active.get_secret(ref)["refresh_token"] == "fixture-refresh"
    assert active.get_secret("service:sample") == values("api-secret")
    assert paths.projects.read_bytes() == (backup / "projects.json").read_bytes()
    header = Log(paths.sessions / "sample.jsonl").records()[0]
    assert header.log_format == header.entry.get("format") == 13
    with locations.readonly_database(paths.db) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (18,)
        assert dict(db.execute("SELECT id,end_seq FROM sessions")) == {"saved": 0, "sample": 3}
        assert db.execute("SELECT title FROM sessions WHERE id='saved'").fetchone() == ("Saved title",)
        assert db.execute("SELECT status FROM inbox WHERE owner_key='caller:alice'").fetchone() == ("queued",)
    snapshot = tree(top)
    assert home_update.update(top) is None
    assert tree(top) == snapshot


@pytest.mark.parametrize("name", ["sample.jsonl", ".child.fork.tmp"])
@pytest.mark.parametrize("damage", [
    b'\n{"format": 10, "entry": {}}\n',
    b'{"type":"session","format":10}\n',
    b'{"seq":1,"format":12,"entry":{"type":"sessions/header","id":"broken"}}\n',
    b'{"seq":1,"format":12,"entry":{"type":"sessions/header","id":"broken","origin":"system",'
    b'"created_at":"not a date"}}\n',
    b'{"seq":1,"format":12,"entry":{"type":"sessions/header","id":"broken","origin":"unknown",'
    b'"created_at":"2026-11-21T10:00:00-05:00"}}\n',
])
def test_update_converts_only_the_verified_header_behind_leading_damage(paths, name, damage):
    earlier_home(paths)
    log = paths.sessions / "sample.jsonl"
    first, tail = log.read_bytes().split(b"\n", 1)
    header = json.loads(first)
    header["entry"]["id"] = timeline.repair_header_id("sample" if name == "sample.jsonl" else "child")
    header["parent"] = 0
    original = damage + json.dumps(header).encode() + b"\n" + tail
    file = paths.sessions / name
    file.write_bytes(original)
    backup = home_update.update(paths.home)
    assert (backup / "state" / "sessions" / name).read_bytes() == original
    assert file.read_bytes().startswith(damage) and file.read_bytes().endswith(tail)
    records = home_update.read_session(file)
    assert records[0].log_format == records[0].entry.get("format") == 13
    assert records[-1].entry.get("answer") == "Stored answer"
    home_update.verify(paths.home)
    paths.make()
    with closing(store.Store(paths.db)):
        assert file.read_bytes().startswith(damage)


def test_staged_sealed_slots_use_live_keyring_account_without_creating_a_key(paths, tmp_path, monkeypatch):
    keyring = MemoryKeyring()
    ref, slots = earlier_home(paths, keyring=keyring)
    previous_sets = keyring.sets
    stage = tmp_path / "staged"
    stage.mkdir(mode=0o700)
    shutil.copytree(paths.custody, stage / "custody")
    calls = []

    def desktop(self):
        calls.append(self.live_custody_dir)
        return keyring

    monkeypatch.setattr(CustodyStore, "_desktop_keyring", desktop)
    original = tree(stage / "custody")
    locations.stamp_home(stage)
    home_update.verify(stage, live_custody_dir=paths.custody)
    assert calls == [paths.custody]
    assert tree(stage / "custody") == original
    assert keyring.sets == previous_sets
    current = CustodyStore(stage / "custody", keyring=keyring)
    assert current._snapshot(secrets=True)[1] == slots
    assert current.get_secret(ref)["access_token"] == "fixture-bearer"


@pytest.mark.parametrize("name", [
    "state", "config.toml", "permissions.toml", "auth.json", "projects.json", "format.json",
])
def test_fault_after_each_install_restores_exact_tree(paths, monkeypatch, name):
    earlier_home(paths)
    if name == "auth.json":
        shutil.rmtree(paths.custody)
    top = paths.home
    (top / "permissions.toml").write_text('[[allow]]\ntool = "bash"\nprefixes = ["git status"]\n')
    before = tree(top)
    previous = paths.worktrees.stat()
    replace = os.replace
    failed = False

    def fail_once(source, destination, **options):
        nonlocal failed
        replace(source, destination, **options)
        live_credential = (name == "auth.json" and destination == name and "dst_dir_fd" in options
                           and os.path.samestat(os.fstat(options["dst_dir_fd"]), paths.custody.stat()))
        if (destination == top / name or live_credential) and not failed:
            failed = True
            raise OSError("injected mid-swap fault")

    monkeypatch.setattr(os, "replace", fail_once)
    with pytest.raises(OSError, match="mid-swap"):
        home_update.update(top)
    assert failed and tree(top) == before
    assert os.path.samestat(paths.worktrees.stat(), previous)


@pytest.mark.parametrize("kind", ["server", "writer", "update"])
def test_busy_home_cannot_be_updated(paths, kind):
    earlier_home(paths)
    before = tree(paths.home)
    lease = {"server": lambda: home_lock.acquire_server_lock(paths),
             "writer": lambda: home_lock.acquire_app_write_lock(paths.home),
             "update": lambda: home_lock.acquire_maintenance_lock(paths)}[kind]
    with lease(), pytest.raises(home_lock.HomeLockBusy):
        home_update.update(paths.home)
    assert tree(paths.home) == before


@pytest.mark.parametrize("damage", [
    "store8", "log12", "custody2", "log", "vault", "keys", "mode", "store", "slots", "missing_log", "foreign_header", "flat_before_old",
])
def test_unsupported_updates_preserve_every_byte(paths, damage):
    earlier_home(paths)
    if damage == "log":
        (paths.sessions / "sample.jsonl").write_text('{"format":11}\n')
    elif damage in ("foreign_header", "flat_before_old"):
        log = paths.sessions / "sample.jsonl"
        first, tail = log.read_bytes().split(b"\n", 1)
        header = json.loads(first)
        header["parent"] = 0
        if damage == "foreign_header":
            header["entry"]["id"] = timeline.repair_header_id("someone-else")
        else:
            header["entry"]["id"] = timeline.repair_header_id("sample")
            header["format"] = header["entry"]["fields"]["format"] = 11
        log.write_bytes(b'{"type":"session","format":10}\n' + json.dumps(header).encode() + b"\n" + tail)
    elif damage == "keys":
        (paths.home / "keys").with_suffix(".toml").touch()
    elif damage == "vault":
        (paths.home / "vault.enc").touch()
    elif damage == "mode":
        (paths.home / "config.toml").write_text('mode = "auto+"\n')
    elif damage == "missing_log":
        with closing(sqlite3.connect(paths.db)) as db, db:
            db.execute("UPDATE sessions SET log_seq=5 WHERE id='saved'")
    elif damage in ("store", "store8"):
        with closing(sqlite3.connect(paths.db)) as db:
            db.execute("PRAGMA user_version=8" if damage == "store8" else "PRAGMA user_version=7")
    elif damage == "log12":
        log = paths.sessions / "sample.jsonl"
        first, tail = log.read_bytes().split(b"\n", 1)
        header = json.loads(first)
        header["format"] = header["entry"]["fields"]["format"] = 12
        log.write_bytes(json.dumps(header).encode() + b"\n" + tail)
    elif damage == "custody2":
        registry = paths.custody / "auth.json"
        registry.write_text(json.dumps({**json.loads(registry.read_bytes()), "file_format": 2}))
    else:
        (paths.custody / "auth.local.json").write_text('{"file_format":2,"slots":{}}')
    before = tree(paths.home)
    error = subprocess.CalledProcessError if damage in ("missing_log", "slots") else (ValueError, home_update.custody.CustodyError)
    with pytest.raises(error):
        home_update.update(paths.home)
    assert tree(paths.home) == before


@pytest.mark.parametrize("checkpoint", ["before_open", "during_copy", "truncate", "restart"])
@pytest.mark.parametrize("open_store", [False, True])
def test_read_only_check_survives_concurrent_last_writer_close(paths, monkeypatch, checkpoint, open_store):
    paths.make()
    with closing(store.Store(paths.db)):
        pass
    wal = paths.db.with_name(paths.db.name + "-wal")
    with closing(sqlite3.connect(paths.db)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        writer.execute("PRAGMA user_version=8")
        assert wal.stat().st_size > 0
        previous = locations.Path.open

        def close_before_open(path, *args, **kwargs):
            if path == wal:
                writer.close()
                assert not wal.exists()
            return previous(path, *args, **kwargs)

        copy = shutil.copyfile

        checkpointed = None

        def close_after_database_copy(source, destination, **kwargs):
            nonlocal checkpointed
            result = copy(source, destination, **kwargs)
            if source == paths.db and checkpointed is None:
                if checkpoint == "during_copy":
                    writer.close()
                    assert not wal.exists()
                else:
                    before = wal.stat()
                    assert writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone() == (0, 0, 0)
                    assert os.path.samestat(before, wal.stat()) and wal.stat().st_size == 0
                    if checkpoint == "restart":
                        writer.execute("PRAGMA application_id=17")
                        assert wal.stat().st_size
                checkpointed = tree(paths.home)
            return result

        if checkpoint == "before_open":
            monkeypatch.setattr(locations.Path, "open", close_before_open)
        else:
            monkeypatch.setattr(shutil, "copyfile", close_after_database_copy)
        with pytest.raises(ValueError, match="database format 8"):
            if open_store:
                with closing(store.Store(paths.db)):
                    pass
            else:
                paths.make()
        if checkpoint != "before_open":
            assert checkpointed is not None and tree(paths.home) == checkpointed
        if checkpoint in ("before_open", "during_copy"):
            assert not wal.exists() and not paths.db.with_name(paths.db.name + "-shm").exists()


def test_active_wal_refused_without_opening_live_side_files(paths):
    paths.state.mkdir()
    with closing(sqlite3.connect(paths.db)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA wal_autocheckpoint=0")
        db.execute("PRAGMA user_version=13")
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        db.execute("PRAGMA user_version=8")
        before = tree(paths.home)
        assert before["state/state.sqlite-wal"]
        for call in (paths.make, lambda: store.Store(paths.db), lambda: store.Store(paths.state / "store.db")):
            with pytest.raises(ValueError, match="database format 8"):
                call()
            assert tree(paths.home) == before


@pytest.mark.parametrize("cut_after", [
    "state", "format.json", "rollback-config.toml", "rollback-state", "first-auth.json",
])
def test_interrupted_swap_is_blocked_on_boot_then_recovered_by_update(paths, tmp_path, cut_after):
    ref, _ = earlier_home(paths)
    first_save = cut_after == "first-auth.json"
    if first_save:
        shutil.rmtree(paths.custody)
        cut_after = "auth.json"
    top = paths.home
    before = tree(top)
    identity = paths.worktrees.stat()
    program = """
import os
import sys
from pathlib import Path

sys.path.insert(0, sys.argv[1])
import home_update

top = Path(sys.argv[2])
replace = os.replace

rolling_back = False

def stop_after_swap(source, destination, **options):
    global rolling_back
    replace(source, destination, **options)
    if "dst_dir_fd" in options:
        if destination != "auth.json" or not os.path.samestat(
            os.fstat(options["dst_dir_fd"]), (top / "custody").stat()
        ):
            return
    elif Path(destination).parent == top:
        destination = Path(destination).name
    else:
        return
    if not rolling_back and destination == "format.json" and sys.argv[3].startswith("rollback-"):
        rolling_back = True
        raise OSError("fault after publication")
    if ("rollback-" if rolling_back else "") + destination == sys.argv[3]:
        os._exit(73)

os.replace = stop_after_swap
home_update.update(top)
"""
    result = subprocess.run([sys.executable, "-I", "-B", "-c", program, home_update.ROOT, top, cut_after],
                            cwd=tmp_path, timeout=25)
    assert result.returncode == 73
    interrupted = tree(top)
    if cut_after.startswith("rollback-"):
        assert locations.read_document(paths.custody / "auth.json")["file_format"] == 3
    with pytest.raises(ValueError, match="interrupted update"):
        paths.make()
    assert tree(top) == interrupted
    if cut_after == "auth.json":
        # A peer can acknowledge a save as soon as the final registry is public.
        CustodyStore(paths.custody).save("add", labels("service:peer"), values("peer-secret"))
    backup = home_update.update(top)
    if cut_after == "auth.json":
        assert CustodyStore(paths.custody).get_secret("service:peer") == values("peer-secret")
    assert tree(backup) == {name: value for name, value in before.items()
                            if name.split("/")[0] in home_update.destinations(top).keys() - {"custody"}}
    assert not list(top.glob(".update-staging-*"))
    assert list(top.glob(".backup-*")) == [backup]
    assert os.path.samestat(identity, paths.worktrees.stat())
    if first_save:
        assert not (backup / "custody").exists()
        home_update.verify(top)
    else:
        assert CustodyStore(paths.custody).get_secret(ref)["refresh_token"] == "fixture-refresh"


@pytest.mark.parametrize("operation", ["refresh", "unbound"])
def test_shared_custody_cutover_excludes_in_flight_exchange(paths, tmp_path, monkeypatch, operation):
    tmp_path.chmod(0o700)
    monkeypatch.setenv("ZERO_CUSTODY_DIR", str(tmp_path / "shared"))
    ref, _ = earlier_home(paths)
    peer = CustodyStore(paths.custody)
    identifier = ref.split(":")[-1] if operation == "refresh" else make_kernel(store=peer)._unbound_lock_id
    before = tree(paths.home), tree(paths.custody)
    with peer.changing_registration(identifier):
        with pytest.raises(home_update.custody.CustodyError, match="Another writer"):
            home_update.update(paths.home)
    assert before == (tree(paths.home), tree(paths.custody))
    lock = paths.custody / home_update.custody.LOCKS_DIR / (identifier + ".lock")
    publish = home_update.publish

    def check_exclusion(*args):
        with lock.open("rb") as writer, pytest.raises(BlockingIOError):
            fcntl.flock(writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return publish(*args)

    monkeypatch.setattr(home_update, "publish", check_exclusion)
    home_update.update(paths.home)
    assert peer.get_secret(ref)["refresh_token"] == "fixture-refresh"


@pytest.mark.parametrize("directory_exists", [False, True])
def test_shared_first_credential_created_after_doctor_blocks_publication(paths, tmp_path, monkeypatch,
                                                                       directory_exists):
    shared = tmp_path / "shared"
    monkeypatch.setenv("ZERO_CUSTODY_DIR", str(shared))
    tmp_path.chmod(0o700)
    earlier_home(paths)
    peer = tmp_path / "peer"
    shared.rename(peer)
    if directory_exists:
        shared.mkdir(mode=0o700)
    original = tree(paths.home)
    doctor = home_update.run_doctor

    def first_save(staged, live):
        doctor(staged, live)
        assert live == shared and not (shared / "auth.json").exists()
        shutil.copytree(peer, shared, dirs_exist_ok=True)

    with monkeypatch.context() as racing:
        racing.setattr(home_update, "run_doctor", first_save)
        with pytest.raises(ValueError, match="credentials changed"):
            home_update.update(paths.home)
    assert tree(paths.home) == original and tree(shared) == tree(peer)
    home_update.update(paths.home)
    home_update.verify(paths.home)
    assert CustodyStore(shared).get_secret("service:sample") == values("api-secret")


@pytest.mark.parametrize("directory_exists", [False, True])
@pytest.mark.parametrize("fail", [False, True])
def test_first_save_waits_for_registry_publication_or_exact_rollback(
    paths, tmp_path, monkeypatch, fail, directory_exists,
):
    shared = tmp_path / "shared"
    tmp_path.chmod(0o700)
    monkeypatch.setenv("ZERO_CUSTODY_DIR", str(shared))
    earlier_home(paths)
    shutil.rmtree(shared)
    if directory_exists:
        shared.mkdir(mode=0o700)
    before = tree(paths.home)
    publish = home_update.publish
    replace = os.replace

    def exclusive(*args):
        with (shared / home_update.custody.LOCK_FILE).open("rb") as writer, pytest.raises(BlockingIOError):
            fcntl.flock(writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return publish(*args)

    def interrupt(source, destination, **options):
        replace(source, destination, **options)
        if destination == "auth.json" and os.path.samestat(os.fstat(options["dst_dir_fd"]), shared.stat()):
            raise OSError("first publication fault")

    monkeypatch.setattr(home_update, "publish", exclusive)
    if fail:
        monkeypatch.setattr(os, "replace", interrupt)
        with pytest.raises(OSError, match="first publication fault"):
            home_update.update(paths.home)
        assert shared.exists() is directory_exists
        assert tree(paths.home) == before and tree(shared) == {}
    else:
        home_update.update(paths.home)
        # A delayed first writer rechecks the registry under this lock.
        assert locations.read_document(shared / "auth.json")["file_format"] == 3
        assert not (shared / "auth.local.json").exists()
        credentials = CustodyStore(shared)
        credentials.save("add", labels(), values("first"))
        assert credentials.get_secret("service:sample") == values("first")
        home_update.verify(paths.home)


@pytest.mark.parametrize("registration", [False, True])
def test_rollback_preserves_a_new_lock_already_opened_by_a_peer(tmp_path, registration):
    folder = tmp_path / "shared"
    folder.mkdir(mode=0o700)
    credentials = CustodyStore(folder)
    identifier = "b" * 64
    lock = (folder / home_update.custody.LOCKS_DIR / (identifier + ".lock") if registration
            else folder / home_update.custody.LOCK_FILE)
    with pytest.raises(OSError, match="publication stopped"):
        with credentials.update_lock([identifier] if registration else []):
            waiter = lock.open("r+b")
            with pytest.raises(BlockingIOError):
                fcntl.flock(waiter, fcntl.LOCK_EX | fcntl.LOCK_NB)
            raise OSError("publication stopped")
    with waiter:
        assert os.path.samestat(lock.stat(), os.fstat(waiter.fileno()))
        fcntl.flock(waiter, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(home_update.custody.CustodyError, match="Another writer"):
            with credentials.update_lock([identifier] if registration else []):
                pytest.fail("a second writer acquired the same lock")


def test_first_registry_reserves_keyring_without_creating_a_key_until_save(paths, monkeypatch):
    earlier_home(paths)
    shutil.rmtree(paths.custody)
    keyring = MemoryKeyring()
    monkeypatch.setattr(CustodyStore, "_desktop_keyring", lambda self: keyring)
    home_update.update(paths.home)
    assert CustodyStore(paths.custody).registry() == home_update.custody.empty_registry("keyring")
    assert not (paths.custody / "auth.sealed").exists()
    assert keyring.sets == 0
    keyring.locked = True
    with pytest.raises(home_update.custody.CustodyLockedError):
        CustodyStore(paths.custody).save("add", labels(), values("first"))
    assert keyring.sets == 0 and not (paths.custody / "auth.local.json").exists()
    keyring.locked = False
    CustodyStore(paths.custody).save("add", labels(), values("first"))
    assert keyring.sets == 1 and (paths.custody / "auth.sealed").is_file()
    assert CustodyStore(paths.custody).get_secret("service:sample") == values("first")


@pytest.mark.parametrize("existing_locks", [False, True])
def test_failed_update_after_cancelled_first_login_restores_missing_locks(paths, monkeypatch, existing_locks):
    earlier_home(paths)
    shutil.rmtree(paths.custody)
    credentials = CustodyStore(paths.custody)
    kernel = make_kernel(store=credentials)
    kernel.start_registration(new_account=True)
    registry = credentials.registry()
    if existing_locks:
        with credentials.changing_registration("0" * 64):
            pass
    before = tree(paths.home)
    replace = os.replace

    def interrupt(source, destination, **options):
        replace(source, destination, **options)
        if destination == paths.home / "format.json" and ".backup-" not in str(source):
            raise OSError("interrupted after login cancellation")

    with monkeypatch.context() as fault:
        fault.setattr(os, "replace", interrupt)
        with pytest.raises(OSError, match="after login cancellation"):
            home_update.update(paths.home)
    assert tree(paths.home) == before
    home_update.update(paths.home)
    assert credentials.registry()["providers"] == registry["providers"]


def test_shared_custody_detects_a_save_after_staging_and_excludes_writers_at_commit(
    paths, tmp_path, monkeypatch,
):
    tmp_path.chmod(0o700)
    shared = tmp_path / "shared"
    monkeypatch.setenv("ZERO_CUSTODY_DIR", str(shared))
    ref, _ = earlier_home(paths)
    before = tree(paths.home)
    lock = shared / home_update.custody.LOCK_FILE
    previous = lock.stat()
    directory = shared.stat()
    doctor = home_update.run_doctor

    def save_after_copy(staged, live):
        doctor(staged, live)
        with lock.open("rb") as writer:
            fcntl.flock(writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
            payload = shared / "auth.local.json"
            old = json.loads(payload.read_bytes())
            slot = locations.read_document(shared / "auth.json")["entries"][ref]["slot_id"]
            old[slot]["refresh_token"] = "acknowledged-refresh"
            payload.write_text(json.dumps(old))

    with monkeypatch.context() as racing:
        racing.setattr(home_update, "run_doctor", save_after_copy)
        with pytest.raises(ValueError, match="credentials changed"):
            home_update.update(paths.home)
    assert tree(paths.home) == before
    with lock.open("rb") as writer:
        fcntl.flock(writer, fcntl.LOCK_EX)
        with pytest.raises(home_update.custody.CustodyError, match="Another writer"):
            home_update.update(paths.home)
    assert tree(paths.home) == before

    publish = home_update.publish

    def check_exclusion(*args):
        with lock.open("rb") as writer, pytest.raises(BlockingIOError):
            fcntl.flock(writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return publish(*args)

    with monkeypatch.context() as guarded:
        guarded.setattr(home_update, "publish", check_exclusion)
        backup = home_update.update(paths.home)
    assert os.path.samestat(directory, shared.stat()) and os.path.samestat(previous, lock.stat())
    assert CustodyStore(shared).get_secret(ref)["refresh_token"] == "acknowledged-refresh"
    assert not (backup / "custody").exists()

    # A second old home and a fresh one can independently use the current shared registry.
    current = tree(shared)
    other = tmp_path / "other"
    other.mkdir()
    monkeypatch.setenv("ZERO_HOME", str(other))
    shutil.copytree(backup / "state", other / "state")
    second_backup = home_update.update(other)
    assert not (second_backup / "custody").exists()
    assert locations.check_home(other)
    fresh = tmp_path / "fresh"
    monkeypatch.setenv("ZERO_HOME", str(fresh))
    locations.Paths().make()
    assert locations.check_home(fresh)
    assert tree(shared) == current


def test_peer_can_upgrade_the_other_homes_default_custody_first(paths, tmp_path, monkeypatch):
    owner = paths.home
    ref, _ = earlier_home(paths)
    shared = owner / "custody"
    peer = tmp_path / "peer"
    peer.mkdir(mode=0o700)
    shutil.copytree(owner / "state", peer / "state")
    with monkeypatch.context() as other:
        other.setenv("ZERO_HOME", str(peer))
        other.setenv("ZERO_CUSTODY_DIR", str(shared))
        first_backup = home_update.update(peer)
        assert not (first_backup / "custody").exists()
    assert locations.read_document(shared / "auth.json")["file_format"] == 3
    before = tree(shared)
    second_backup = home_update.update(owner)
    assert not (second_backup / "custody").exists()
    assert tree(shared) == before
    home_update.verify(owner)
    assert CustodyStore(shared).get_secret(ref)["refresh_token"] == "fixture-refresh"


def test_pending_disconnect_survives_update(paths):
    ref, _ = earlier_home(paths)
    registry_path = paths.custody / "auth.json"
    token_path = paths.custody / "auth.local.json"
    registry = json.loads(registry_path.read_bytes())
    tokens = json.loads(token_path.read_bytes())
    row = registry["entries"][ref]
    slot = row["slot_id"]
    registry["providers"][row["portable_identity"]["provider"]]["active_ref_id"] = None
    row.update(slot_id=None, parts=[])
    row["auth_state"].update(disconnect_pending=True,
                             has_refresh=False, expires_at=None, refresh_at=None, revocation_status="pending")
    registry = home_update.custody.queue_revocation(
        registry, row, slot, "refresh_token", row["portable_identity"]["registration_id"],
    )
    tokens[slot] = {"refresh_token": "queued-token"}
    registry_path.write_text(json.dumps(registry))
    token_path.write_text(json.dumps(tokens))
    home_update.update(paths.home)
    saved = json.loads(registry_path.read_bytes())
    pending, = saved["pending_revocations"]
    assert pending["registration_id"] == saved["signing_out_owner"] == row["portable_identity"]["registration_id"]
    assert saved["revocable_tokens"][pending["revocation_id"]]["slot_id"] == slot
    assert json.loads(token_path.read_bytes())[slot] == {"refresh_token": "queued-token"}


WORKSCHEME_SCHEMA = """
CREATE TABLE IF NOT EXISTS workscheme_runs (
    session TEXT PRIMARY KEY REFERENCES sessions(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    scope TEXT NOT NULL,
    path TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    workspace TEXT,
    args_json TEXT NOT NULL DEFAULT '{}',
    ceiling_json TEXT,
    commissioned_by_json TEXT,
    project_id TEXT,
    owner_key TEXT NOT NULL DEFAULT '',
    request_id TEXT,
    request_digest TEXT,
    status TEXT NOT NULL,
    outcome TEXT,
    result_json TEXT,
    error TEXT,
    elapsed_seconds REAL,
    started_at REAL NOT NULL,
    ended_at REAL
);
CREATE INDEX IF NOT EXISTS workscheme_runs_request ON workscheme_runs (owner_key, request_id);
CREATE TABLE IF NOT EXISTS workscheme_children (
    session TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    child_session TEXT NOT NULL,
    step_key TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (session, child_session)
);
CREATE INDEX IF NOT EXISTS workscheme_children_by_child ON workscheme_children (child_session);
"""


def historical_event(event, **fields):
    return Entry("workschemes/" + event, id=uuid4().hex, origin="system",
                 created_at=datetime.now().astimezone().isoformat(), fields=fields)


def workscheme_start():
    return historical_event(
        "started", name="sample", scope="user", path="sample.py", sha256="1" * 64,
        args={"network": "web"}, ceiling={"max_network": "web"},
    )


def test_update_converts_only_retired_network_authority_in_config_database_and_log(paths):
    earlier_home(paths)
    config = paths.home / "config.toml"
    original = (
        'network = "web" # network = "web"\n'
        'model = "web"\n'
        'literal = \'network = "web"\'\n'
        '[custom]\nnetwork = "web"\nmax_network = "web"\n'
        '[http_door]\n'
        "max_network = 'web'\n"
        'tokens = [{ max_network = "web" }]\n'
        'scoped_tokens = [{ name = "web", max_network = "web" }, { max_network = "off" }]\n'
    )
    config.write_text(original)
    with closing(sqlite3.connect(paths.db)) as db, db:
        db.executescript(WORKSCHEME_SCHEMA)
        db.execute("INSERT INTO workscheme_runs "
                   "(session, name, scope, path, sha256, ceiling_json, status, started_at) "
                   "VALUES ('saved', 'sample', 'user', 'sample.py', ?, ?, 'completed', 1)",
                   ("1" * 64, json.dumps({"max_network": "web"})))
        db.execute("UPDATE sessions SET network='web', switch=?, pins=? WHERE id='saved'",
                   (json.dumps({"network": "web", "model": "web"}),
                    json.dumps({"ceiling": {"network": "web"}})))
    log = paths.sessions / "sample.jsonl"
    first, tail = log.read_bytes().split(b"\n", 1)
    raw = json.loads(first)
    raw["format"] = raw["entry"]["fields"]["format"] = timeline.LOG_FORMAT
    log.write_bytes(json.dumps(raw).encode() + b"\n" + tail)
    current = Log(log)
    current.append(workscheme_start())
    current.append("switch", **{"from": {"network": "web"}, "to": {"network": "off"}})
    current.append("switch", **{"from": {"network": "off"}, "to": {"network": "web"}})
    current.append("user", text='{"network": "web"}', source="web", inbox="next")
    log.write_bytes(first + b"\n" + log.read_bytes().split(b"\n", 1)[1])
    before = log.read_bytes()
    backup = home_update.update(paths.home)
    assert (backup / "config.toml").read_text() == original
    assert (backup / "state" / "sessions" / log.name).read_bytes() == before
    assert config.read_text().startswith('network = "on" # network = "web"')
    settings = tomllib.loads(config.read_text())
    assert settings["model"] == "web" and settings["literal"] == 'network = "web"'
    assert settings["custom"] == {"network": "web", "max_network": "web"}
    assert settings["http_door"] == {"tokens": [{"max_network": "web"}]}
    with locations.readonly_database(paths.db) as db:
        network, pending, pins = db.execute(
            "SELECT network, switch, pins FROM sessions WHERE id='saved'"
        ).fetchone()
        assert network == "on"
        assert json.loads(pending) == {"network": "on", "model": "web"}
        assert json.loads(pins) == {"ceiling": {"network": "on"}}
        assert home_update.tables(db).isdisjoint({"workscheme_runs", "workscheme_children"})
    records = Log(log).records()
    assert records[-4].entry.get("payload")["ceiling"]["max_network"] == "on"
    assert records[-4].entry.get("payload")["args"]["network"] == "web"
    assert records[0].entry.get("settings")["network"] == "on"
    assert records[-3].entry.get("from")["network"] == "on"
    assert records[-2].entry.get("to")["network"] == "on"
    assert records[-1].entry.get("source") == "web"
    assert records[-1].entry.get("text") == '{"network": "web"}'
    assert home_update.update(paths.home) is None


def test_update_preserves_custom_network_and_removes_scoped_token_tables(tmp_path):
    top = tmp_path / "unmarked"
    top.mkdir(mode=0o700)
    config = top / "config.toml"
    custom = '[custom]\n"network" = "web"\n'
    config.write_text(custom)
    assert not locations.check_home(top)
    assert not home_update.needs_config_update(top)
    config.write_text(custom + '[http_door.scoped_tokens.reader]\nmax_network = "web"\n')
    home_update.update(top)
    assert config.read_text() == custom
    assert locations.check_home(top)


@pytest.mark.parametrize("door", [
    '[http_door]\nport = 5242\nmax_mode = "ask"\nscoped_tokens = [\n{ token = "fixture" }\n]\n',
    'http_door.port = 5242\n[[http_door.scoped_tokens]]\ntoken = "fixture"\n',
    'http_door = { port = 5242, max_network = "on", scoped_tokens = { A = "fixture" } }\n',
])
def test_retired_http_settings_survive_only_in_backup(paths, door):
    paths.make()
    config = paths.home / "config.toml"
    keep = 'model = """a\n[http_door]\nmax_network = on\n"""\n# application\n'
    source = keep + door + '[extension]\nscoped_tokens = ["custom"]\n'
    config.write_text(source)
    with pytest.raises(ValueError, match="retired HTTP"):
        locations.check_home(paths.home)
    backup = home_update.update(paths.home)
    assert (backup / "config.toml").read_text() == source
    result = config.read_text()
    assert result.startswith(keep)
    assert "fixture" not in result
    assert tomllib.loads(result) == {
        **tomllib.loads(keep), "http_door": {"port": 5242}, "extension": {"scoped_tokens": ["custom"]},
    }
    assert home_update.update(paths.home) is None


def queued_payload(place):
    payload = {
        "text": 'Keep {"network":"web"} unchanged',
        "request_hash": "a" * 64,
        "metadata": {"network": "web", "max_network": "web"},
    }
    if place == "caller":
        payload["ceiling"] = {"max_network": "web"}
    else:
        payload["continuation_overrides"] = {"fields": {"network": "web"}}
    return payload


@pytest.mark.parametrize("place", ["caller", "continuation"])
def test_queued_authority_survives_update_execution_and_restart(paths, make_runtime, place):
    earlier_home(paths)
    original = queued_payload(place)
    with closing(sqlite3.connect(paths.db)) as db, db:
        db.execute("UPDATE inbox SET payload=? WHERE id='queued'", (json.dumps(original),))
        if place == "continuation":
            db.execute("UPDATE sessions SET network='off' WHERE id='saved'")
    home_update.update(paths.home)
    expected = queued_payload(place)
    if place == "caller":
        expected["ceiling"]["max_network"] = "on"
    else:
        expected["continuation_overrides"]["fields"]["network"] = "on"
    for attempt in range(2):
        assert locations.check_home(paths.home)
        replies = [{"content": "Delivered"}] if attempt == 0 else []
        runtime = make_runtime({"Saved title": ScriptedModel(replies)})
        runtime.start()
        try:
            assert runtime.wait(timeout=5)
            row = runtime.store.inbox_row("queued", owner_key="caller:alice")
            assert json.loads(row["payload"]) == expected
            assert row["status"] == "done"
            assert runtime.store.session("saved")["network"] == "on"
            records = Log(paths.sessions / "saved.jsonl").records()
            messages = [r.entry for r in records if r.entry.type == "chat/user_message"]
            ends = [r.entry for r in records if r.entry.type == "sessions/turn_end"]
            assert [entry.get("text") for entry in messages] == [original["text"]]
            assert [entry.get("answer") for entry in ends] == ["Delivered"]
        finally:
            runtime.stop(timeout=5)


@pytest.mark.parametrize("place", [
    "config", "ceiling", "row", "pending", "pins", "header", "switch", "switch_from",
    "caller", "continuation", "journal", "journal_switch", "journal_pins",
])
def test_current_home_rejects_retired_network_before_writing(paths, place):
    paths.make()
    if place in ("config", "ceiling"):
        (paths.home / "config.toml").write_text(
            'network = "web"\n' if place == "config" else '[http_door]\nmax_network = "web"\n'
        )
    elif place.startswith("journal"):
        row = {
            "network": "web" if place == "journal" else "on",
            "switch": json.dumps({"network": "web" if place == "journal_switch" else "off"}),
            "pins": {"ceiling": {"network": "web" if place == "journal_pins" else "on"}},
        }
        paths.worktrees_journal.write_text(json.dumps({"entries": {"item": {"session_row": row}}}))
    elif place in ("row", "pending", "pins", "caller", "continuation"):
        with closing(store.Store(paths.db)) as current:
            current.write(lambda db: db.execute(
                "INSERT INTO sessions (id,title,source,model,mode,workspace,state,created_at,updated_at,"
                "network,switch,pins) VALUES ('s','Title','cli','scripted','workspace','/','idle',1,1,?,?,?)",
                ("web" if place == "row" else "on",
                 json.dumps({"network": "web"}) if place == "pending" else None,
                 json.dumps({"ceiling": {"network": "web"}}) if place == "pins" else None),
            ))
            if place in ("caller", "continuation"):
                current.write(lambda db: db.execute(
                    "INSERT INTO inbox (id,session,kind,source,payload,status,created_at)"
                    " VALUES ('queued','s','user','cli',?,'queued',1)",
                    (json.dumps(queued_payload(place)),),
                ))
    else:
        log = Log(paths.sessions / "s.jsonl")
        log.append("session", model="scripted", mode="workspace",
                   settings={"network": "web" if place == "header" else "on"})
        if place == "switch_from":
            log.append("switch", **{"from": {"network": "web"}, "to": {"network": "on"}})
        if place == "switch":
            log.append("switch", **{"from": {"network": "on"}, "to": {"network": "web"}})
    before = tree(paths.home)
    with pytest.raises(ValueError, match="retired HTTP" if place == "ceiling" else "retired network"):
        paths.make()
    assert tree(paths.home) == before


@pytest.mark.parametrize("literal", ['"web"', r'"\u0077eb"', '"""web"""'])
def test_update_stages_a_config_only_home_with_retired_network(tmp_path, literal):
    top = tmp_path / "unmarked"
    top.mkdir(mode=0o700)
    config = top / "config.toml"
    original = f"network = {literal}\n"
    config.write_text(original)
    backup = home_update.update(top)
    assert config.read_text() == 'network = "on"\n'
    assert (backup / "config.toml").read_text() == original
    assert home_update.update(top) is None


@pytest.mark.parametrize("database", [True, False])
def test_store_13_updates_web_authority_without_rewriting_history(paths, database):
    paths.make()
    marker = locations.format_file(paths.home)
    marker.write_text(json.dumps({**locations.home_formats(), "store_format": 13}))
    if database:
        with closing(sqlite3.connect(paths.db)) as db, db:
            db.executescript(store.SCHEMA)
            db.execute("PRAGMA user_version = 13")
            db.execute("INSERT INTO sessions (id,title,source,model,mode,network,workspace,state,"
                       "created_at,updated_at,pins) VALUES ('s','web','cli','scripted','ask',"
                       "'web','/','idle',1,1,?)", (json.dumps({"ceiling": {"max_network": "web"}}),))
    log = Log(paths.sessions / "s.jsonl")
    log.append("session", model="scripted", mode="ask", settings={"network": "web"})
    log.append("switch", **{"from": {"network": "off"}, "to": {"network": "web"}})
    log.append(workscheme_start())
    log.append("user", source="web", text='{"network": "web"}')
    before = log.path.read_bytes()
    backup = home_update.update(paths.home)
    assert (backup / "state" / "sessions" / log.path.name).read_bytes() == before
    assert json.loads(marker.read_text()) == locations.home_formats()
    with locations.readonly_database(paths.db) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (store.FILE_FORMAT,)
        network, pins = db.execute("SELECT network, pins FROM sessions WHERE id='s'").fetchone()
        assert network == "on"
        if database:
            assert json.loads(pins) == {"ceiling": {"max_network": "on"}}
    head, switch, started, user = Log(log.path).records()
    assert head.log_format == 13 and head.entry.get("settings")["network"] == "on"
    assert switch.entry.get("to")["network"] == "on"
    assert started.entry.get("payload")["ceiling"]["max_network"] == "on"
    assert started.entry.get("payload")["args"]["network"] == "web"
    assert user.entry.get("source") == "web" and user.entry.get("text") == '{"network": "web"}'
    assert home_update.update(paths.home) is None


def test_stamped_13_update_preserves_job_state_and_command_settings(paths):
    from components.jobs import store as jobs
    from components.subagents import store as subagents

    paths.make()
    locations.format_file(paths.home).write_text(json.dumps({**locations.home_formats(), "store_format": 13}))
    config = paths.home / "config.toml"
    config.write_text('# bash_foreground_seconds\nbash_foreground_seconds = 19\n"bash_output_kept_chars" = 22345\n')
    with closing(sqlite3.connect(paths.db)) as db, db:
        db.executescript(store.SCHEMA + jobs.SCHEMA + subagents.SCHEMA)
        db.execute("PRAGMA user_version = 13")
        db.execute("ALTER TABLE jobs ADD COLUMN due_at REAL")
        db.execute("CREATE TABLE rounds(id TEXT PRIMARY KEY, state TEXT NOT NULL)")
        for table in ("rounds", "subagents"):
            for name in ("estimate_minutes", "estimate_weighted_tokens", "estimate_dollars", "past_estimate_at"):
                db.execute(f"ALTER TABLE {table} ADD COLUMN {name} REAL")
        db.execute("ALTER TABLE rounds ADD COLUMN estimate_rounds INTEGER")
        db.execute("INSERT INTO sessions (id,title,source,model,mode,workspace,state,created_at,updated_at)"
                   " VALUES ('saved','Title','cli','scripted','ask','/','idle',1,1)")
        db.execute("INSERT INTO jobs (id,session,command,pid,state,started_at,next_checkin_at,due_at)"
                   " VALUES ('job','saved','echo hi',300,'ended',1,2,3)")
    backup = home_update.update(paths.home)
    assert (backup / "config.toml").read_text().endswith('"bash_output_kept_chars" = 22345\n')
    assert config.read_text() == ('# bash_foreground_seconds\ncommand_foreground_seconds = 19\n'
                                  '"command_output_kept_chars" = 22345\n')
    with closing(sqlite3.connect(paths.db)) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (18,)
        assert db.execute("SELECT id,command,state FROM jobs").fetchall() == [("job", "echo hi", "ended")]
        assert "rounds" not in home_update.tables(db)
        for name in ("subagents", "jobs"):
            assert not set(home_update.columns(db, name)) & home_update.RETIRED_COLUMNS[name]
    assert home_update.update(paths.home) is None


@pytest.mark.parametrize("stamped", [True, False])
def test_update_keeps_grants_in_all_three_scopes_and_preserves_history(paths, stamped):
    from types import SimpleNamespace

    paths.make()
    top = paths.home
    marker = locations.format_file(top)
    if stamped:
        marker.write_text(json.dumps({**locations.home_formats(), "store_format": 13}))
    else:
        marker.unlink()
    log = Log(paths.sessions / "grants.jsonl")
    log.append("session", model="scripted", mode="ask", settings={"network": "on"})
    saved = top / "permissions.toml"
    saved.write_text('title = "bash" # tool = "write"\n')
    entries = []
    cases = [
        ("bash", "run_command", {"prefixes": ["git status"]}, {"command": "git status"}),
        ("write", "write_file", {"paths": ["write"]}, {"path": "write"}),
        ("edit", "edit_file", {"paths": ["edit"]}, {"path": "edit"}),
    ]
    for old, _, fields, _ in cases:
        grant = {"tool": old, **fields}
        grants.save(saved, grant)
        entries.append({"id": old, "grant": grant, "by": "user"})
        log.append("ask", ask=old, tool=old, notes={"offer": grant, "other": old})
        log.append("answer", ask=log.records()[-1].entry.id, yes=True, choice="session", source="cli")
    log.append("tool", call="history", tool="bash", ran=True, arguments='{"command":"bash"}')
    original = saved.read_text()
    projects = {"file_format": 1, "projects": {"p": {"name": "bash", "root": "/p", "created_at": 1}},
                "project_grants": {"p": entries}}
    paths.projects.write_text(json.dumps(projects))
    backup = home_update.update(top)
    records = Log(log.path).records()
    assert records[-1].entry.get("tool") == "bash"
    assert records[1].entry.get("notes")["other"] == "bash"
    assert (backup / saved.name).read_text() == original
    assert json.loads((backup / paths.projects.name).read_text()) == projects
    assert saved.read_text().startswith('title = "bash" # tool = "write"\n')
    for scope in [grants.session_grants(records), read_project_grants(paths.projects, "p"),
                  grants.read_saved(saved)]:
        assert len(scope) == 3
        for old, current, fields, args in cases:
            matched = grants._matching_entries(scope, current, grants.declared_grant(current))
            assert [item["grant"] for item in matched] == [{"tool": current, **fields}]
            assert grants.covered([matched[0]["grant"]], SimpleNamespace(name=current, args=args))
    assert home_update.update(top) is None


def test_update_accepts_only_permissions_with_inline_grants(tmp_path):
    top = tmp_path / "permissions"
    top.mkdir(mode=0o700)
    permissions = top / "permissions.toml"
    permissions.write_text("allow = [{tool='write', paths=['write']}]\n[extra]\ntool='write'\n")
    with pytest.raises(ValueError, match="zero update"):
        locations.prepare_home(top)
    home_update.update(top)
    assert permissions.read_text() == "allow = [{tool='write_file', paths=['write']}]\n[extra]\ntool='write'\n"


@pytest.mark.parametrize("name, current", [
    ("bash_foreground_seconds", "command_foreground_seconds"),
    ("bash_timeout", "command_foreground_seconds"),
    ("bash_output_kept_chars", "command_output_kept_chars"),
])
@pytest.mark.parametrize("stamped", [False, True])
def test_boot_refuses_retired_settings_before_stamping_or_defaulting(tmp_path, name, current, stamped):
    top = tmp_path / "home"
    top.mkdir(mode=0o700)
    if stamped:
        locations.prepare_home(top)
    config = top / "config.toml"
    config.write_text(f"{name} = 12345\n")
    before = tree(top)
    with pytest.raises(ValueError, match="retired command setting"):
        locations.prepare_home(top)
    assert tree(top) == before
    home_update.update(top)
    assert locations.check_home(top)
    assert tomllib.loads(config.read_text()) == {current: 12345}


def test_unstamped_config_only_update_preserves_explicit_timeout(tmp_path):
    top = tmp_path / "unmarked"
    top.mkdir(mode=0o700)
    config = top / "config.toml"
    config.write_text("bash_timeout = 12.5\n")
    assert home_update.needs_config_update(top)
    home_update.update(top)
    assert config.read_text() == "command_foreground_seconds = 12.5\n"
    assert locations.check_home(top)


@pytest.mark.parametrize("state", ["running", "waiting", "done", "stopped", "stuck"])
def test_store_14_retires_only_finished_rounds_and_keeps_the_backup(paths, state):
    paths.make()
    marker = locations.format_file(paths.home)
    marker.write_text(json.dumps({**locations.home_formats(), "store_format": 14}))
    with closing(sqlite3.connect(paths.db)) as db, db:
        db.executescript(store.SCHEMA)
        db.execute("PRAGMA user_version = 14")
        db.execute("CREATE TABLE rounds(id TEXT PRIMARY KEY, state TEXT NOT NULL)")
        db.execute("INSERT INTO rounds VALUES ('building', ?)", (state,))
    if state in ("running", "waiting"):
        with pytest.raises(ValueError, match="stop rounds run building"):
            home_update.update(paths.home)
        assert json.loads(marker.read_text())["store_format"] == 14
        original = paths.db
    else:
        backup = home_update.update(paths.home)
        original = backup / "state" / "state.sqlite"
        with closing(sqlite3.connect(paths.db)) as current:
            assert "rounds" not in home_update.tables(current)
            assert current.execute("PRAGMA user_version").fetchone() == (18,)
        assert json.loads(marker.read_text()) == locations.home_formats()
        assert home_update.update(paths.home) is None
    with closing(sqlite3.connect(original)) as previous:
        assert previous.execute("SELECT * FROM rounds").fetchall() == [("building", state)]

@pytest.mark.parametrize("explicit", [True, False])
def test_store_14_keeps_the_selected_model_across_staged_update_and_log_rebuild(paths, explicit):
    paths.make()
    locations.format_file(paths.home).write_text(json.dumps({**locations.home_formats(), "store_format": 14}))
    pins = {"strict_model": explicit, "skills": ["build"]}
    log = Log(paths.sessions / "selected.jsonl")
    log.append("session", model="local/example", mode="ask",
               settings={"strict_model": explicit}, row={"pins": pins})
    with closing(sqlite3.connect(paths.db)) as db, db:
        db.executescript(store.SCHEMA)
        db.execute("PRAGMA user_version = 14")
        db.execute("INSERT INTO sessions (id,title,source,model,mode,workspace,state,created_at,updated_at,pins)"
                   " VALUES ('selected','Title','cli','local/example','ask','/','idle',1,1,?)", (json.dumps(pins),))
    home_update.update(paths.home)
    expected = {"skills": ["build"]}
    if explicit:
        expected["model_pin"] = "local/example"
    with closing(sqlite3.connect(paths.db)) as db:
        assert json.loads(db.execute("SELECT pins FROM sessions").fetchone()[0]) == expected
    header = Log(log.path).first_record().entry
    from core import entries
    assert entries.thaw(header.get("row")["pins"]) == expected
    assert "strict_model" not in header.get("settings")


@pytest.mark.parametrize("kind,expected", [("handoff", "fresh"), ("fork", "fork")])
def test_store_14_subagent_keeps_context_and_only_the_starter_sees_it(paths, kind, expected):
    paths.make()
    locations.format_file(paths.home).write_text(json.dumps({**locations.home_formats(), "store_format": 14}))
    log = Log(paths.sessions / "worker.jsonl")
    log.append("session", model="local/example", mode="ask", row={
        "subagent": {"start_from": kind, "parent": "starter", "depth": 1},
    })
    with closing(sqlite3.connect(paths.db)) as db, db:
        db.executescript(store.SCHEMA)
        db.execute("PRAGMA user_version = 14")
        db.execute("INSERT INTO sessions (id,title,source,model,mode,workspace,state,created_at,updated_at)"
                   " VALUES ('worker','Title','zero','local/example','ask','/','idle',1,1)")
        db.execute("CREATE TABLE subagents (session TEXT, parent TEXT, start_from TEXT, depth INTEGER,"
                   " started_from_seq INTEGER, started_at REAL, started_through TEXT)")
        db.execute("INSERT INTO subagents VALUES ('worker', 'starter', ?, 1, 3, 1.0, NULL)", (kind,))
    home_update.update(paths.home)
    expected_grant = {"owner": "agent:starter", "contacts": []}
    with closing(sqlite3.connect(paths.db)) as db:
        assert json.loads(db.execute("SELECT pins FROM sessions").fetchone()[0])["agent"] == expected_grant
        assert db.execute("SELECT context FROM subagents").fetchone() == (expected,)
    from core import entries
    row = entries.thaw(Log(log.path).first_record().entry.get("row"))
    assert row["pins"]["agent"] == expected_grant
    assert row["subagent"] == {"context": expected, "parent": "starter", "depth": 1}


@pytest.mark.parametrize("state", ["running", "stopping"])
def test_update_refuses_active_workschemes_without_a_launch_snapshot(paths, state):
    paths.make()
    marker = locations.format_file(paths.home)
    marker.write_text(json.dumps({**locations.home_formats(), "store_format": 14}))
    with closing(sqlite3.connect(paths.db)) as db, db:
        db.executescript(store.SCHEMA + WORKSCHEME_SCHEMA)
        db.execute("PRAGMA user_version = 14")
        db.execute("INSERT INTO sessions (id,title,source,model,mode,workspace,state,created_at,updated_at)"
                   " VALUES ('run1','Title','cli','local/example','workspace','/','running',1,1)")
        db.execute("INSERT INTO workscheme_runs "
                   "(session,name,scope,path,sha256,status,started_at) VALUES ('run1','name','user','x.py',?,?,1)",
                   ("1" * 64, state))
    with pytest.raises(ValueError, match="stop orchestration run1"):
        home_update.update(paths.home)
    assert json.loads(marker.read_text())["store_format"] == 14
    with closing(sqlite3.connect(paths.db)) as db:
        assert db.execute("SELECT status FROM workscheme_runs").fetchone() == (state,)


def test_publication_never_rolls_back_without_a_recovery_marker(paths, monkeypatch):
    earlier_home(paths)
    sync = locations.sync_folder
    armed = False

    def fail_after_commit(path, **kwargs):
        nonlocal armed
        if path.name.startswith(".update-staging-") and kwargs.get("required"):
            if (path / "swap.json").is_file():
                armed = True
            elif armed:
                raise OSError("commit sync failed")
        return sync(path, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(locations, "sync_folder", fail_after_commit)
        patch.setattr(home_update, "restore", lambda *a, **kw: pytest.fail("rollback without intent"))
        with pytest.raises(OSError, match="commit sync failed"):
            home_update.update(paths.home)
    assert not list(paths.home.glob(".update-staging-*"))
    assert len(list(paths.home.glob(".backup-*"))) == 1
    home_update.verify(paths.home)
    assert home_update.update(paths.home) is None


def test_crashed_stage_is_reclaimed_by_identity_only(paths, tmp_path):
    earlier_home(paths)
    top = paths.home
    other = top / ".update-staging-unrelated"
    other.mkdir()
    program = """
import os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import home_update
home_update.run_doctor = lambda *args: os._exit(74)
home_update.update(Path(sys.argv[2]))
"""
    result = subprocess.run([sys.executable, "-I", "-B", "-c", program, home_update.ROOT, top],
                            cwd=tmp_path, timeout=25)
    assert result.returncode == 74
    staged = home_update.tracked_stage(top)
    assert (staged / "custody" / "auth.local.json").is_file()
    moved = staged.rename(tmp_path / "moved")
    staged.mkdir()
    with pytest.raises(ValueError, match="replaced"):
        home_update.update(top)
    staged.rmdir()
    moved.rename(staged)
    backup = home_update.update(top)
    assert other.is_dir() and not staged.exists()
    assert not (top / home_update.STAGING).exists()
    assert (backup / "state" / "state.sqlite").is_file()


def test_format_15_utility_settings_are_migrated_in_config_history_and_queued_turns(paths):
    earlier_home(paths)
    locations.format_file(paths.home).write_text(
        json.dumps({**locations.home_formats(), "store_format": 15}), encoding="utf-8",
    )
    config = paths.home / "config.toml"
    original = (
        '"search_service" = "current_server" # current_server\n'
        "stt_service = 'current_server'\n"
        'tts_service = "off"\n'
        'image_service = "custom"\n'
        'video_service = "current_server"\n'
        '[other]\nsearch_service = "current_server"\n'
    )
    config.write_text(original, encoding="utf-8")
    previous = {"stt_service": "current_server", "model": "current_server", "tts_service": "off"}
    now = dict(previous, stt_service="auto")
    with closing(sqlite3.connect(paths.db)) as db, db:
        db.execute("PRAGMA user_version = 15")
        db.execute("UPDATE sessions SET switch=?, pins=?", (json.dumps(previous), json.dumps(previous)))
        db.execute("UPDATE inbox SET payload=?", (json.dumps({
            "text": "current_server", "continuation_overrides": {"fields": previous},
        }),))
    path = paths.sessions / "sample.jsonl"
    first, rest = path.read_bytes().split(b"\n", 1)
    raw = json.loads(first)
    fields = raw["entry"]["fields"]
    fields["settings"].update(previous, network="on")
    fields["row"] = {"switch": previous, "pins": previous}
    path.write_bytes(json.dumps(raw).encode() + b"\n" + rest)
    log = Log(path)
    log.append("switch", **{"from": previous, "to": {"web_search_service": "current_server"}})
    log.append("user", text="current_server", source="cli", inbox="next")
    before = path.read_bytes()
    backup = home_update.update(paths.home)
    assert (backup / "state" / "sessions" / path.name).read_bytes() == before
    assert config.read_text(encoding="utf-8") == (
        '"search_service" = "auto" # current_server\n'
        "stt_service = 'auto'\n"
        'tts_service = "off"\n'
        'image_service = "custom"\n'
        'video_service = "auto"\n'
        '[other]\nsearch_service = "current_server"\n'
    )
    with locations.readonly_database(paths.db) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (18,)
        switch, pins = db.execute("SELECT switch, pins FROM sessions WHERE id='saved'").fetchone()
        assert json.loads(switch) == json.loads(pins) == now
        message = json.loads(db.execute("SELECT payload FROM inbox WHERE id='queued'").fetchone()[0])
        assert message == {"text": "current_server", "continuation_overrides": {"fields": now}}
    entries = [record.entry for record in Log(path).records()]
    assert entries[0].get("settings")["stt_service"] == "auto"
    assert entries[0].get("row") == {"switch": now, "pins": now}
    assert entries[-2].get("from") == now
    assert entries[-2].get("to") == {"web_search_service": "auto"}
    assert entries[-1].get("text") == "current_server"
    assert home_update.update(paths.home) is None


def test_format_15_nested_active_and_parked_switches_survive_update(paths):
    from dev.home_copy_check import permission_rows

    earlier_home(paths)
    locations.format_file(paths.home).write_text(json.dumps({**locations.home_formats(), "store_format": 15}))
    def fields(selection):
        return {"stt_service": selection, "video_service": selection, "model": "current_server"}
    before = {"switches": fields("current_server"), "data": fields("current_server")}
    after = dict(before, switches=fields("auto"))
    switch = {"_from": fields("current_server")}
    with closing(sqlite3.connect(paths.db)) as db, db:
        db.execute("PRAGMA user_version = 15")
        db.execute("UPDATE sessions SET switch=?, pins=?", (json.dumps(switch), json.dumps(before)))
        db.execute("INSERT INTO asks (id, session, call, turn, turn_pins, tool, command, why, status, created_at)"
                   " VALUES ('a', 'saved', 'c', 't', ?, 'test', '', '', 'open', 1)", (json.dumps(before),))
    expected = permission_rows(paths.home, updating=True)
    path = paths.sessions / "sample.jsonl"
    header, rest = path.read_bytes().split(b"\n", 1)
    raw = json.loads(header)
    raw["entry"]["fields"]["row"] = {"switch": switch, "pins": before}
    path.write_bytes(json.dumps(raw).encode() + b"\n" + rest)
    journal = paths.worktrees_journal
    journal.write_text(json.dumps({"entries": {"case": {"session_row": {
        "pins": json.dumps(before), "switch": switch,
    }}}}))
    home_update.update(paths.home)
    assert permission_rows(paths.home)["saved"] == expected["saved"]
    expected_switch = {"_from": fields("auto")}
    with locations.readonly_database(paths.db) as db:
        assert json.loads(db.execute("SELECT turn_pins FROM asks").fetchone()[0]) == after
        assert json.loads(db.execute("SELECT pins FROM sessions").fetchone()[0]) == after
        assert json.loads(db.execute("SELECT switch FROM sessions").fetchone()[0]) == expected_switch
    assert Log(path).records()[0].entry.get("row") == {"switch": expected_switch, "pins": after}
    row = json.loads(journal.read_text())["entries"]["case"]["session_row"]
    assert json.loads(row["pins"]) == after and row["switch"] == expected_switch


@pytest.mark.parametrize("source", [15, 16])
def test_scope_update_converts_authority_only_and_seeds_ordering(paths, source):
    earlier_home(paths)
    marker = locations.format_file(paths.home)
    marker.write_text(json.dumps({**locations.home_formats(), "store_format": source}))
    config = paths.home / "config.toml"
    config.write_text("mode = 'ask' # ask\n[plugin]\nmode = 'ask'\n")
    projects = {
        "two": {"name": "second", "created_at": 2, "root": "/second"},
        "one": {"name": "first", "created_at": 1, "root": "/first"},
    }
    paths.projects.write_text(json.dumps({"file_format": 1, "projects": projects}))
    before = {"mode": "ask", "network": "on", "model": "ask"}
    after = dict(before, mode="workspace")
    agent = {"owner": "caller:dispatch", "request_id": "task"}
    pins = {"ceiling": before, "switches": before, "data": before, "agent": agent, "ask_policy": "park_for_user"}
    converted = {"ceiling": after, "switches": after, "data": before, "agent": agent}
    for version, route in [(17, "park_for_user"), (source, "return_to_caller")]:
        explicit = {"agent": agent, "ask_policy": route}
        assert not home_update.update_session_settings("pins", explicit, source_store=version)
        assert explicit["ask_policy"] == route
    with closing(sqlite3.connect(paths.db)) as db, db:
        db.execute(f"PRAGMA user_version = {source}")
        db.execute("ALTER TABLE sessions DROP COLUMN pinned")
        db.execute("ALTER TABLE sessions DROP COLUMN sort_order")
        db.execute("UPDATE sessions SET switch=?, pins=?", (json.dumps({"_from": before}), json.dumps(pins)))
        db.execute("INSERT INTO asks (id, session, call, turn, turn_pins, tool, command, why, status, created_at)"
                   " VALUES ('a','saved','c','t',?,'test','','','open',1)", (json.dumps(pins),))
        db.execute("UPDATE inbox SET payload=?", (json.dumps({
            "continuation_overrides": {"fields": before, "policy_updates": pins},
            "ceiling": {"max_mode": "ask"}, "metadata": before,
        }),))
        db.execute("INSERT INTO message_replies (id, message, request_hash, state, reply, created_at)"
                   " VALUES ('m','session/set','hash','done',?,1)", (json.dumps({"effective_pins": before, "set": before}),))
    journal = {"entries": {"x": {"session_row": {"mode": "ask", "pins": json.dumps(pins)}}}}
    paths.worktrees_journal.write_text(json.dumps(journal))
    path = paths.sessions / "saved.jsonl"
    log = Log(path)
    log.append("session", mode="ask", model="ask", environment=before, settings=before, row={"pins": pins})
    log.append("switch", **{"from": before, "to": before, "settings": before})
    log.append("user", text='{"mode":"ask"}', source="cli")
    original = path.read_bytes()
    with pytest.raises(ValueError, match="zero update"):
        locations.check_home(paths.home)
    backup = home_update.update(paths.home)
    assert (backup / "state" / "sessions" / path.name).read_bytes() == original
    assert config.read_text() == "mode = 'workspace' # ask\n[plugin]\nmode = 'ask'\n"
    assert json.loads(marker.read_bytes())["store_format"] == 18
    ordered = json.loads(paths.projects.read_bytes())["projects"]
    assert {key: value["sort_order"] for key, value in ordered.items()} == {"one": 0, "two": 1}
    with locations.readonly_database(paths.db) as db:
        mode, switch, stored, pinned, rank = db.execute(
            "SELECT mode, switch, pins, pinned, sort_order FROM sessions WHERE id='saved'",
        ).fetchone()
        assert (mode, json.loads(switch), json.loads(stored), pinned, rank) == (
            "workspace", {"_from": after}, converted, 0, None,
        )
        assert json.loads(db.execute("SELECT turn_pins FROM asks").fetchone()[0]) == converted
        assert json.loads(db.execute("SELECT payload FROM inbox WHERE id='queued'").fetchone()[0]) == {
            "continuation_overrides": {"fields": after, "policy_updates": converted},
            "ceiling": {"max_mode": "workspace"}, "metadata": before,
        }
        assert json.loads(db.execute("SELECT reply FROM message_replies").fetchone()[0]) == {
            "effective_pins": after, "set": after,
        }
    header, switch, user = [item.entry for item in Log(path).records()]
    assert header.get("mode") == "workspace" and header.get("model") == "ask"
    assert header.get("settings") == header.get("environment") == after
    assert header.get("row")["pins"] == converted
    assert switch.get("from") == switch.get("to") == switch.get("settings") == after
    assert user.get("text") == '{"mode":"ask"}'
    snapshot = json.loads(paths.worktrees_journal.read_bytes())["entries"]["x"]["session_row"]
    assert snapshot["mode"] == "workspace" and json.loads(snapshot["pins"]) == converted
    assert home_update.update(paths.home) is None


@pytest.mark.parametrize("source", [15, 16])
def test_fork_receipt_replays_the_upgraded_session_snapshot_by_request_id(paths, source):
    from protocol import version
    from server import idempotency, replies
    from server.main import build_runtime
    from server.server import Server

    earlier_home(paths)
    locations.format_file(paths.home).write_text(json.dumps({**locations.home_formats(), "store_format": source}))
    request = {"message": "session/fork", "id": "retry-1", "session": "origin", "source": "cli"}
    digest = idempotency.request_hash(request, principal=Server.derive_principal(request))
    user_text = '{"mode":"ask", "session":"ask"}'
    with closing(sqlite3.connect(paths.db)) as db, db:
        db.row_factory = sqlite3.Row
        row = replies.session_row(dict(db.execute("SELECT * FROM sessions WHERE id='saved'").fetchone()))
        row.update(title="ask", model="ask")
        expected = {**row, "mode": "workspace"}
        del row["pinned"], row["sort_order"]
        db.execute(f"PRAGMA user_version = {source}")
        db.execute("ALTER TABLE sessions DROP COLUMN pinned")
        db.execute("ALTER TABLE sessions DROP COLUMN sort_order")
        db.execute("INSERT INTO message_replies (id, message, request_hash, state, reply, created_at)"
                   " VALUES (?, 'session/fork', ?, 'done', ?, unixepoch())",
                   (request["id"], digest, json.dumps({"ok": True, "session": row, "text": user_text})))

    home_update.update(paths.home)
    runtime = build_runtime(paths, model="scripted")
    server = Server(runtime, paths)
    try:
        actual = server.reply_to("session/fork", request, version.PROTOCOL)
        assert actual == {"ok": True, "session": expected, "text": user_text, "replayed": True}
        assert actual["session"]["sort_order"] == replies.session_order(runtime.store.session("saved"))
        assert runtime.store.message_reply(request["id"])["request_hash"] == digest
        assert not server.reply_to("session/fork", dict(request, session="other"), version.PROTOCOL)["ok"]
    finally:
        runtime.stop()


@pytest.mark.parametrize("source", [13, 14, 15, 16, 17])
def test_tool_authority_consolidation_keeps_partial_pins_closed_and_old_skill_reads(paths, source):
    from components.skills.hooks import loaded_in

    paths.make()
    marker = locations.format_file(paths.home)
    marker.write_text(json.dumps({**locations.home_formats(), "store_format": source}))
    log = Log(paths.sessions / "tools.jsonl")
    pins = {"tools": ["read_skill", "add_mcp_server", "inspect_file", "board_read", "propose_plan",
                      "send_message", "ask_user", "manage_subagents", "web_search", "web_fetch"]}
    log.append("session", model="scripted", mode="workspace", row={"pins": pins}, settings={"network": "on"})
    offer = {"tool": "web_fetch", "hosts": ["example.org"]}
    log.append("ask", ask="a", tool="web_fetch", notes={"offer": offer, "prose": "web_fetch"})
    log.append("tool", call="c", tool="read_skill", ran=True, fields={"name": "earlier"}, result="notes")
    home_update.update(paths.home)
    first, ask, read = Log(log.path).records()
    assert list(first.entry.get("row")["pins"]["tools"]) == [
        "message", "ask", "subagents", "search_web", "fetch_url",
    ]
    assert ask.entry.get("notes")["offer"] == {"tool": "fetch_url", "hosts": ("example.org",)}
    assert ask.entry.get("notes")["prose"] == "web_fetch"
    assert read.entry.get("keep_in_context") and read.entry.get("tool") == "read_skill"
    assert [item["name"] for item, _ in loaded_in([read], {})] == ["earlier"]
    restricted = {"tools": ["read_skill"]}
    assert home_update.update_tool_pins(restricted) and restricted == {"tools": []}
    complete = {"tools": ["read_skill", "glob_skills", "grep_skills", "write_skill"]}
    assert home_update.update_tool_pins(complete) and complete == {"tools": ["skills"]}


def test_old_run_end_is_a_durable_session_boundary_during_offline_update(paths):
    from server import rebuild

    paths.make()
    log = Log(paths.sessions / "completed.jsonl")
    log.append("session", model="scripted", mode="workspace", settings={"network": "on"})
    log.append(workscheme_start())
    log.append(historical_event("ended", outcome="completed", elapsed_seconds=2, result={"ok": True}))
    records = home_update.read_session(log.path, source_store=17, write=True)
    assert records[-1].entry.type == "sessions/history_end"
    assert records[-1].entry.get("payload")["result"]["ok"]
    assert "completed · 2 s" in records[-1].entry.get("text")
    assert rebuild.kernel_rows(records).end_seq == records[-1].seq == 3


def test_update_retires_only_python_runner_grants(paths):
    import tomllib

    paths.make()
    top = paths.home
    (top / "workschemes").mkdir(exist_ok=True)
    locations.format_file(top).write_text(json.dumps({**locations.home_formats(), "store_format": 17}))
    permissions = top / "permissions.toml"
    allowed = {"tool": "run_command", "prefixes": ["git status"]}
    permissions.write_text('title="workschemes"\n')
    group = []
    log = Log(paths.sessions / "retired.jsonl")
    log.append("session", model="scripted", mode="workspace", settings={"network": "on"})
    for grant in ({"tool": "workschemes"}, allowed, {"tool": "workscheme_trust"}):
        grants.save(permissions, grant)
        group.append({"id": grant["tool"], "grant": grant, "by": "user"})
        log.append("ask", ask=grant["tool"], tool=grant["tool"], notes={"offer": grant, "other": "literal"})
        log.append("answer", ask=log.records()[-1].entry.id, yes=True, choice="session", source="cli")
    paths.projects.write_text(json.dumps({
        "file_format": 1, "projects": {"p": {"name": "p", "root": "/p", "created_at": 1}},
        "project_grants": {"p": group},
    }))
    backup = home_update.update(top)
    original = tomllib.loads((backup / permissions.name).read_text())["allow"]
    assert len(original) == 3 and original[1]["tool"] == "run_command"
    assert tomllib.loads(permissions.read_text()) == {"title": "workschemes", "allow": [original[1]]}
    assert [s["grant"] for s in read_project_grants(paths.projects, "p")] == [allowed]
    assert [s["grant"] for s in grants.session_grants(Log(log.path).records())] == [allowed]
    locations.check_home(top)
