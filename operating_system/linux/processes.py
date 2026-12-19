"""Bounded startup and teardown for owned child processes."""

import os
import signal
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, suppress

from operating_system.linux.process_identity import PROC, ProcessTarget, direct_children_of, process_owner, process_parent

from operating_system.computer_processes import STOP_TIMEOUT_SECONDS, VISIBLE_STOP_TIMEOUT_SECONDS, stop_process, wait_for

VIRTUAL_DESKTOP = "ZERO_VIRTUAL_DESKTOP"


class Spawner:
    """Keep bwrap's parent thread alive after each turn finishes."""

    def __init__(self):
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="computer-spawner")

    def popen(self, argv, **options):
        return self.pool.submit(subprocess.Popen, argv, **options).result()


SPAWNER = Spawner()


def process_matches(pid, name, value):
    try:
        return value in (PROC / str(pid) / name).read_bytes().split(b"\0")
    except OSError:
        return False


def _strict_process_owner(pid):
    lines = (PROC / str(pid) / "status").read_text(errors="replace").splitlines()
    for line in lines:
        key, sep, rest = line.partition(":")
        if sep and key == "Uid":
            uid = rest.split()
            if uid and uid[0].isdecimal():
                return int(uid[0])
            break
    raise OSError(f"Could not determine owner for process {pid}.")


def uses_profile(pid, profile, *, strict=False):
    if type(pid) is not int or pid <= 1:
        return False
    marker = os.fsencode(f"--user-data-dir={profile}")
    if not strict:
        return process_owner(pid, PROC) == os.getuid() and process_matches(pid, "cmdline", marker)
    if _strict_process_owner(pid) != os.getuid():
        return False
    return marker in (PROC / str(pid) / "cmdline").read_bytes().split(b"\0")


def stop_profile_process(pid, profile):
    """Pin the recovered PID before checking its exact Chrome profile argument."""
    if type(pid) is not int or pid < 2:
        return
    try:
        target = ProcessTarget(pid, os.pidfd_open(pid))
    except (ProcessLookupError, OverflowError):
        return
    try:
        if target.wait_exited(0):
            return
        try:
            matched = uses_profile(pid, profile, strict=True)
        except (FileNotFoundError, ProcessLookupError):
            if target.wait_exited(0):
                return
            raise
        if not matched:
            return
        with suppress(ProcessLookupError):
            target.send_signal(signal.SIGTERM)
            if not target.wait_exited(VISIBLE_STOP_TIMEOUT_SECONDS):
                target.send_signal(signal.SIGKILL)
                if not target.wait_exited(STOP_TIMEOUT_SECONDS):
                    raise TimeoutError("The private browser did not exit.")
    finally:
        target.close()


def stop_process_tree(process, *others, desktop_folder=None):
    """Stop the tracked trees and apps that reparented after their launcher exited."""
    processes = [child for child in (process, *others) if child is not None]
    marker = None if desktop_folder is None else os.fsencode(f"{VIRTUAL_DESKTOP}={desktop_folder}")
    uid = os.getuid()
    with ExitStack() as handles:
        targets = {}

        def add(pid, matches):
            if pid in targets:
                return
            try:
                target = ProcessTarget(pid, os.pidfd_open(pid))
            except ProcessLookupError:
                return
            if process_owner(pid, PROC) == uid and matches(pid) and not target.wait_exited(0):
                targets[pid] = target
                handles.callback(target.close)
            else:
                target.close()

        def discover():
            for child in processes:
                if child.poll() is None:
                    add(child.pid, lambda pid: process_parent(pid, PROC) == os.getpid()
                        and child.poll() is None)
            if marker is not None:
                for entry in PROC.iterdir():
                    if entry.name.isdecimal() and process_matches(entry.name, "environ", marker):
                        add(int(entry.name), lambda pid: process_matches(pid, "environ", marker))
            parents = list(targets.values())
            while parents:
                parent = parents.pop()
                if parent.wait_exited(0):
                    continue
                for pid in direct_children_of(parent.pid):
                    if pid not in targets:
                        add(pid, lambda child: process_parent(child, PROC) == parent.pid
                            and not parent.wait_exited(0))
                        if pid in targets:
                            parents.append(targets[pid])

        def signal_and_wait(live, signum, deadline):
            for target in live:
                with suppress(ProcessLookupError):
                    target.send_signal(signum)
            for target in live:
                target.wait_exited(max(0, deadline - time.monotonic()))

        discover()
        signal_and_wait(targets.values(), signal.SIGTERM, time.monotonic() + STOP_TIMEOUT_SECONDS)
        # A launcher can reparent a child while it is shutting down.
        deadline = time.monotonic() + STOP_TIMEOUT_SECONDS
        while True:
            discover()
            live = [target for target in targets.values() if not target.wait_exited(0)]
            if not live:
                break
            if time.monotonic() >= deadline:
                raise TimeoutError("Processes on the virtual desktop did not exit.")
            signal_and_wait(live, signal.SIGKILL, deadline)
        for child in processes:
            stop_process(child)
