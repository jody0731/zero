"""A killed server's scratch folders, removed at the next start on its home
(sandbox/service.py): each server marks its sessions' folders with its home,
and only a server holding the home's lock removes what carries the mark."""

import tempfile
import threading
import types
from pathlib import Path

import pytest

import assembly
from paths import Paths
from components.sandbox.sandbox import scratch_left, scratch_prefix
from components.sandbox.service import SandboxService
from server.main import build_runtime
from server.server import AlreadyRunning, Server


@pytest.fixture
def temp(tmp_path, monkeypatch):
    """The temp folder the scratch folders go in, the test's own."""
    folder = tmp_path / "tmp"
    folder.mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(folder))
    return folder


def left_by(home):
    """A folder a server on `home` made, as one killed before its clean-up
    leaves it: named as its Scratch names it, never let go of."""
    folder = Path(tempfile.mkdtemp(prefix=scratch_prefix(home)))
    (folder / "file").write_text("x")
    return folder


def test_a_servers_scratch_folders_carry_its_homes_mark(temp, tmp_path):
    home, other = tmp_path / "home", tmp_path / "other"
    mine = left_by(home)
    assert mine.parent == temp
    assert mine.name.startswith(scratch_prefix(home))
    assert scratch_prefix(home) != scratch_prefix(other)
    assert scratch_prefix(home).startswith("agent-tmp-")
    assert scratch_left(home) == [mine]
    assert scratch_left(other) == []


def test_the_start_removes_only_what_its_home_left(temp, tmp_path):
    home, other = tmp_path / "home", tmp_path / "other"
    mine = left_by(home)
    theirs = left_by(other)
    # Another ZERO's, or one from before the mark: no home's mark
    plain = Path(tempfile.mkdtemp(prefix="agent-tmp-"))
    # A link with the mark is not followed
    target = tmp_path / "target"
    target.mkdir()
    link = temp / (scratch_prefix(home) + "link")
    link.symlink_to(target)
    service = SandboxService()
    service.attach(types.SimpleNamespace(paths=Paths(home)))
    service.begin()
    assert not mine.exists()
    assert theirs.is_dir() and plain.is_dir() and target.is_dir()
    assert link.is_symlink()


def test_the_servers_sessions_get_folders_with_its_homes_mark(temp, paths):
    maker = assembly.server_session_maker(paths, {})
    scratch = maker.scratch_for("s1")
    assert maker.scratch_for("s1") is scratch
    assert Path(scratch.path()).name.startswith(scratch_prefix(paths.home))
    # The assembly declares the service that removes them at the next start
    services = assembly.services({}, saved_permissions=None, mcp_servers=None)
    assert any(isinstance(s, SandboxService) for s in services)


def test_a_second_server_refused_its_homes_lock_removes_nothing(temp, paths):
    runtime = build_runtime(paths, model="scripted")
    first = Server(runtime, paths)
    ready = threading.Event()
    thread = threading.Thread(target=first.serve, kwargs={"ready": ready})
    thread.start()
    assert ready.wait(10)
    try:
        # A folder of the running server's session
        running = left_by(paths.home)
        with pytest.raises(AlreadyRunning):
            Server(build_runtime(paths, model="scripted"), paths,
                   lock_wait=0.2).serve()
        assert running.is_dir()
    finally:
        first.stop()
        thread.join(15)
    # The next server on the home, the first one gone without removing it
    again = Server(build_runtime(paths, model="scripted"), paths)
    ready = threading.Event()
    thread = threading.Thread(target=again.serve, kwargs={"ready": ready})
    thread.start()
    assert ready.wait(10)
    again.stop()
    thread.join(15)
    assert not running.exists()
