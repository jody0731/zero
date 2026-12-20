"""Locate optional plans, evaluation suites and verification scripts outside the checkout."""

import os
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def directory(root=ROOT):
    """ZERO_LAB_DIR may name either the lab checkout or its agents/zero directory."""
    if configured := os.environ.get("ZERO_LAB_DIR"):
        folder = Path(configured).expanduser().resolve()
        product = folder / "agents/zero"
        return product if product.is_dir() else folder

    candidates = [path for path in root.parent.glob("*/agents/zero") if path.is_dir()]
    # Linked worktrees may have older plans and scripts. Prefer the primary checkout.
    primary = [path for path in candidates if (path.parents[1] / ".git").is_dir()]
    choices = primary or candidates
    if len(choices) > 1:
        raise RuntimeError("Multiple lab checkouts found. Set ZERO_LAB_DIR to select one.")
    return next(iter(choices), None)


def required():
    folder = directory()
    if folder is None or not folder.is_dir():
        raise FileNotFoundError("This command needs the lab. Set ZERO_LAB_DIR to its agents/zero directory.")
    return folder
