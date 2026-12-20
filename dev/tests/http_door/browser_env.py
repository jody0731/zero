"""Resolve the repo's node_modules for Node Playwright tests across worktrees."""

import os
import subprocess
from pathlib import Path

HERE = Path(__file__).resolve().parent


def repo_root(start=HERE):
    """Resolve the checkout root containing `start` via git."""
    done = subprocess.run(
        ["git", "-C", str(start), "rev-parse", "--show-toplevel"],
        capture_output=True, text=True,
    )
    if done.returncode == 0 and done.stdout.strip():
        return Path(done.stdout.strip()).resolve()
    return HERE.parents[2]


def node_modules_dir(repo=None):
    """Return `<main-repo>/node_modules`, resolving linked git worktrees."""
    root = repo_root() if repo is None else Path(repo).resolve()
    direct = root / "node_modules"
    if direct.is_dir():
        return direct
    done = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--git-common-dir"],
        capture_output=True, text=True,
    )
    if done.returncode == 0 and done.stdout.strip():
        common = Path(done.stdout.strip())
        if not common.is_absolute():
            common = (root / common).resolve()
        candidate = common.parent / "node_modules"
        if candidate.is_dir():
            return candidate
    return direct


def node_env(base=None, *, repo=None):
    """Environment dict for `node` with `NODE_PATH` pointing at node_modules."""
    env = dict(os.environ if base is None else base)
    modules = str(node_modules_dir(repo))
    existing = env.get("NODE_PATH", "")
    parts = [p for p in existing.split(os.pathsep) if p] if existing else []
    if modules not in parts:
        parts.insert(0, modules)
    env["NODE_PATH"] = os.pathsep.join(parts)
    return env
