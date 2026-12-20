"""Collect a bounded command and reap the whole process group on interruption."""

import subprocess

from operating_system import process_tree


def collect(proc, spec, *, input=None, text=False, timeout=None):
    try:
        out, err = proc.communicate(
            input.encode("utf-8") if isinstance(input, str) else input, timeout=timeout,
        )
    except BaseException:
        process_tree.stop_group(proc)
        proc.communicate()
        raise
    if text:
        out, err = (block.decode("utf-8", errors="replace") for block in (out, err))
    return subprocess.CompletedProcess(spec.argv, proc.returncode, out, err)
