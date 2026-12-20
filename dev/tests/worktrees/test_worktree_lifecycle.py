"""Unit tests for managed linked Git worktree creation, cleanup, and rollback."""

import os
import shutil
import stat
import subprocess
import threading
from pathlib import Path

import pytest

from components.worktrees import worktree as wt_mod
from components.worktrees.worktree import (
    WorktreeError,
    cleanup_worktree,
    create_worktree,
    rollback_worktree,
)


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
    (path / "app.txt").write_text("v1\n")
    _git(path, "add", "app.txt")
    _git(path, "commit", "-m", "initial")
    return _git(path, "rev-parse", "HEAD").stdout.strip()


def _branches(repo):
    out = _git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads").stdout
    return set(out.splitlines())


def test_create_worktree_true_and_cleanup_defaults(tmp_path):
    repo = tmp_path / "demo-repo"
    base_sha = _init_repo(repo)
    wt_root = tmp_path / "zero-home" / "worktrees"

    meta = create_worktree(repo, wt_root, worktree_spec=True, short_id="abcd1234")
    assert stat.S_IMODE(os.stat(wt_root).st_mode) == 0o700
    assert Path(meta.path) == (wt_root / "demo-repo-abcd1234").resolve()
    assert Path(meta.admin_dir).is_relative_to(Path(meta.common_dir) / "worktrees")
    assert meta.branch == "zero/abcd1234"
    assert meta.base_sha == base_sha
    assert meta.created_branch is True
    assert "zero/abcd1234" in _branches(repo)

    # Clean worktree with 0 commits ahead deletes branch by default.
    cleaned = cleanup_worktree(meta, worktrees_root=wt_root)
    assert cleaned == {
        "cleaned": True,
        "path": meta.path,
        "branch": "zero/abcd1234",
        "branch_kept": False,
        "commits_ahead": 0,
    }
    assert not Path(meta.path).exists()
    assert "zero/abcd1234" not in _branches(repo)


def test_create_worktree_named_branch_existing_and_new(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    wt_root = tmp_path / "home" / "worktrees"

    # New named branch
    wt_new = create_worktree(repo, wt_root, worktree_spec="feature/alpha")
    assert wt_new.branch == "feature/alpha"
    assert wt_new.created_branch is True
    assert "feature/alpha" in _branches(repo)

    # Existing unchecked-out branch
    _git(repo, "branch", "feature/existing")
    wt_existing = create_worktree(repo, wt_root, worktree_spec="feature/existing")
    assert wt_existing.branch == "feature/existing"
    assert wt_existing.created_branch is False

    # Rollback preserves pre-existing branch, deletes newly created branch.
    rollback_worktree(wt_existing, worktrees_root=wt_root)
    rollback_worktree(wt_new, worktrees_root=wt_root)
    assert "feature/existing" in _branches(repo)
    assert "feature/alpha" not in _branches(repo)
    assert not Path(wt_existing.path).exists()
    assert not Path(wt_new.path).exists()


@pytest.mark.parametrize("keep", [None, False])
def test_only_explicit_branch_deletion_drops_a_borrowed_ref(tmp_path, keep):
    repo = tmp_path / "repo"
    _init_repo(repo)
    _git(repo, "branch", "borrowed")
    root = tmp_path / "worktrees"
    meta = create_worktree(repo, root, worktree_spec="borrowed")
    result = cleanup_worktree(meta, keep_branch=keep, force=True, worktrees_root=root)
    assert result["branch_kept"] is (keep is None)
    assert ("borrowed" in _branches(repo)) is (keep is None)


def test_fail_closed_on_invalid_inputs_leaves_zero_artifacts(tmp_path):
    wt_root = tmp_path / "home" / "worktrees"

    # Non-Git directory
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(WorktreeError, match="Git repository"):
        create_worktree(plain, wt_root, worktree_spec=True)
    assert not wt_root.exists()

    # Unborn Git repo
    unborn = tmp_path / "unborn"
    unborn.mkdir()
    _git(unborn, "init", "-b", "main")
    with pytest.raises(WorktreeError, match="unborn"):
        create_worktree(unborn, wt_root, worktree_spec=True)
    assert not wt_root.exists()

    # Valid repo: checked-out branch & invalid branch refs
    repo = tmp_path / "repo"
    _init_repo(repo)
    before_branches = _branches(repo)

    with pytest.raises(WorktreeError, match="already checked out"):
        create_worktree(repo, wt_root, worktree_spec="main")

    for bad_ref in ("-leading-dash", "bad..ref", "has\x00nul", "bad ref", "", "foo/"):
        with pytest.raises(WorktreeError):
            create_worktree(repo, wt_root, worktree_spec=bad_ref)

    assert _branches(repo) == before_branches
    assert list(wt_root.iterdir()) == []


def test_cleanup_dirty_refusal_force_and_keep_branch_with_commits(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    wt_root = tmp_path / "home" / "worktrees"

    meta = create_worktree(repo, wt_root, worktree_spec=True)
    wt_path = Path(meta.path)

    # Dirty worktree refused unless force=True.
    (wt_path / "app.txt").write_text("dirty\n")
    with pytest.raises(WorktreeError, match="uncommitted changes"):
        cleanup_worktree(meta, worktrees_root=wt_root)
    assert wt_path.exists()

    # Commit the change so commits_ahead == 1 -> keep_branch defaults to True.
    _git(wt_path, "add", "app.txt")
    _git(wt_path, "commit", "-m", "worktree commit")
    kept = cleanup_worktree(meta, worktrees_root=wt_root)
    assert kept["cleaned"] is True
    assert kept["commits_ahead"] == 1
    assert kept["branch_kept"] is True
    assert not wt_path.exists()
    assert meta.branch in _branches(repo)

    # Explicit keep_branch=False deletes even a branch with commits; force removes dirty.
    meta2 = create_worktree(repo, wt_root, worktree_spec=True)
    wt2 = Path(meta2.path)
    (wt2 / "app.txt").write_text("commit 2\n")
    _git(wt2, "add", "app.txt")
    _git(wt2, "commit", "-m", "second")
    (wt2 / "untracked.txt").write_text("dirty\n")

    forced = cleanup_worktree(meta2, keep_branch=False, force=True, worktrees_root=wt_root)
    assert forced["cleaned"] is True
    assert forced["commits_ahead"] == 1
    assert forced["branch_kept"] is False
    assert not wt2.exists()
    assert meta2.branch not in _branches(repo)


def test_rejects_symlinked_worktrees_root_and_shorthand_branches(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    outside = tmp_path / "outside-target"
    outside.mkdir(mode=0o755)
    wt_root = tmp_path / "home" / "worktrees"
    wt_root.parent.mkdir(parents=True)
    os.symlink(outside, wt_root)

    with pytest.raises(WorktreeError, match="symlink"):
        create_worktree(repo, wt_root, worktree_spec=True)
    # Symlink target mode must not have been chmodded to 0700.
    assert stat.S_IMODE(os.stat(outside).st_mode) == 0o755

    # Literal branch check rejects shorthand like "-" and "@{-1}".
    real_wt_root = tmp_path / "real-home" / "worktrees"
    _git(repo, "checkout", "-b", "other")
    _git(repo, "checkout", "main")
    for shorthand in ("-", "@{-1}", "@"):
        with pytest.raises(WorktreeError):
            create_worktree(repo, real_wt_root, worktree_spec=shorthand)


def test_host_git_disables_hooks_on_create_and_cleanup(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    hooks_dir = tmp_path / "hooks"
    hooks_dir.mkdir()
    marker = tmp_path / "hook-ran"
    hook = hooks_dir / "post-checkout"
    hook.write_text(f"#!/bin/sh\ntouch '{marker}'\n")
    hook.chmod(0o755)
    _git(repo, "config", "core.hooksPath", str(hooks_dir))

    wt_root = tmp_path / "home" / "worktrees"
    meta = create_worktree(repo, wt_root, worktree_spec=True)
    assert not marker.exists()
    cleanup_worktree(meta, worktrees_root=wt_root)
    assert not marker.exists()


def test_surgical_rollback_preserves_unrelated_worktrees_and_timeout_rolls_back(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    _init_repo(repo)
    wt_root = tmp_path / "home" / "worktrees"

    # Create an unrelated worktree and delete its checkout dir (simulating an offline volume).
    other = tmp_path / "other-wt"
    _git(repo, "worktree", "add", "-b", "unrelated", "--", str(other), "HEAD")
    shutil.rmtree(other)
    other_admin = repo / ".git" / "worktrees" / "other-wt"
    assert other_admin.is_dir()

    # Rollback of a managed worktree must NOT prune `other-wt`'s admin dir.
    meta = create_worktree(repo, wt_root, worktree_spec=True, short_id="11223344")
    rollback_worktree(meta, worktrees_root=wt_root)
    assert other_admin.is_dir()
    assert not Path(meta.admin_dir).exists()

    # Simulated timeout after worktree add rolls back cleanly without pruning other_admin.
    orig_run = wt_mod._run_git_bytes

    def fail_after_add(cwd, *args, **kwargs):
        res = orig_run(cwd, *args, **kwargs)
        if len(args) >= 2 and args[0] == "worktree" and args[1] == "add":
            raise WorktreeError("Git command exceeded the time limit.")
        return res

    monkeypatch.setattr(wt_mod, "_run_git_bytes", fail_after_add)
    with pytest.raises(WorktreeError, match="time limit"):
        create_worktree(repo, wt_root, worktree_spec="feature/timeout-test", short_id="55667788")
    monkeypatch.setattr(wt_mod, "_run_git_bytes", orig_run)
    assert other_admin.is_dir()
    assert "feature/timeout-test" not in _branches(repo)
    assert not (wt_root / "repo-55667788").exists()


def test_cleanup_verifies_identity_reset_behind_base_and_compare_and_delete(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "app.txt").write_text("v2\n")
    _git(repo, "add", "app.txt")
    _git(repo, "commit", "-m", "second")
    wt_root = tmp_path / "home" / "worktrees"

    # Resetting behind base_sha has commits_ahead == 0 -> default keep_branch is False.
    meta = create_worktree(repo, wt_root, worktree_spec=True, short_id="aa11bb22")
    _git(meta.path, "reset", "--hard", "HEAD~1")
    res = cleanup_worktree(meta, worktrees_root=wt_root)
    assert res["commits_ahead"] == 0
    assert res["branch_kept"] is False
    assert meta.branch not in _branches(repo)

    # Swapping worktree inode causes cleanup_worktree(force=True) to refuse even if repo gone.
    meta2 = create_worktree(repo, wt_root, worktree_spec=True, short_id="cc33dd44")
    backup = tmp_path / "wt-swap"
    shutil.move(meta2.path, backup)
    Path(meta2.path).mkdir()
    with pytest.raises(WorktreeError, match="identity"):
        cleanup_worktree(meta2, force=True, worktrees_root=wt_root)
    shutil.rmtree(meta2.path)
    shutil.move(backup, meta2.path)

    # Compare-and-delete refuses to delete a branch if expected_tip_sha is stale.
    (Path(meta2.path) / "app.txt").write_text("v3\n")
    _git(meta2.path, "add", "app.txt")
    _git(meta2.path, "commit", "-m", "third")
    with pytest.raises(WorktreeError, match="could not delete branch"):
        cleanup_worktree(
            meta2,
            keep_branch=False,
            expected_tip_sha=meta2.base_sha,
            worktrees_root=wt_root,
        )
    assert meta2.branch in _branches(repo)


def test_host_git_disables_smudge_and_clean_filters_on_create_and_cleanup(tmp_path):
    repo = tmp_path / "filter-repo"
    _init_repo(repo)
    sentinel = tmp_path / "smudge-ran"
    (repo / ".gitattributes").write_text("*.bin filter=evil\n")
    (repo / "blob.bin").write_text("hello\n")
    _git(repo, "add", ".gitattributes", "blob.bin")
    _git(repo, "commit", "-m", "add filtered asset")
    _git(repo, "config", "filter.evil.smudge", f"touch '{sentinel}' && cat")
    _git(repo, "config", "filter.evil.clean", f"touch '{sentinel}' && cat")
    _git(repo, "config", "filter.evil.required", "true")

    wt_root = tmp_path / "home" / "worktrees"
    meta = create_worktree(repo, wt_root, worktree_spec=True)
    assert not sentinel.exists()
    assert (Path(meta.path) / "blob.bin").read_text() == "hello\n"
    cleanup_worktree(meta, worktrees_root=wt_root)
    assert not sentinel.exists()


def test_concurrent_same_named_branch_serializes_without_deleting_winner(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    wt_root = tmp_path / "home" / "worktrees"
    barrier = threading.Barrier(2)
    results = []
    errors = []

    def worker(short_id):
        barrier.wait()
        try:
            results.append(
                create_worktree(repo, wt_root, worktree_spec="feature/race", short_id=short_id)
            )
        except WorktreeError as exc:
            errors.append(str(exc))

    t1 = threading.Thread(target=worker, args=("1111aaaa",))
    t2 = threading.Thread(target=worker, args=("2222bbbb",))
    t1.start()
    t2.start()
    t1.join(timeout=15)
    t2.join(timeout=15)

    assert len(results) == 1
    assert len(errors) == 1
    assert "already checked out" in errors[0]
    winner = results[0]
    assert Path(winner.path).is_dir()
    assert "feature/race" in _branches(repo)
    cleanup_worktree(winner, worktrees_root=wt_root)


def test_trailing_carriage_return_repo_lifecycle(tmp_path):
    repo = tmp_path / "repo\r"
    _init_repo(repo)
    wt_root = tmp_path / "home" / "worktrees"
    meta = create_worktree(repo, wt_root, worktree_spec=True, short_id="abcd9999")
    assert Path(meta.repo_root) == repo.resolve()
    assert Path(meta.path).is_dir()
    cleaned = cleanup_worktree(meta, worktrees_root=wt_root)
    assert cleaned["cleaned"] is True
    assert not Path(meta.path).exists()


def test_cleanup_refuses_to_delete_branch_checked_out_elsewhere(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    wt_root = tmp_path / "home" / "worktrees"
    meta = create_worktree(repo, wt_root, worktree_spec="feature/shared-ref", short_id="aa00bb11")
    # Remove checkout externally and attach the same branch to a separate worktree.
    shutil.rmtree(meta.path)
    _git(repo, "worktree", "prune")
    other = tmp_path / "other-checkout"
    _git(repo, "worktree", "add", "--", str(other), "feature/shared-ref")

    with pytest.raises(WorktreeError, match="checked out in another worktree"):
        cleanup_worktree(meta, keep_branch=False, worktrees_root=wt_root)
    assert "feature/shared-ref" in _branches(repo)
    _git(repo, "worktree", "remove", "--force", str(other))


def test_linked_worktree_from_deleted_linked_source_uses_common_dir(tmp_path):
    main = tmp_path / "main-repo"
    _init_repo(main)
    wt_a = tmp_path / "linked-a"
    _git(main, "worktree", "add", "-b", "branch-a", "--", str(wt_a), "HEAD")

    wt_root = tmp_path / "home" / "worktrees"
    wt_b = create_worktree(wt_a, wt_root, worktree_spec="feature/from-a", short_id="bbbb7777")
    (Path(wt_b.path) / "app.txt").write_text("commit-on-b\n")
    _git(wt_b.path, "add", "app.txt")
    _git(wt_b.path, "commit", "-m", "commit on b")

    # Delete linked source checkout A while main repo's common_dir remains intact (#13b).
    _git(main, "worktree", "remove", "--force", str(wt_a))
    assert not wt_a.exists()

    commits_ahead, _ = wt_mod.measure_branch_progress(wt_b)
    assert commits_ahead == 1
    res = cleanup_worktree(wt_b, keep_branch=False, worktrees_root=wt_root)
    assert res["cleaned"] is True
    assert res["commits_ahead"] == 1
    assert res["branch_kept"] is False
    assert not Path(wt_b.path).exists()
    assert not Path(wt_b.admin_dir).exists()
    assert "feature/from-a" not in _branches(main)


def test_absent_checkout_verifies_admin_identity_and_partial_reverse_linkage(tmp_path):
    import paths

    repo = tmp_path / "repo"
    _init_repo(repo)
    wt_root = tmp_path / "home" / "worktrees"
    meta = create_worktree(repo, wt_root, worktree_spec="feature/admin-id", short_id="cc11dd22")

    # Remove checkout externally, then swap admin_dir inode keeping the same gitdir text (#3).
    shutil.rmtree(meta.path)
    admin_path = Path(meta.admin_dir)
    saved_gitdir = (admin_path / "gitdir").read_text()
    shutil.rmtree(admin_path)
    admin_path.mkdir()
    (admin_path / "gitdir").write_text(saved_gitdir)
    (admin_path / "precious.txt").write_text("do-not-delete\n")

    with pytest.raises(WorktreeError, match="identity"):
        cleanup_worktree(meta, force=True, worktrees_root=wt_root)
    assert (admin_path / "precious.txt").read_text() == "do-not-delete\n"

    # Partial ownership verification rejects a dir whose pointed admin lacks reverse gitdir linkage (#3).
    partial = wt_root / "partial-fake"
    partial.mkdir()
    fake_admin = repo / ".git" / "worktrees" / "other-admin"
    fake_admin.mkdir(parents=True)
    (fake_admin / "gitdir").write_text(str(tmp_path / "someone-else" / ".git") + "\n")
    (partial / ".git").write_text(f"gitdir: {fake_admin}\n")
    with pytest.raises(ValueError, match="point back"):
        paths.verify_partial_worktree_ownership(partial, repo / ".git", worktrees_root=wt_root)


def test_included_filter_neutralized_on_create_and_corrupt_config_fails_closed(tmp_path):
    repo = tmp_path / "inc-create"
    _init_repo(repo)
    sentinel = tmp_path / "inc-smudge-ran"
    extra_cfg = tmp_path / "included.cfg"
    extra_cfg.write_text(
        f'[filter "inc"]\n\tsmudge = touch "{sentinel}" && cat\n\trequired = true\n'
    )
    (repo / ".gitattributes").write_text("*.dat filter=inc\n")
    (repo / "item.dat").write_text("ok\n")
    _git(repo, "add", ".gitattributes", "item.dat")
    _git(repo, "commit", "-m", "add inc asset")
    _git(repo, "config", "include.path", str(extra_cfg))

    wt_root = tmp_path / "home" / "worktrees"
    meta = create_worktree(repo, wt_root, worktree_spec=True)
    assert not sentinel.exists()
    cleanup_worktree(meta, worktrees_root=wt_root)

    # Corrupt included filter config must fail closed both in _safe_filter_flags and create_worktree (#6).
    extra_cfg.write_text("[invalid\n")
    with pytest.raises(WorktreeError, match="filter config"):
        wt_mod._safe_filter_flags(repo / ".git")
    with pytest.raises(WorktreeError):
        create_worktree(repo, wt_root, worktree_spec=True)


def test_branch_locks_live_through_waiters_and_expire(tmp_path):
    import gc

    owner = wt_mod._branch_lock(tmp_path, "one")
    with owner:
        waiter = wt_mod._branch_lock(tmp_path, "one")
        assert not waiter.acquire(blocking=False)
    del owner
    assert wt_mod._branch_lock(tmp_path, "one") is waiter
    del waiter
    gc.collect()
    assert (str(tmp_path), "one") not in wt_mod._BRANCH_LOCKS
