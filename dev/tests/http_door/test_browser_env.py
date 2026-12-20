"""Verify NODE_PATH resolution across the main checkout and linked worktrees."""

import os
from pathlib import Path
import subprocess

from browser_env import node_env, node_modules_dir, repo_root


def git(folder, *args):
    return subprocess.run(
        ["git", "-C", str(folder), *args],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


def test_without_git_metadata_the_source_root_still_owns_node_modules(tmp_path):
    assert repo_root(tmp_path) == Path(__file__).resolve().parents[3]


def test_node_modules_resolves_through_linked_git_worktree(tmp_path):
    repo = tmp_path / "main-repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "Tester")
    git(repo, "config", "user.email", "tester@example.invalid")
    (repo / "README.md").write_text("hi\n")
    git(repo, "add", "README.md")
    git(repo, "commit", "-q", "-m", "init")
    modules = repo / "node_modules"
    modules.mkdir()
    linked = tmp_path / "linked-wt"
    git(repo, "worktree", "add", "--detach", str(linked), "HEAD")
    try:
        assert node_modules_dir(repo) == modules.resolve()
        assert node_modules_dir(linked) == modules.resolve()
        env = node_env({"NODE_PATH": "/other"}, repo=linked)
        assert env["NODE_PATH"].split(os.pathsep) == [str(modules.resolve()), "/other"]
    finally:
        git(repo, "worktree", "remove", "--force", str(linked))
