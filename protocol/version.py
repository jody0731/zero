"""Wire compatibility and engine identity.

The engine manifest enumerates the installed application. The shipping
repository adds sources, documentation and installers listed separately.
"""

import hashlib
import re
import sys
from pathlib import Path

from protocol import PROTOCOL

OLDEST = 15
# Capabilities required of a shared installed server by both launch tracks.
REQUIRED_FEATURES = ("interactive_terminal", "updates")
# A CHANGELOG section's heading: the release it is for
RELEASE_HEADING = re.compile(r"(?m)^## (\d+(?:\.\d+)*)\b")
# ZERO's folder
ROOT = Path(__file__).resolve().parents[1]
# What stays on the development side: the tests and evals, and the records of
# how the generation was built
LEFT_OUT = ("dev", "DESIGN.md", "CHANGES.md")


def manifest(root, name):
    """Read an exact inventory. Entries are canonical relative POSIX names."""
    inventory = Path(root) / "protocol" / (name + ".txt")
    names = inventory.read_text(encoding="utf-8").splitlines()
    if not names or names != sorted(set(names)):
        raise ValueError(f"Expected a sorted, unique manifest in {inventory}")
    for text in names:
        relative = Path(text)
        if (not relative.parts or relative.anchor or ".." in relative.parts
                or "\\" in text or ":" in text or relative.as_posix() != text
                or relative.parts[0] in LEFT_OUT):
            raise ValueError(f"Bad path {text!r} in {inventory}")
    return names


def engine_files(root=ROOT):
    """The runtime's application files. Its Python is identified separately."""
    return tuple(Path(name) for name in manifest(root, "engine"))


def shipped_files(root=ROOT):
    """The complete shipping repository, including everything in the engine."""
    names = manifest(root, "engine") + manifest(root, "repository")
    if len(set(names)) != len(names):
        raise ValueError("A repository addition is already in the engine manifest.")
    return [Path(name) for name in sorted(names)]


def ships(relative, root=ROOT):
    return Path(relative) in shipped_files(root)


def build_hash(root=ROOT):
    """Hash exactly the installed engine sources and this Python build."""
    root = Path(root)
    digest = hashlib.sha256(sys.version.encode() + b"\0")
    for relative in engine_files(root):
        digest.update(relative.as_posix().encode() + b"\0"
                      + (root / relative).read_bytes() + b"\0")
    return digest.hexdigest()[:12]


def release(root=ROOT):
    """ZERO's release this code is, its CHANGELOG's newest section; "" for
    a copy without one."""
    try:
        found = RELEASE_HEADING.search((Path(root) / "CHANGELOG.md").read_text(encoding="utf-8"))
    except OSError:
        return ""
    return found.group(1) if found else ""


def release_order(text):
    """A release as numbers to compare ("0.7.6.1" → (0, 7, 6, 1)); () for
    none."""
    try:
        return tuple(int(part) for part in text.split(".")) if text else ()
    except ValueError:
        return ()
