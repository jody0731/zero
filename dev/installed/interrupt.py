"""Stop an unmodified installed coordinator at one durable filesystem boundary.

This module runs only as the proof process. The driver kills the process on
another OS handle while it is blocked, so no finally blocks can clean up.
"""

from pathlib import Path
import sys


_, code, operation, boundary, marker = sys.argv
sys.path.insert(0, code)

from installation import install_folder, transaction
import maintenance
import paths


def pause(name):
    if name == boundary:
        Path(marker).write_text(name, encoding="utf-8")
        sys.stdin.buffer.read(1)
        raise AssertionError("The proof driver exited before killing the coordinator.")


promote = paths.promote_file
unlink = Path.unlink
commit = install_folder.InstallFolder.commit
save = transaction.save
remove = paths.remove_inside


def promoting(source, target):
    result = promote(source, target)
    if Path(target).parent.name.startswith(".backup-") and Path(target).name == "config.toml":
        pause("mid-swap")
    return result


def unlinking(path, *args, **kwargs):
    if path.name == "swap.json":
        pause("before-home")
    result = unlink(path, *args, **kwargs)
    if path.name == "swap.json":
        pause("after-home")
    return result


def committing(store, version, state):
    pause("before-pointer")
    commit(store, version, state)
    pause("after-pointer")


def saving(store, journal, phase, **fields):
    save(store, journal, phase, **fields)
    if phase in (transaction.MAINTAIN, transaction.COMMIT, transaction.RESTART):
        pause(phase)


def removing(folder, name, *args, **kwargs):
    if name == "update_transaction.json":
        pause("after-receipt")
    return remove(folder, name, *args, **kwargs)


paths.promote_file = promoting
Path.unlink = unlinking
install_folder.InstallFolder.commit = committing
transaction.save = saving
paths.remove_inside = removing
maintenance.main("apply", operation)
