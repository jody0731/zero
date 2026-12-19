"""The native file and lock contract, run on each supported system."""

import os
from pathlib import Path

import pytest

import operating_system
from operating_system import files, locks
from custody import CustodyStore
import paths


def test_replacement_while_a_reader_holds_the_old_generation(tmp_path):
    target = tmp_path / "a file λ"
    paths.write_whole(target, b"old")
    fd = files.open(target, os.O_RDONLY | files.O_NOFOLLOW)
    try:
        paths.write_whole(target, b"new")
        assert target.read_bytes() == b"new"
        assert os.read(fd, 3) == b"old"
    finally:
        files.close(fd)


def test_pinned_directory_and_atomic_publication(tmp_path):
    paths.write_whole_inside(tmp_path, "a/b", b"payload", exclusive=True)
    assert paths.read_bounded_inside(tmp_path, "a/b", 4) == (b"payl", True)
    with pytest.raises(FileExistsError):
        paths.write_whole_inside(tmp_path, "a/b", b"other", exclusive=True)
    assert (tmp_path / "a/b").read_bytes() == b"payload"
    with pytest.raises(ValueError):
        paths.write_whole_inside(tmp_path, "../other", b"escape")
    assert paths.directory_identity_no_symlinks(tmp_path.resolve()) == (
        tmp_path.stat().st_dev, tmp_path.stat().st_ino,
    )
    paths.remove_inside(tmp_path, "a")
    assert not (tmp_path / "a").exists()


def test_worktree_identities_preserve_unsigned_volume_and_full_width_file_ids():
    import sqlite3
    from contextlib import closing

    from components.worktrees import service

    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript(service.SCHEMA)
        meta = service.ManagedWorktree(
            "checkout", "admin", "repo", "common", "topic", "a" * 40, True,
            path_identity=(2**64 - 1, 2**128 - 1),
            admin_identity=(2**63, 2**127 + 1),
            common_identity=(2**63 - 1, 2**127 + 2),
        )
        service._insert_worktree_row(db, "run", meta)
        row = db.execute("SELECT * FROM session_worktrees WHERE session='run'").fetchone()
        assert service._row_to_managed(row) == meta


def test_slot_locks_do_not_block_unrelated_slots(tmp_path):
    first, second = tmp_path / "first", tmp_path / "second"
    with first.open("a+b") as a, first.open("a+b") as other, second.open("a+b") as b:
        locks.lock(a.fileno())
        with pytest.raises(BlockingIOError):
            locks.lock(other.fileno(), blocking=False)
        locks.lock(b.fileno(), blocking=False)
        locks.unlock(a.fileno())
        locks.lock(other.fileno(), blocking=False)


def test_custody_writer_and_transaction_reopen(tmp_path, monkeypatch):
    monkeypatch.setenv("ZERO_CUSTODY_BACKEND", "local_file")
    root = tmp_path / "private"
    root.mkdir(mode=0o700)
    store = CustodyStore(root / "custody")
    labels = {"ref_id": "service:sample", "label": "Sample", "owner": "service",
              "kind": "service_secret", "target": "sample", "url": "https://example.test/v1",
              "parts": ["token"], "sites": ["example.test"], "username": "", "description": ""}
    store.save("add", labels, {"token": "local example"})
    with store.changing_registration("a" * 64):
        assert len(CustodyStore(store.directory).entries()) == 1
    assert store.summary(check_storage=True)["count"] == 1
    store.delete(labels["ref_id"])
    assert not store.entries()


def test_system_sealing_and_commit_primitives(tmp_path, monkeypatch):
    if operating_system.SYSTEM == "windows":
        from operating_system.windows import keyring

        sealed = keyring.transform(keyring.protect, "trial", b"hello")
        assert sealed != b"hello"
        assert keyring.transform(keyring.unprotect, "trial", sealed) == b"hello"
        with pytest.raises(OSError):
            keyring.transform(keyring.unprotect, "other", sealed)
    elif operating_system.SYSTEM == "macos":
        seen = []
        original = files.fcntl.fcntl

        def record(fd, op, *args):
            seen.append(op)
            return original(fd, op, *args)

        monkeypatch.setattr(files.fcntl, "fcntl", record)
        paths.write_whole(tmp_path / "durable", b"written")
        assert files.fcntl.F_FULLFSYNC in seen
    else:
        with (tmp_path / "identity").open("w") as stream:
            assert Path(files.path_of(stream.fileno())).samefile(stream.name)


def test_attachment_hardlinks_survive_duplicate_publication_and_session_removal(tmp_path):
    import hashlib
    import stat
    from components.attachments.store import AttachmentStore, AttachmentError

    store = AttachmentStore(tmp_path / "attachments")
    store.ensure_dirs()
    source = tmp_path / "added"
    content = b"test bytes"
    digest = hashlib.sha256(content).hexdigest()
    source.write_bytes(content)
    blob, created = store.publish_blob(source, digest)
    assert created and not source.exists()
    for sid in ("one", "two"):
        link = store.materialize_session_link(sid, digest, "a.txt")
        assert os.path.samefile(blob, link)
    reopened = AttachmentStore(store.root)
    source.write_bytes(content)
    assert reopened.publish_blob(source, digest) == (blob, False)
    assert not source.exists() and list(blob.parent.iterdir()) == [blob]
    for sid in ("", ".", "..", "trailing."):
        with pytest.raises(AttachmentError):
            reopened.ensure_session_dir(sid)
        reopened.remove_session_dir(sid)
    assert os.path.samefile(blob, reopened.session_dir("one") / "a.txt")
    reopened.remove_session_dir("one")
    reopened.remove_session_dir("one")
    assert not reopened.session_dir("one").exists()
    assert os.path.samefile(blob, link)
    assert not blob.stat().st_mode & stat.S_IWRITE
    assert link.read_bytes() == content
    reopened.remove_session_dir("two")
    files.remove_link(blob)
    assert not blob.exists()


def test_isolated_inputs_publish_only_to_new_files(tmp_path):
    from operating_system.contracts import MountPlan
    from operating_system.inputs import stage_inputs

    reader = tmp_path / "worker"
    reader.mkdir()
    source = tmp_path / "source"
    source.write_bytes(b"original")
    target = reader / "input"
    plan = MountPlan(reader, None, (), (), (), (), "off", reader=reader, inputs=((source, target),))
    stage_inputs(plan)
    assert target.read_bytes() == source.read_bytes()
    source.write_bytes(b"modified")
    with pytest.raises(FileExistsError):
        stage_inputs(plan)
    assert target.read_bytes() == b"original"


def test_log_rotation_and_service_shutdown_on_native_descriptors(tmp_path):
    import subprocess
    import sys

    interpreter = """
import os
from pathlib import Path
import sys
import threading
sys.path.insert(0, sys.argv[1])
from operating_system import logs

log = Path('logs/service.log')
logs.FILE_BYTES = 8192
with logs.redirect(log):
    payload = memoryview(b'a' * 33000)
    while payload:
        payload = payload[os.write(2, payload):]
    os.write(1, b'done')
print('restored', flush=True)
assert all(thread.name != "service log" for thread in threading.enumerate())
"""
    result = subprocess.run([sys.executable, "-I", "-c", interpreter, str(Path(paths.__file__).parent)],
                            cwd=tmp_path, capture_output=True, timeout=20)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == b"restored"
    folder = tmp_path / "logs"
    assert {item.name for item in folder.iterdir()} == {"service.log", "service.log.1", "service.log.2"}
    for suffix in (".1", ".2"):
        assert (folder / ("service.log" + suffix)).read_bytes() == b"a" * 8192
    assert (folder / "service.log").read_bytes() == b"a" * (33000 % 8192) + b"done"
    # An installer can immediately collect or move every closed file.
    for item in folder.iterdir():
        item.unlink()
    folder.rmdir()


def test_concurrent_log_writers_keep_a_bounded_tail(monkeypatch, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from operating_system import logs

    monkeypatch.setattr(logs, "FILE_BYTES", 1000)
    log = tmp_path / "logs" / "trace"
    with ThreadPoolExecutor(6) as workers:
        list(workers.map(lambda line: logs.append(log, line), [f"{i:04d}\n".encode() for i in range(800)]))
    lines = [line for path in log.parent.iterdir() for line in path.read_bytes().splitlines()]
    assert len(lines) == len(set(lines)) == 600
    assert all(len(line) == 4 and line.isdigit() for line in lines)


def test_log_reader_drains_a_final_write_racing_shutdown(monkeypatch):
    import threading
    from operating_system import logs

    done = threading.Event()
    read = os.read
    reader, writer = os.pipe()
    received = []

    def final_write(fd, size):
        if fd == reader and not done.is_set():
            os.write(writer, b"tail")
            done.set()
            raise BlockingIOError
        return read(fd, size)

    try:
        os.set_blocking(reader, False)
        monkeypatch.setattr(os, "read", final_write)
        logs._drain(reader, done, received.append)
        assert received == [b"tail"]
    finally:
        os.close(writer)
