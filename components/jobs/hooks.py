"""The cap on a session's running jobs: past it, starting another one is an
ask, decided as any ask in the mode (full has no running-jobs cap); the
jobs a turn the user interrupted leaves running; and those a rewind leaves
behind still running."""

from core import tools
from components.jobs.prompts import PROMPTS
from core.hooks import Hook

SUFFIXES = {1: "st", 2: "nd", 3: "rd"}


def ordinal(n):
    if 10 <= n % 100 <= 20:
        return f"{n}th"
    return f"{n}{SUFFIXES.get(n % 10, 'th')}"


class JobLimit(Hook):
    """Marks a background call past the running-jobs cap for the approver."""

    def before_tool(self, call):
        meta = tools.metadata_of(call.name, "jobs") or {}
        flag = meta.get("starts_job")
        if flag is None or call.args.get(flag) is not True:
            return None
        jobs = call.turn.session.tool_context.get("jobs")
        if jobs is None or jobs.has_room():
            return None
        why = str(call.args.get("reason") or "").strip() or "no reason given"
        count = jobs.count()
        call.notes["limit"] = {
            "rule": "job_limit",
            "action": "ask",
            "reason": (
                f"it would start a {ordinal(count + 1)} running job; this "
                f"session's limit is {jobs.limit}; reason: {why.rstrip('.')}"
            ),
            "about": (
                f"It would start a {ordinal(count + 1)} running job, past this "
                f"session's limit of {jobs.limit}."
            ),
        }
        return None


class RunningJobs(Hook):
    """Says which jobs still run when the user interrupts a turn, or rewinds
    past where they started: a job outlives its turn, and neither stops it."""

    def rewound(self, session, left):
        jobs = session.tool_context.get("jobs")
        if jobs is None:
            return ""
        there = {record.seq for record in left}
        running = [row for row in jobs.list() if row["state"] == "running"
                   and row.get("started_from_seq") in there]
        if not running:
            return ""
        named = ", ".join(row["id"] for row in running)
        return "\n" + PROMPTS.text("started_there", jobs=named)

    def interrupted(self, session):
        jobs = session.tool_context.get("jobs")
        if jobs is None:
            return ""
        running = [row for row in jobs.list() if row["state"] == "running"]
        if not running:
            return ""
        named = ", ".join(f"{row['id']} (`{row['command']}`)" for row in running)
        return "\n" + PROMPTS.notice("running", jobs=named)
