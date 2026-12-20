"""Run a command in its own process group with a foreground limit and bounded output.

Where the session has a server for jobs, a call can start in the background,
and a command still running at the timeout moves there instead of being killed
(jobs/).
"""

import os
import selectors
import subprocess
import time
from pathlib import Path
from typing import Literal

import operating_system
from core.control import Stopped
from components.shell.prompts import PROMPTS
from core.tools import Result, tool
from components.jobs import tool as jobtools
from components.jobs.process import drain, read_output, stop_and_close
from components.shell.output import OutputBuffer, output_parts
from components.sandbox import check as sandbox_check
from components.sandbox.sandbox import (
    FILESYSTEM_WALL_MARKS, NETWORK_WALL, NETWORK_WALL_MARKS, NOT_OUTSIDE,
    SandboxError, WALL, outside_crossing,
)
from components.shell.commands import prefix_words, prefixes

CUT_OUTPUT = (
    " Output after the kill was cut: a process outside its group still held it open."
)
NO_BACKGROUND = (
    "(Background jobs aren't available in this session, so it ran in the "
    "foreground.)"
)
BACKGROUND_READY = b"\0"
START_ERROR_BYTES = 8192
NOT_MOVED = (
    " It wasn't moved to the background: this session already runs {count} jobs, "
    "its limit."
)


def describe_outside(limits, context):
    return PROMPTS.text("outside_access" if context.get("outside") else "outside_unavailable")


def background_start_error(proc, stop):
    """Read setup stderr until the sandboxed shell starts or setup fails."""
    deadline = time.monotonic() + sandbox_check.CHECK_SECONDS
    output = bytearray()
    try:
        with proc.stderr as status, selectors.DefaultSelector() as selector:
            selector.register(status, selectors.EVENT_READ)
            while True:
                if stop is not None and stop.is_set():
                    raise Stopped()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise SandboxError("The sandbox did not start in time.")
                if not selector.select(min(remaining, 0.2)):
                    continue
                data = os.read(status.fileno(), START_ERROR_BYTES)
                if BACKGROUND_READY in data:
                    return None
                if not data:
                    try:
                        proc.wait(timeout=max(0, deadline - time.monotonic()))
                    except subprocess.TimeoutExpired:
                        raise SandboxError("The sandbox did not start in time.") from None
                    return output.decode(errors="replace")
                output.extend(data[:START_ERROR_BYTES - len(output)])
    except BaseException:
        stop_and_close(proc)
        raise


@tool(
    PROMPTS,
    injected=('sandbox', 'outside', 'stop', 'jobs', 'limits', 'offline_tools'),
    values={
        "shell": lambda limits, context: context.get("shell") or operating_system.probe().shell,
        "foreground_seconds": lambda limits, context: limits.get("command_foreground_seconds", 30),
        "outside_access": describe_outside,
    },
    summary=lambda args: args["command"],
    traits=("offline_read",),
    metadata={
        # A call with `background` starts a job (the jobs' cap)
        "jobs": {"starts_job": "background"},
        "permissions": {
            "crossing": outside_crossing,
            "crossing_uses_context": True,
            # "Don't ask again" grants each part's prefix (shell/commands.py)
            "grant": {
                "field": "prefixes",
                "dialect": lambda: operating_system.probe().dialect,
                "of": lambda args: prefixes(str(args.get("command", ""))),
                "words": prefix_words,
            },
        },
    },
)
def run_command(
    command: str, outside_sandbox: bool = False, reason: str = '', background: bool = False,
    cwd: str = None, timeout_seconds: int = None,
    mode: Literal["readOnly", "workspace"] = None, network: Literal["off"] = None,
    sandbox=None, outside=None, stop=None, jobs=None, limits=None, offline_tools=None,
):
    """`sandbox`, `outside`, `stop`, `jobs` and `limits` come from the session,
    never the model. `outside`: where an approved call to leave the sandbox
    runs; None when this session can't leave it. `jobs`: the session's server
    for background jobs; None when it has none. `limits`: its timeout and the
    output it keeps, as they stand (every session's tools get them).
    `reason` is for the ask (permissions/asks.py, jobs/hooks.py)."""
    box = sandbox
    if offline_tools:
        jobs = None
    timeout = limits["command_foreground_seconds"]
    if timeout_seconds is not None:
        if type(timeout_seconds) is not int or timeout_seconds <= 0 or timeout_seconds > timeout:
            raise ValueError(f"timeout_seconds must be a positive integer up to {timeout:g}.")
        timeout = timeout_seconds
    if mode is not None and outside_sandbox:
        raise SandboxError("Choose a narrower mode or an outside request separately.")
    note = ""
    if outside_sandbox is True:
        if outside is not None:
            box = outside
        elif box.sandboxed:
            note = NOT_OUTSIDE
    if mode is not None or network is not None:
        box = box.for_command(mode, network)
    directory = None
    if cwd is not None:
        if not cwd.strip():
            raise ValueError("cwd needs a directory.")
        directory = Path(os.path.abspath(box.workspace / os.path.expanduser(cwd)))
    if background is True and jobs is None:
        note = f"{note}\n{NO_BACKGROUND}" if note else NO_BACKGROUND
    starts_job = background is True and jobs is not None
    shell = operating_system.native("shell")
    check_start = starts_job and shell.signals_ready
    t0 = time.monotonic()
    try:
        argv = shell.command(command, box.private_tmp, background=starts_job)
        spec = box.prepare(
            argv, cwd=directory, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE if check_start else subprocess.STDOUT,
        )
        proc = jobs.spawn(box.spawn, spec) if jobs is not None else box.spawn(spec)
    except OSError as error:
        engine = operating_system.probe().sandbox.engine
        raise SandboxError(f"{engine} could not start: {error}") from None
    if check_start:
        error = background_start_error(proc, stop)
        if error is not None:
            proc.stdout.close()
            line = error.partition("\n")[0] or f"exit code {proc.returncode}"
            raise SandboxError(sandbox_check.cause_of(line))
    if starts_job:
        try:
            job_id = jobs.start(proc, command)
        except BaseException:
            stop_and_close(proc)
            raise
        result = jobtools.started_text(job_id)
        return Result(result + "\n\n" + note if note else result,
                      fields={"job_id": job_id})
    output = OutputBuffer(limits["command_output_kept_chars"])
    moved = False
    fields = {}
    try:
        try:
            read_output(proc, output, timeout=timeout, stop=stop)
        except subprocess.TimeoutExpired:
            if jobs is not None and jobs.has_room():
                # The rest of its output goes to the job; the pipe stays open
                job_id = jobs.start(proc, command, ran=time.monotonic() - t0)
                moved = True
                status = jobtools.moved_status(job_id, timeout)
                fields = {"job_id": job_id, "timed_out": True}
            else:
                operating_system.process_tree.stop_group(proc)
                status = f"Timed out after {timeout:g} s and was killed."
                fields = {"timed_out": True}
                if drain(proc, output):
                    status += CUT_OUTPUT
                if jobs is not None:
                    status += NOT_MOVED.format(count=jobs.limit)
        else:
            status = f"Exit code: {proc.returncode}"
            fields = {"exit_code": proc.returncode}
    except KeyboardInterrupt as error:
        # Ctrl+C doesn't reach our own process group, so end it here
        operating_system.process_tree.stop_group(proc)
        if drain(proc, output):
            error.output_detail = CUT_OUTPUT
        raise
    finally:
        if not moved:
            stop_and_close(proc)
    if moved:
        output.add(b"", final=True)
    seconds = time.monotonic() - t0
    head, result = output_parts(status, seconds, output)
    fields["wall_seconds"] = round(seconds, 1)
    if (not moved
            and sandbox_check.failed_to_start(proc.returncode, output.head)):
        if not box.sandboxed:
            raise SandboxError(sandbox_check.cause_of(output.head.splitlines()[0]))
        why = sandbox_check.why_it_cant_start()
        if why:
            cant = sandbox_check.CANT_START.format(why=why)
            note = f"{note}\n{cant}" if note else cant
    filesystem_wall = box.sandboxed and any(
        mark in result for mark in FILESYSTEM_WALL_MARKS)
    network_wall = not box.allow_network and any(
        mark in result for mark in NETWORK_WALL_MARKS)
    if filesystem_wall or network_wall:
        wall = WALL.format(walls=box.walls()) if box.sandboxed else NETWORK_WALL
        note = f"{note}\n{wall}" if note else wall
    if note:
        result = result + "\n\n" + note if result else "\n\n" + note
    # Moved to the background, it goes on: not a failure
    failed = not moved and fields.get("exit_code") != 0
    return Result(result, head=head, fields=fields, failed=failed)


# What this component offers the model, in the order it reads them; the
# assembly adds them to core's registry (core/tools.py, add)
TOOLS = (run_command,)
