"""The tests' own folders: each kind under one parent, none straight in the
home folder, and what a cut-off run left cleared at the next."""

import os
import time

from scratch_folders import (
    DISK_TESTS, HOME_TESTS, STALE_SECONDS, TMP_TESTS, clear_stale,
    scratch_folder,
)


def test_each_kind_has_one_parent_and_none_is_the_home():
    home = os.path.expanduser("~")
    assert HOME_TESTS.parent.name == ".cache"
    assert str(HOME_TESTS).startswith(home + "/")
    assert str(TMP_TESTS.parent) != home and str(DISK_TESTS.parent) == "/var/tmp"


def test_a_scratch_folder_is_the_users_alone(tmp_path):
    parent = tmp_path / "parent"
    folder = scratch_folder(parent, "home")
    assert folder.parent == parent and folder.name.startswith("home-")
    assert parent.stat().st_mode & 0o777 == 0o700
    assert folder.stat().st_mode & 0o777 == 0o700


def test_what_a_cut_off_run_left_is_cleared_and_a_running_ones_kept(tmp_path):
    old = scratch_folder(tmp_path, "vm")
    (old / "state.qcow2").write_text("disk")
    fresh = scratch_folder(tmp_path, "vm")
    other = scratch_folder(tmp_path, "home")
    past = time.time() - STALE_SECONDS - 60
    os.utime(old, (past, past))
    os.utime(other, (past, past))
    removed = []
    cleared = clear_stale(tmp_path, "vm", remove=removed.append)
    assert cleared == [old] and removed == [old]
    assert fresh.exists() and other.exists()
    # By default the folder goes, whatever it holds
    assert clear_stale(tmp_path, "vm") == [old] and not old.exists()


def test_a_parent_not_made_yet_has_nothing_to_clear(tmp_path):
    assert clear_stale(tmp_path / "missing", "vm") == []
