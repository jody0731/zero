"""The `job` tool, and the texts the model reads of a job: its start, its
move to the background, its notices.

A job owns its process (process.py). What a job is in the session's state (its
row, its notices, its check-ins) belongs to the server that hands a session its
`jobs` (service.py); without one there are no jobs, and the shell runs
everything in the foreground.
"""

import time

from core import tools
from components.jobs.prompts import PROMPTS
from core.tools import tool

# A job's messages to its session: notices, not the user's words; the
# system message names who sends them (the assembly adds them to core's
# attribution.NOTICES)
SOURCE = "job"
NOTICE_SENDERS = {SOURCE: "a background job"}

# A job checks in first after this, then each time it has run
# as long again
FIRST_CHECKIN = 30 * 60

NOT_HERE = "Background jobs aren't available in this session."


def minutes(seconds):
    if seconds < 60:
        return f"{int(seconds)} s"
    whole = round(seconds / 60)
    if whole < 120:
        return f"{whole} min"
    return f"{whole // 60} h {whole % 60} min"


# The notice outlives the turn: without this fact the model slept in its turn
# until the notice came. Both halves, in the words a subagent's start uses
ENDS = (
    "A notice comes when it ends: while a turn is running, at its next step; "
    "once the turn has ended, the notice starts a new one. "
    "Ending a turn or changing the task leaves this job running; its lifetime "
    "remains yours to manage."
)


def started_text(id):
    return f"Started in the background as {id}. {ENDS}"


def moved_status(id, timeout):
    return (
        f"Still running after {timeout:g} s; moved to the background as {id}. "
        f"{ENDS}"
    )


def state_text(row, now):
    if row["state"] == "running":
        text = f"running {minutes(now - row['started_at'])}"
        return text
    took = minutes((row["ended_at"] or now) - row["started_at"])
    if row["state"] == "ended":
        return f"ended: exit code {row['exit_code']} after {took}"
    if row["state"] == "stopped":
        return f"stopped by the {row['stopped_by']} after {took}"
    return f"lost when ZERO stopped, after {took}"


def tail(text):
    """A notice's output: all that is unread, whole; past its share, the
    context component saves it to a file (context/hooks.py)."""
    return text.strip("\n")


def with_output(summary, last):
    """A notice: its summary, then the output since the model last looked."""
    return f"{summary} Last output:\n{tail(last) or '(none)'}"


def ended_notice(row, last, now):
    """A job's end: (the notice, its summary without the output)."""
    summary = (f"Background job {row['id']} {state_text(row, now)}. Command: "
               f"`{row['command']}`.")
    return with_output(summary, last), summary


def lost_notice(row, last, now, crashed):
    how = (
        "when ZERO or the machine went down" if crashed
        else "when ZERO was stopped"
    )
    ran = minutes(now - row["started_at"])
    summary = (
        f"Background job {row['id']} was cut off {how}, after running "
        f"{'at least ' if crashed else ''}{ran}. Its outcome is unknown. "
        f"Command: `{row['command']}`."
    )
    return with_output(summary, last), summary


def checkin_notice(row, last, now):
    ran = minutes(now - row["started_at"])
    where = f"has run {ran}"
    summary = (
        f"Check-in: background job {row['id']} {where}; it is still running. "
        f"Command: `{row['command']}`."
    )
    return with_output(summary, last), summary


def job_summary(args):
    """Summarize the job named by the call and the action it takes."""
    if args.get("id") is None:
        return "job: list this session's jobs"
    if args.get("stop") is True:
        return f"job {args['id']}: stop"
    if seconds := args.get("wait_seconds"):
        return f"job {args['id']}: wait up to {seconds} s"
    return f"job {args['id']}: look"


def check(args):
    seconds = args.get("wait_seconds", 0)
    if type(seconds) not in (float, int) or not 0 <= seconds <= 3600:
        return "wait_seconds must be between 0 and 3600."
    if seconds and (not args.get("id") or args.get("stop")):
        return "Waiting needs a job id and stop=false."


MEANS_STARTED = " (`{tool}` with `{argument}`)"


def started_with(text, context=None):
    """`text` ({started}) with the tool and argument that start a job, as
    that tool declares them; nothing where no tool offered starts one."""
    starter = next(((name, meta["starts_job"])
                    for name, meta in tools.tools_with_metadata("jobs", context)
                    if meta.get("starts_job")), None)
    return "" if starter is None else text.format(tool=starter[0],
                                                  argument=starter[1])


def means(context):
    """What a background job is for, where the session has a server for
    jobs; None where it hasn't."""
    if context.get("jobs") is None:
        return None
    return PROMPTS.text("means", started=started_with(MEANS_STARTED, context))


@tool(
    PROMPTS,
    injected=('jobs',),
    summary=job_summary,
    validate=check,
    traits=("changing",),
    metadata={
        "permissions": {"needs_permission": lambda args: args.get("stop") is True},
        # A means only where the session has a server for jobs
        "prompt": {"means": means},
    },
)
def job(id: str = None, stop: bool = False, wait_seconds: float = 0, jobs=None):
    """`jobs`: the session's jobs, from its server; None means there are none.
    The output since the last look comes whole: past its share, the context
    component saves it to a file. `stop` is the model's argument: the turn's stop flag,
    which the session hands every tool that names it, skips a name the tool's
    arguments hold (core/tools.py, run)."""
    if jobs is None:
        return NOT_HERE
    if id is None:
        rows = jobs.list()
        if not rows:
            return "No background jobs in this session."
        now = jobs.now()
        return "\n".join(
            f"{r['id']}  {state_text(r, now)}  {r['command']}" for r in rows
        )
    row = jobs.row(id)
    if row is None and not str(id).startswith("job-"):
        # The id as a model may write it, without its prefix
        id = f"job-{id}"
        row = jobs.row(id)
    if row is None:
        return f"Unknown job {id}."
    if stop is True:
        if jobs.stop(id):
            return f"Stop requested for {id}."
        current = jobs.row(id) or row
        if current["state"] == "running":
            return f"Stop pending for {id}."
        return f"{id} wasn't running: {state_text(current, jobs.now())}."
    if wait_seconds and row["state"] == "running":
        return tools.Observation({"job_id": id, "deadline": time.time() + wait_seconds})
    return read_output(jobs, row)


def read_output(jobs, row, *, claims=None):
    id = row["id"]
    lines = []
    text, dropped = jobs.look(row, claims=claims)
    lines.append(f"{id}: {state_text(row, jobs.now())}. Command: `{row['command']}`")
    if dropped:
        lines.append(
            f"[{dropped} bytes of its output were not kept.]"
        )
    lines.append("Output since your last look:")
    lines.append(text if text else "(no new output)")
    return "\n".join(lines)


# What this component offers the model, in the order it reads them; the
# assembly adds them to core's registry (core/tools.py, add)
TOOLS = (job,)
