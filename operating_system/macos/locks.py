"""Advisory file-description locks on Darwin."""

from operating_system.posix_locks import lock, unlock


def remove_new_lock(directory, name, fd):
    # A waiter can already be holding the inode. Retain the empty lock file.
    return
