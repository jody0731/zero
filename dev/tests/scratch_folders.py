"""The folders tests make outside pytest's own, each kind under one parent of
its own, so a run cut off leaves them in one place and none straight in the
home folder; what a run left there is cleared at the next (`clear_stale`).

- In /tmp (TMP_TESTS): ZERO homes, short for their sockets, and sockets.
- In the home, hidden (HOME_TESTS): what must sit in the home, as the VM's
  guest sees it (it has a /tmp and /var/tmp of its own), and folders the
  sandbox must see there.
- On /var/tmp's disk (DISK_TESTS): the VM's disks and the throwaway machines'
  layers, which need a real disk (hard links from their caches).
"""

import os
import shutil
import tempfile
import time
from pathlib import Path

TMP_TESTS = Path(tempfile.gettempdir()) / f"zero-tests-{os.getuid()}"
HOME_TESTS = Path(os.path.expanduser("~")) / ".cache" / "zero-tests"
DISK_TESTS = Path("/var/tmp") / f"zero-tests-{os.getuid()}"
# A folder this old is a run's that was cut off: no test runs this long
STALE_SECONDS = 3600


def scratch_folder(parent, prefix):
    """A new folder of the test's own under `parent`, the user's alone."""
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix=f"{prefix}-", dir=parent))


def scratch_name(parent, prefix):
    """A path under `parent` that no test has used, not made (a test that
    checks it is never made)."""
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    return parent / f"{prefix}-{os.urandom(8).hex()}"


def remove_tree(path):
    shutil.rmtree(path, ignore_errors=True)


def clear_stale(parent, prefix, remove=remove_tree, now=None):
    """Remove what runs cut off left under `parent`: its `prefix` folders
    older than STALE_SECONDS (a run alongside keeps its fresh ones), each with
    `remove` (a VM's stops it first); the paths removed."""
    now = time.time() if now is None else now
    removed = []
    try:
        entries = list(parent.iterdir())
    except FileNotFoundError:
        return removed
    for entry in entries:
        if not entry.name.startswith(f"{prefix}-"):
            continue
        try:
            age = now - entry.lstat().st_mtime
        except FileNotFoundError:
            continue
        if age < STALE_SECONDS:
            continue
        if entry.is_dir() and not entry.is_symlink():
            remove(entry)
        else:
            entry.unlink(missing_ok=True)
        removed.append(entry)
    return removed
