"""One home for everything ZERO keeps: its files at the top, the server's
history in state/, the running server in run/ (paths.py)."""

import os
import shutil
import stat
from pathlib import Path

import pytest

import paths as where
from paths import Paths
from scratch_folders import TMP_TESTS, scratch_folder


def test_the_home_is_dot_zero_unless_zero_home_moves_it(monkeypatch, tmp_path):
    monkeypatch.delenv("ZERO_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    assert where.home() == tmp_path / ".zero"
    monkeypatch.setenv("ZERO_HOME", str(tmp_path / "elsewhere"))
    assert where.home() == tmp_path / "elsewhere"


def test_control_paths_bind_only_the_active_instance(monkeypatch, tmp_path):
    monkeypatch.setenv("ZERO_HOME", str(tmp_path / "active"))
    launcher = where.Paths()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ZERO_CUSTODY_DIR", "keys")
    active = launcher.for_server()
    other = where.Paths(tmp_path / ".one").for_server()
    monkeypatch.chdir(tmp_path.parent)
    assert launcher.custody == tmp_path.parent / "keys"
    assert active.for_server() is active
    monkeypatch.setenv("ZERO_HOME", str(other.home))
    assert active.control == (active.home, active.run, tmp_path / "keys")
    assert other.control == (other.home, other.run, other.home / "custody")
    assert active.custody == active.control.custody


def test_anchored_files_are_written_read_to_a_byte_cap_and_removed(tmp_path):
    relative = "sub/file"
    where.write_whole_inside(tmp_path, relative, [b"ab", b"cd"], mode=0o640)
    assert where.read_bounded_inside(tmp_path, relative, 0) == (b"", True)
    assert where.read_bounded_inside(tmp_path, relative, 2) == (b"ab", True)
    assert where.read_bounded_inside(tmp_path, relative, 4) == (b"abcd", False)
    where.write_whole_inside(tmp_path, relative, "replacement", mode=0o600)
    assert stat.S_IMODE((tmp_path / relative).stat().st_mode) == 0o640
    assert where.read_bounded_inside(tmp_path, relative, 20) == (b"replacement", False)
    where.remove_inside(tmp_path, relative)
    with pytest.raises(FileNotFoundError):
        where.read_bounded_inside(tmp_path, relative, 20)
    with pytest.raises(FileNotFoundError):
        where.remove_inside(tmp_path, "missing/file")


@pytest.mark.parametrize("relative", ["../outside/file", "/outside/file", "", "sub//file",
                                     "linked_parent/file", "linked_file"])
def test_anchored_access_rejects_unsafe_paths(tmp_path, relative):
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    target = outside / "file"
    target.write_bytes(b"kept")
    (root / "linked_parent").symlink_to(outside, target_is_directory=True)
    (root / "linked_file").symlink_to(target)

    with pytest.raises(ValueError):
        where.read_bounded_inside(root, relative, 20)
    with pytest.raises(ValueError):
        where.write_whole_inside(root, relative, b"changed")
    with pytest.raises(ValueError):
        where.remove_inside(root, relative)
    assert target.read_bytes() == b"kept"
    assert (root / "linked_parent").is_symlink()
    assert (root / "linked_file").is_symlink()


def test_anchored_read_rejects_nonregular_files(tmp_path):
    (tmp_path / "folder").mkdir()
    os.mkfifo(tmp_path / "pipe")
    for name in ("folder", "pipe"):
        with pytest.raises(ValueError, match="regular file"):
            where.read_bounded_inside(tmp_path, name, 20)


def test_failed_anchored_write_leaves_the_old_file_and_no_draft(tmp_path):
    (tmp_path / "file").write_bytes(b"old")

    def pieces():
        yield b"new"
        raise OSError("disk full")

    with pytest.raises(OSError, match="disk full"):
        where.write_whole_inside(tmp_path, "file", pieces())
    assert {path.name: path.read_bytes() for path in tmp_path.iterdir()} == {"file": b"old"}


def test_a_relative_or_tilde_home_is_made_whole(monkeypatch, tmp_path):
    # A server started elsewhere (its systemd unit) is led to the same folder
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ZERO_HOME", "sub/../fresh")
    assert where.home() == tmp_path / "fresh"
    assert Paths().environment() == {"ZERO_HOME": str(tmp_path / "fresh")}
    monkeypatch.setenv("ZERO_HOME", "~/fresh")
    assert where.home() == Path.home() / "fresh"


def test_the_users_files_sit_at_the_homes_top(paths):
    top = paths.home
    assert where.format_file(top) == top / "format.json"
    assert where.config_file() == top / "config.toml"
    assert where.custody_dir() == top / "custody"
    assert where.auth_file() == top / "custody/auth.json"
    assert where.auth_sealed_file() == top / "custody/auth.sealed"
    assert where.auth_local_file() == top / "custody/auth.local.json"
    assert where.custody_lock_file() == top / "custody/custody.lock"
    assert where.models_file() == top / "models.toml"
    assert where.soul_file() == top / "SOUL.md"
    assert where.zero_md_file() == top / "ZERO.md"
    assert where.permissions_file() == top / "permissions.toml"


def test_the_servers_history_is_in_state_and_the_running_server_in_run(paths):
    assert paths.state == paths.home / "state"
    assert paths.db == paths.state / "state.sqlite"
    for name in ("sessions", "trajectories", "locks", "trash"):
        assert getattr(paths, name) == paths.state / name
    assert paths.logs == paths.home / "logs"
    assert paths.server_log == paths.logs / "server.log"
    assert paths.crash_log == paths.logs / "crashes.log"
    assert paths.run == paths.home / "run"
    assert paths.socket == paths.run / "zero.sock"
    assert paths.lock == paths.run / "server.lock"


def test_the_folders_are_the_users_alone(paths):
    paths.make()
    for folder in (paths.home, paths.state, paths.sessions, paths.trajectories,
                   paths.locks, paths.run):
        assert stat.S_IMODE(folder.stat().st_mode) == 0o700, folder


def test_nested_home_creation_syncs_the_parent_of_every_new_folder(
    tmp_path, monkeypatch,
):
    synced = []
    sync = where.sync_folder

    def record(folder, *, required=False):
        synced.append((folder, required))
        sync(folder, required=required)

    monkeypatch.setattr(where, "sync_folder", record)
    home = tmp_path / "new" / "home"
    where.make_folders(home)
    assert synced == [(tmp_path, True), (home.parent, True)]
    synced.clear()
    where.write_whole(home / "nested" / "settings", "value")
    assert synced == [(home, True), (home / "nested", False)]


def test_a_server_is_led_to_the_home_by_one_variable(paths):
    assert paths.environment() == {"ZERO_HOME": str(paths.home)}


def test_environment_forwards_custody_and_identity_overrides_without_following_symlinks(
    monkeypatch, tmp_path
):
    home_dir = tmp_path / "home"
    real_custody = tmp_path / "real-custody"
    real_custody.mkdir()
    link_parent = tmp_path / "work"
    link_parent.mkdir()
    link_custody = link_parent / "custody-link"
    link_custody.symlink_to(real_custody, target_is_directory=True)

    monkeypatch.chdir(link_parent)
    monkeypatch.setenv("ZERO_HOME", str(home_dir))
    monkeypatch.setenv("ZERO_CUSTODY_DIR", "./sub/../custody-link")
    monkeypatch.setenv("ZERO_APP_NAME", "  ZERO Dev\n ")
    monkeypatch.setenv("ZERO_DEVICE_NAME", "Workstation 01")

    env = Paths().environment()
    assert env == {
        "ZERO_HOME": str(home_dir),
        "ZERO_CUSTODY_DIR": str(link_custody),
        "ZERO_APP_NAME": "ZERO Dev",
        "ZERO_DEVICE_NAME": "Workstation 01",
    }
    # Explicit other homes do not inherit the current home's ZERO_CUSTODY_DIR override.
    other = tmp_path / "other-home"
    assert Paths(other).environment() == {
        "ZERO_HOME": str(other),
        "ZERO_APP_NAME": "ZERO Dev",
        "ZERO_DEVICE_NAME": "Workstation 01",
    }
    # Blank overrides are omitted.
    monkeypatch.setenv("ZERO_CUSTODY_DIR", "")
    monkeypatch.setenv("ZERO_APP_NAME", "   ")
    monkeypatch.delenv("ZERO_DEVICE_NAME", raising=False)
    assert Paths().environment() == {"ZERO_HOME": str(home_dir)}


def test_a_socket_too_long_for_unix_goes_to_the_login_sessions_folder(
    tmp_path, monkeypatch
):
    # Hermes' fallback: only when the home's own run/ can't hold a socket
    deep = tmp_path / ("x" * 60) / ("y" * 60)
    # As short as a login session's /run/user/<uid>
    runtime = scratch_folder(TMP_TESTS, "runtime")
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    one = Paths(deep)
    assert one.run.parent == runtime and one.run.name.startswith("zero-")
    assert len(str(one.socket).encode()) <= where.SOCKET_MAX
    # The same home always finds the same folder; another home, its own
    assert Paths(deep).run == one.run
    assert Paths(deep / "other").run != one.run
    # A short home keeps its own
    assert Paths(Path("/tmp/z")).run == Path("/tmp/z/run")
    shutil.rmtree(runtime)


def test_no_login_session_folder_for_a_long_socket_stops_with_why(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    with pytest.raises(RuntimeError, match="socket"):
        Paths(tmp_path / ("x" * 120))


def test_each_home_has_a_server_unit_of_its_own(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("ZERO_HOME", raising=False)
    # The usual home keeps the plain name
    assert Paths().unit == "zero-server"
    one, two = tmp_path / "one", tmp_path / "two"
    first = Paths(one).unit
    assert first.startswith("zero-server-") and len(first) == len("zero-server-") + 8
    assert Paths(one).unit == first
    assert Paths(two).unit != first
    # A home named by ZERO_HOME is still the usual one when it is ~/.zero
    monkeypatch.setenv("ZERO_HOME", str(tmp_path / ".zero"))
    assert Paths().unit == "zero-server"


def test_zero_s_version_is_its_changelog_s_newest_section(tmp_path):
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text("# Changelog\n\nWhat each release brought.\n\n"
                         "## 0.6.9\n\nFixes.\n\n## 0.6.8.1\n\nMore.\n")
    assert where.changelog_version(changelog) == "0.6.9"
    assert where.changelog_version(tmp_path / "gone.md") is None
    # By default ZERO's own, beside paths.py
    own = Path(where.__file__).parent / "CHANGELOG.md"
    assert where.changelog_version() == where.changelog_version(own) is not None


def test_a_command_runs_this_zero_by_name_where_the_path_has_it(tmp_path):
    main = Path(where.__file__).resolve().parent / "apps" / "cli" / "main.py"
    ours = tmp_path / "ours"
    ours.write_text(f'#!/bin/sh\nexec "python" "{main}" "$@"\n')
    other = tmp_path / "other"
    other.write_text('#!/bin/sh\nexec "python" "/elsewhere/apps/cli/main.py" "$@"\n')
    assert where.zero_command(lambda name: str(ours)) == "zero"
    # Another copy on the PATH, or none: this one's Python and main.py
    for found in (str(other), None, str(tmp_path / "gone")):
        command = where.zero_command(lambda name: found)
        assert command.endswith(str(main)) and command != "zero"
