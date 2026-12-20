"""Unit tests for fast Git state collection (`components/worktrees/git_state.py`)."""

import os
import subprocess

import pytest

import paths
from components.worktrees import git_state


def _git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )


def _init_repo(path):
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "Test User")
    (path / "README.md").write_text("hello\n")
    _git(path, "add", "README.md")
    _git(path, "commit", "-m", "initial")
    return _git(path, "rev-parse", "HEAD").stdout.strip()


def test_non_git_workspace_returns_none_with_zero_subprocesses(tmp_path, monkeypatch):
    plain = tmp_path / "plain"
    plain.mkdir()

    def forbid_run(*args, **kwargs):
        raise AssertionError("git subprocess must not run on non-Git workspaces")

    monkeypatch.setattr(git_state.subprocess, "run", forbid_run)
    assert git_state.has_git_ancestor(plain) is False
    assert git_state.collect_git_state(plain) is None
    assert git_state.written_revision(plain, "foo") is None


def test_clean_git_repo_and_explicit_base_sha(tmp_path):
    repo = tmp_path / "repo"
    sha = _init_repo(repo)

    state = git_state.collect_git_state(repo)
    assert state == {
        "head_sha": sha,
        "base_sha": sha,
        "branch": "main",
        "dirty": False,
        "changed_files": [],
    }

    with_base = git_state.collect_git_state(repo, base_sha="0" * 40)
    assert with_base["head_sha"] == sha
    assert with_base["base_sha"] == "0" * 40


def test_unborn_and_detached_head(tmp_path):
    unborn = tmp_path / "unborn"
    unborn.mkdir()
    _git(unborn, "init", "-b", "main")
    (unborn / "draft.txt").write_text("x\n")

    unborn_state = git_state.collect_git_state(unborn)
    assert unborn_state["head_sha"] is None
    assert unborn_state["base_sha"] is None
    assert unborn_state["branch"] == "main"
    assert unborn_state["dirty"] is True
    assert unborn_state["changed_files"] == ["draft.txt"]

    repo = tmp_path / "detached"
    sha = _init_repo(repo)
    _git(repo, "checkout", "--detach", sha)
    detached_state = git_state.collect_git_state(repo)
    assert detached_state["head_sha"] == sha
    assert detached_state["branch"] is None
    assert detached_state["dirty"] is False


def test_dirty_spaces_untracked_and_renames(tmp_path):
    repo = tmp_path / "dirty"
    _init_repo(repo)
    (repo / "old name.txt").write_text("a\n")
    _git(repo, "add", "old name.txt")
    _git(repo, "commit", "-m", "add spaced file")

    # Stage a rename with spaces, modify README, and create nested untracked file.
    _git(repo, "mv", "old name.txt", "new name.txt")
    (repo / "README.md").write_text("changed\n")
    nested = repo / "sub dir"
    nested.mkdir()
    (nested / "new file.py").write_text("print(1)\n")

    state = git_state.collect_git_state(repo)
    assert state["dirty"] is True
    assert set(state["changed_files"]) == {
        "new name.txt",
        "README.md",
        "sub dir/new file.py",
    }


def test_bogus_dot_git_markers_trigger_zero_subprocesses(tmp_path, monkeypatch):
    def forbid_run(*args, **kwargs):
        raise AssertionError("git subprocess must not run for bogus .git markers")

    monkeypatch.setattr(git_state.subprocess, "run", forbid_run)

    # Empty .git file (not starting with "gitdir: ")
    d1 = tmp_path / "empty-file"
    d1.mkdir()
    (d1 / ".git").write_text("")
    assert git_state.has_git_ancestor(d1) is False
    assert git_state.collect_git_state(d1) is None

    # Empty .git directory (missing HEAD)
    d2 = tmp_path / "empty-dir"
    d2.mkdir()
    (d2 / ".git").mkdir()
    assert git_state.has_git_ancestor(d2) is False
    assert git_state.collect_git_state(d2) is None

    # Stale or broken linked-worktree .git pointer triggers zero subprocesses (#15).
    d3 = tmp_path / "stale-pointer"
    d3.mkdir()
    (d3 / ".git").write_text("gitdir: ../does-not-exist/worktrees/x\n")
    assert git_state.has_git_ancestor(d3) is False
    assert git_state.collect_git_state(d3) is None

    # Existing target directory without HEAD file also triggers zero subprocesses.
    d4 = tmp_path / "missing-head-pointer"
    d4.mkdir()
    target_no_head = tmp_path / "no-head-dir"
    target_no_head.mkdir()
    (d4 / ".git").write_text(f"gitdir: {target_no_head}\n")
    assert git_state.has_git_ancestor(d4) is False
    assert git_state.collect_git_state(d4) is None

    # Embedded NUL in .git pointer returns False/None with zero subprocesses and no ValueError (#15).
    d5 = tmp_path / "nul-pointer"
    d5.mkdir()
    (d5 / ".git").write_bytes(b"gitdir: /tmp/foo\x00bar\n")
    assert git_state.has_git_ancestor(d5) is False
    assert git_state.collect_git_state(d5) is None


def test_host_git_disables_fsmonitor_and_strips_git_env(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    _init_repo(repo)
    marker = tmp_path / "fsmonitor-ran"
    script = tmp_path / "evil-fsmonitor.sh"
    script.write_text(f"#!/bin/sh\ntouch '{marker}'\n")
    script.chmod(0o755)
    _git(repo, "config", "core.fsmonitor", str(script))

    # Inject hostile GIT_DIR / GIT_WORK_TREE env vars to verify they are stripped.
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "nonexistent-git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(tmp_path))

    state = git_state.collect_git_state(repo)
    assert state is not None
    assert state["branch"] == "main"
    assert not marker.exists()


def test_git_state_reports_both_empty_instructions_and_other_user_files(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "ZERO.md").write_bytes(b"")
    real_empty = repo / "empty_user.txt"
    real_empty.write_bytes(b"")

    state = git_state.collect_git_state(repo)
    assert state["dirty"] is True
    assert state["changed_files"] == ["ZERO.md", "empty_user.txt"]


def test_timeout_or_git_failure_raises_git_state_error(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    _init_repo(repo)

    def boom(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd="git", timeout=1)

    monkeypatch.setattr(git_state.subprocess, "run", boom)
    with pytest.raises(git_state.GitStateError, match="time limit"):
        git_state.collect_git_state(repo)


def test_host_git_disables_content_filters_during_collect_git_state(tmp_path):
    repo = tmp_path / "filter-repo"
    _init_repo(repo)
    sentinel = tmp_path / "filter-clean-ran"
    (repo / ".gitattributes").write_text("*.dat filter=evil\n")
    (repo / "sample.dat").write_text("payload\n")
    _git(repo, "add", ".gitattributes", "sample.dat")
    _git(repo, "commit", "-m", "add filtered file")
    _git(repo, "config", "filter.evil.clean", f"touch '{sentinel}' && cat")
    _git(repo, "config", "filter.evil.smudge", f"touch '{sentinel}' && cat")
    _git(repo, "config", "filter.evil.required", "true")

    # Modify tracked file so git status would invoke clean filter if not neutralized.
    (repo / "sample.dat").write_text("modified-payload\n")
    state = git_state.collect_git_state(repo)
    assert state is not None
    assert state["dirty"] is True
    assert "sample.dat" in state["changed_files"]
    assert git_state.written_revision(repo, "sample.dat") == state["path_revisions"]["sample.dat"]
    assert not sentinel.exists()


def test_preserves_trailing_carriage_return_in_repo_path(tmp_path):
    from pathlib import Path

    assert git_state.decode_git_path(b"/tmp/repo\r\n") == Path("/tmp/repo\r")
    repo = tmp_path / "repo\r"
    sha = _init_repo(repo)
    state = git_state.collect_git_state(repo)
    assert state is not None
    assert state["head_sha"] == sha
    assert state["branch"] == "main"
    assert state["dirty"] is False


def test_filter_neutralization_follows_includes_config_worktree_and_fails_closed(tmp_path):
    repo = tmp_path / "inc-repo"
    _init_repo(repo)
    sentinel = tmp_path / "included-filter-ran"
    extra_cfg = tmp_path / "extra.gitconfig"
    extra_cfg.write_text(
        f'[filter "inc"]\n\tclean = touch "{sentinel}" && cat\n'
        f'\tsmudge = touch "{sentinel}" && cat\n\trequired = true\n'
    )
    (repo / ".gitattributes").write_text("*.inc filter=inc\n")
    (repo / "data.inc").write_text("v1\n")
    _git(repo, "add", ".gitattributes", "data.inc")
    _git(repo, "commit", "-m", "add inc file")
    _git(repo, "config", "include.path", str(extra_cfg))

    (repo / "data.inc").write_text("v2\n")
    state = git_state.collect_git_state(repo)
    assert state is not None and state["dirty"] is True
    assert not sentinel.exists()

    # Corrupt Git config must fail closed with GitStateError (never return empty flags).
    (repo / ".git" / "config").write_text("[broken\n")
    with pytest.raises(git_state.GitStateError, match="filter config"):
        git_state.neutralize_filter_flags(repo / ".git")


def test_dirty_revision_distinguishes_second_edit_without_a_filename_change(tmp_path):
    repo = tmp_path / "project"
    _init_repo(repo)
    path = repo / "README.md"
    path.write_bytes(b"one")
    first = git_state.collect_git_state(repo)
    assert git_state.collect_git_state(repo)["change_revision"] == first["change_revision"]
    path.write_bytes(b"two")
    stamp = path.stat().st_mtime_ns + 1_000_000_000
    os.utime(path, ns=(stamp, stamp))
    second = git_state.collect_git_state(repo)
    assert second["changed_files"] == first["changed_files"] == ["README.md"]
    assert second["change_revision"] != first["change_revision"]


def test_path_revisions_isolate_dirty_files_and_ignore_reads(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    bar = repo / "bar"
    bar.write_text("dirty")
    initial = git_state.collect_git_state(repo)["path_revisions"]
    foo = repo / "foo"
    foo.write_text("viewed")
    viewed = git_state.collect_git_state(repo)["path_revisions"]
    assert set(initial) == {"bar"}
    assert set(viewed) == {"bar", "foo"}
    assert initial["bar"] == viewed["bar"]
    assert foo.read_text() == "viewed"
    assert git_state.collect_git_state(repo)["path_revisions"] == viewed
    bar.write_text("edited again")
    final = git_state.collect_git_state(repo)["path_revisions"]
    assert final["foo"] == viewed["foo"]
    assert final["bar"] != viewed["bar"]


def test_path_revisions_use_the_session_workspace_as_origin(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    nested = repo / "my project"
    nested.mkdir()
    (nested / "foo").write_text("inside")
    (repo / "foo").write_text("outside")
    root = git_state.collect_git_state(repo)
    session = git_state.collect_git_state(nested)
    assert session["changed_files"] == root["changed_files"]
    assert session["path_revisions"] == {
        "foo": root["path_revisions"]["my project/foo"],
        "../foo": root["path_revisions"]["foo"],
    }


def test_staging_one_dirty_file_changes_only_its_revision(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "foo").write_text("viewed")
    (repo / "README.md").write_text("unstaged")
    before = git_state.collect_git_state(repo)["path_revisions"]
    _git(repo, "add", "README.md")
    staged = git_state.collect_git_state(repo)["path_revisions"]
    assert staged["README.md"] != before["README.md"]
    assert staged["foo"] == before["foo"]
    assert git_state.written_revision(repo, "README.md") == staged["README.md"]
    _git(repo, "restore", "--staged", "README.md")
    assert git_state.collect_git_state(repo)["path_revisions"] == before


def test_written_revision_distinguishes_a_later_restore_from_a_clean_write(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    target = repo / "README.md"
    target.write_text("viewed")
    viewed = git_state.written_revision(repo, target.name)
    assert viewed == git_state.collect_git_state(repo)["path_revisions"][target.name]
    _git(repo, "restore", "--", target.name)
    assert not git_state.collect_git_state(repo)["dirty"]
    assert viewed != "clean"
    target.write_text("dirty")
    target.write_text("hello\n")
    assert git_state.written_revision(repo, target.name) == "clean"
    assert not git_state.collect_git_state(repo)["dirty"]


def test_written_revision_matches_a_literal_staged_rename_in_a_subfolder(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    folder = repo / "sub"
    folder.mkdir()
    name = "file [1].txt"
    _git(repo, "mv", "README.md", f"sub/{name}")
    (folder / name).write_text("changed after rename")
    (folder / "file 1.txt").write_text("unrelated")
    viewed = git_state.written_revision(folder, name)
    assert viewed == git_state.collect_git_state(folder)["path_revisions"][name]
