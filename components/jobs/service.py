"""The jobs' service in the server (server/services.py): their rows, their notices,
check-ins, and the `job/list` and `job/stop` messages.

process.py runs a job's process; this keeps what the session's state needs.
A job's end, a check-in and a loss each reach its session as a `job` message in
the inbox, written in the same transaction as the job's row (store.py), so a
crash can't lose one. Jobs die with the server: a clean stop writes each one's
loss before it kills it, and the boot repair writes it for a crash. Under
systemd the server's unit takes a crashed server's jobs with it; a detached
server's are killed by the next boot repair, by process group, if their pid
still has the start time recorded for it (Codex's check).
"""

from dataclasses import replace
import threading
import time
import traceback
from pathlib import Path

from operating_system import process_tree
from server.services import Service, Refused
from components.jobs import process
from components.jobs import tool as jobtools
from components.jobs.store import SCHEMA, JobStore
from protocol.messages import SESSION_ID_ENV


class SessionJobs:
    """What one session's tools get as `jobs`: the server, bound to the session."""

    def __init__(self, service, sid, limits, log_of=None):
        self.service = service
        self.sid = sid
        # The session's limits as they stand (settings.LiveSettings)
        self.limits = limits
        # The session's log as it stands: a job keeps the record it was
        # started from (the call's), its newest
        self.log_of = log_of

    def spawn(self, start, spec):
        """Start a command with its session's identifier in the environment."""
        env = dict(spec.environment)
        env[SESSION_ID_ENV] = self.sid
        return process.SPAWNER.spawn(start, replace(spec, environment=tuple(env.items())))

    @property
    def limit(self):
        """Running jobs before another one asks: the session's max_jobs as
        it stands."""
        return self.limits["max_jobs"]

    def has_room(self):
        """Whether one more job fits under the cap without asking."""
        limit = self.limit
        if limit is None or limit <= 0:
            return True
        return len(self.service.store.jobs(self.sid, running=True)) < limit

    def count(self):
        return len(self.service.store.jobs(self.sid, running=True))

    def start(self, proc, command, ran=0.0):
        log = self.log_of() if self.log_of is not None else None
        started_from_seq = log.last_seq if log is not None else None
        return self.service.start(self.sid, proc, command, ran,
                                  started_from_seq)

    def now(self):
        return self.service.clock()

    def list(self):
        return self.service.store.jobs(self.sid)

    def row(self, id):
        row = self.service.store.job(id)
        return row if row is not None and row["session"] == self.sid else None

    def stop(self, id):
        return self.service.stop_job(id, by="model")

    def look(self, row, *, claims=None):
        """Its output since the model's last look; a look that sees the end takes
        the place of the end's notice."""
        files = self.service.files(row["id"])
        text, dropped, through = files.read_through(row["read_bytes"], final=row["state"] != "running")
        self.service.store.consume(row, through, claims)
        return text, dropped


class JobsService(Service):
    name = "jobs"
    schema = SCHEMA
    tables = ("jobs",)

    def __init__(self, tick=2.0, clock=time.time):
        """`tick`: how often check-ins are looked for, in seconds."""
        self.tick = tick
        self.clock = clock
        # Jobs running in this process: id → process.Job
        self.live = {}
        self.lock = threading.Condition(threading.Lock())
        self.starting_count = 0
        self.stopping = threading.Event()
        self.ticker = None

    def attach(self, runtime):
        """Its rows in the runtime's store; `wake()`, the runtime's dispatch
        after a notice is admitted."""
        super().attach(runtime)
        self.store = JobStore(runtime.store)
        self.folder = runtime.paths.state / "jobs"
        self.wake = runtime.wake

    def messages(self):
        return {"job/list": self.list_message, "job/stop": self.stop_message,
                "job/read": self.read_message}

    def list_message(self, request):
        """A session's jobs, ended ones too; or every running
        one."""
        sid = request.get("session")
        if sid is not None and not isinstance(sid, str):
            raise Refused("session must be a string")
        return {"ok": True, "jobs": self.rows(sid)}

    def read_message(self, request):
        """A person's read never advances the model's output cursor."""
        identifier = request.get("job")
        if not isinstance(identifier, str):
            raise Refused("job/read needs the job's id")
        row = self.store.job(identifier)
        if row is None:
            raise Refused("no such job")
        if "tail_bytes" in request:
            limit = request["tail_bytes"]
            if type(limit) is not int or not 1 <= limit <= 262144:
                raise Refused("tail_bytes must be between 1 and 262144.")
            output, omitted_bytes = self.files(identifier).recent(limit)
        else:
            output, omitted_bytes = self.files(identifier).read(0)
        return {"ok": True, "job": listed_row(row, time.time()),
                "output": output, "omitted_bytes": omitted_bytes}

    def stop_message(self, request):
        job = request.get("job")
        if not isinstance(job, str):
            raise Refused("job/stop needs the job's id, a string")
        return {"ok": True, "stopped": self.stop_job(job, by="user")}

    def rows(self, sid=None):
        """A session's jobs, ended ones too, or every running one; each with
        its state in words (`state_text`), as the model reads it, so a client needs
        no harness code to say it."""
        rows = self.running_jobs() if sid is None else self.store.jobs(sid)
        now = time.time()
        return [listed_row(row, now) for row in rows]

    def session(self, sid, limits, log_of=None):
        return SessionJobs(self, sid, limits, log_of)

    def wait_result(self, sid, job_id, *, elapsed, claims):
        jobs = self.session(sid, None)
        row = jobs.row(job_id)
        if row is None:
            return f"Unknown job {job_id}."
        if not elapsed and row["state"] == "running":
            return None
        return jobtools.read_output(jobs, row, claims=claims)

    def fork_effects(self, sid, left):
        started = {record.seq for record in left}
        jobs = [row["id"] for row in self.store.jobs(sid, running=True)
                if row.get("started_from_seq") in started]
        if jobs:
            return "\nParent jobs running when this fork was made: " + ", ".join(jobs)
        return ""

    def session_built(self, sid, session):
        """The session's tools start jobs through the server, up to its limit
        as it stands."""
        session.tool_context["jobs"] = self.session(
            sid, session.tool_context["limits"], lambda: session.log)

    def busy_with(self):
        return {"jobs": [row["id"] for row in self.running_jobs()]}

    def refuse_delete(self, sid):
        if self.store.jobs(sid, running=True):
            return "a job of this session is running; stop it first"
        return None

    def session_files(self, sid):
        """Each job's output."""
        found = []
        for job in self.store.jobs(sid):
            found += sorted(self.folder.glob(f"{job['id']}.*"))
        return found

    def annotate(self, rows):
        if rows:
            counts = {item["session"]: item for item in self.store.counts([row["id"] for row in rows])}
            for row in rows:
                jobs = counts.get(row["id"])
                row["jobs"] = jobs["running"] if jobs else 0
                row["finished_jobs"] = jobs["finished"] if jobs else 0

    def settled(self, sid):
        return {"jobs": [row["id"] for row in self.store.jobs(sid, running=True)]}

    def files(self, id):
        return process.OutputFiles(self.folder / id)

    def last_output(self, row):
        """The output the model hasn't looked at, for a notice."""
        return self.files(row["id"]).read(row["read_bytes"])[0]

    def start(self, sid, proc, command, ran=0.0,
              started_from_seq=None):
        """Record a running process as a job and start its pump. `ran`: how
        long it already ran in the foreground (a command moved at the
        foreground timeout). The first check-in counts from now."""
        with self.lock:
            accepting = not self.stopping.is_set()
            if accepting:
                self.starting_count += 1
        if not accepting:
            process.stop_and_close(proc)
            raise Refused("The job service is stopping.")
        try:
            with self.runtime.tree_stop_gate.shared():
                return self._start_job(sid, proc, command, ran, started_from_seq)
        finally:
            with self.lock:
                self.starting_count -= 1
                self.lock.notify_all()

    def _start_job(self, sid, proc, command, ran, started_from_seq):
        recorded = False
        try:
            id = process.new_id()
            now = self.clock()
            next_checkin_at = now + jobtools.FIRST_CHECKIN
            if self.runtime.is_stopping_tree_locked(sid):
                raise Refused("This session tree is stopping.")
            if why := self.runtime.refuse_admit_reason(sid):
                raise Refused(why)
            self.store.add_job(
                id, sid, command, proc.pid, now - ran,
                next_checkin_at, process_tree.pid_start(proc.pid), started_from_seq,
            )
            recorded = True
            job = process.Job(id, proc, self.files(id), self.ended)
            with self.lock:
                if self.stopping.is_set():
                    raise Refused("The job service is stopping.")
                if self.ticker is None:
                    ticker = threading.Thread(target=self.run_ticker, name="jobs", daemon=True)
                    ticker.start()
                    self.ticker = ticker
                job.start()
                self.live[id] = job
            return id
        except BaseException:
            process.stop_and_close(proc)
            if recorded:
                self.store.settle_job(
                    id, state="lost", exit_code=proc.returncode, ended_at=self.clock(),
                )
            raise

    def ended(self, job, code):
        """Runs in the job's thread once its process is gone. Its end is
        settled whatever fails here: else the row stays running for a job
        that is gone, and keeps the server up until the next start."""
        try:
            self.settle_end(job, code)
        except Exception:
            traceback.print_exc()
            try:
                self.store.settle_job(job.id, state="lost", exit_code=code,
                                      ended_at=self.clock())
            except Exception:
                # The store itself failed: the next start's repair reports it
                traceback.print_exc()
        finally:
            with self.lock:
                if self.live.get(job.id) is job:
                    self.live.pop(job.id, None)
                    if not self.live:
                        self.lock.notify_all()

    def _suppress_job_notice(self, sid):
        """Whether job notices for `sid` must be suppressed under an active tree stop."""
        if self.runtime.is_stopping_descendant(sid):
            return True
        if not self.runtime.is_stopping_tree(sid):
            return False
        info = self.runtime.store.session(sid)
        return info is not None and info.get("started_by") == "zero"

    def settle_end(self, job, code):
        woke = False
        # Shutdown owns the loss notice and any recovery at the next boot.
        if job.stopped_by == "shutdown":
            return
        now = self.clock()
        row = self.store.job(job.id)
        if job.stopped_by in ("model", "ancestor_stop"):
            # The model or an ancestor stop already settled it; emit no notice/wake
            self.store.settle_job(
                job.id, state="stopped", exit_code=code, ended_at=now,
                stopped_by=job.stopped_by,
            )
            return
        state = "stopped" if job.stopped_by else "ended"
        settled = {**row, "state": state, "exit_code": code, "ended_at": now,
                   "stopped_by": job.stopped_by}
        text, summary = self.end_notice(settled, row, now)
        if job.output_error:
            detail = f"Job output failed: {job.output_error}"
            text, summary = f"{text}\n{detail}", f"{summary}\n{detail}"
        with self.runtime.tree_stop_gate.shared():
            if (self._suppress_job_notice(row["session"])
                    or job.stopped_by in ("model", "ancestor_stop")):
                self.store.settle_job(
                    job.id, state=state, exit_code=code, ended_at=now,
                    stopped_by=job.stopped_by,
                )
            else:
                woke = self.store.settle_job(
                    job.id, notice=(f"job:{job.id}:end", text, summary),
                    state=state, exit_code=code, ended_at=now,
                    stopped_by=job.stopped_by,
                )
        if woke:
            self.wake()

    def end_notice(self, settled, row, now):
        """A job's end as its notice says it, (text, summary): with the
        output the model hasn't looked at, or none if that can't be read."""
        try:
            last = self.last_output(row)
        except OSError:
            traceback.print_exc()
            last = ""
        return jobtools.ended_notice(settled, last, now)

    def stop_job(self, id, by):
        """Stop a running job: True if it was running."""
        with self.lock:
            job = self.live.get(id)
        return job is not None and job.stop(by)

    def stop_session_work(self, sid, *, by="ancestor_stop"):
        """Stop all live background jobs owned by `sid`, returning handles to await."""
        if by == "root_stop":
            return ()
        rows = self.store.jobs(sid, running=True)
        job_ids = {row["id"] for row in rows}
        with self.lock:
            targets = [self.live[jid] for jid in job_ids if jid in self.live]
        stopped = []
        for job in targets:
            job.stop(by)
            stopped.append(job)
        return stopped

    def wait_stopped_work(self, handles, deadline):
        """Join stopped job threads up to monotonic `deadline` (ownership-based reap)."""
        settled = True
        for job in handles:
            remaining = max(0.0, deadline - time.monotonic())
            job.thread.join(timeout=remaining)
            if (
                job.thread.is_alive()
                or job.proc.poll() is None
                or process_tree.has_children(job.proc.pid)
            ):
                process_tree.stop_group(job.proc)
                remaining = max(0.0, deadline - time.monotonic())
                job.thread.join(timeout=remaining)
            if (
                job.thread.is_alive()
                or job.proc.poll() is None
                or process_tree.has_children(job.proc.pid)
            ):
                settled = False
        return settled

    def running_jobs(self):
        return self.store.jobs(running=True)

    def check_ins(self):
        """A notice for each running job past its check-in time; the next one
        comes after as long again as it has run so far."""
        now = self.clock()
        woke = False
        for row in self.running_jobs():
            if row["next_checkin_at"] > now:
                continue
            count = row["checkin_count"] + 1
            text, summary = jobtools.checkin_notice(row, self.last_output(row),
                                                    now)
            notice = (f"job:{row['id']}:checkin:{count}", text, summary)
            following = now + (now - row["started_at"])
            with self.runtime.tree_stop_gate.shared():
                if self._suppress_job_notice(row["session"]):
                    continue
                woke |= self.store.settle_job(
                    row["id"], notice=notice, checkin_count=count,
                    next_checkin_at=following,
                )
        if woke:
            self.wake()

    def run_ticker(self):
        while True:
            with self.lock:
                if self.lock.wait_for(lambda: self.stopping.is_set() or not self.live, self.tick):
                    self.ticker = None
                    return
            try:
                self.check_ins()
            except Exception:
                # A failed look is tried again at the next tick
                traceback.print_exc()

    def begin(self):
        """Report interrupted jobs. A new live job starts the check-in clock."""
        now = self.clock()
        for row in self.running_jobs():
            if row["id"] in self.live:
                continue
            process_tree.kill_leftover(row)
            text, summary = jobtools.lost_notice(row, self.last_output(row), now,
                                                 crashed=True)
            self.store.settle_job(
                row["id"], notice=(f"job:{row['id']}:lost", text, summary),
                state="lost",
                ended_at=now,
            )
        self.stopping.clear()

    def _record_shutdown(self, job):
        now = self.clock()
        row = self.store.job(job.id)
        try:
            output = self.last_output(row)
        except OSError:
            traceback.print_exc()
            output = ""
        text, summary = jobtools.lost_notice(row, output, now, crashed=False)
        self.store.settle_job(
            job.id, notice=(f"job:{job.id}:lost", text, summary),
            state="lost", ended_at=now,
        )

    def shutdown(self):
        """Close admission and reap every child even when a loss cannot be recorded."""
        with self.lock:
            self.stopping.set()
            self.lock.notify_all()
            ticker = self.ticker
            live = list(self.live.values())
        for job in live:
            try:
                job.stop("shutdown", before_signal=self._record_shutdown)
            except Exception:
                # A row still running on disk will be repaired at the next boot.
                traceback.print_exc()
        for job in live:
            job.thread.join(timeout=5)
            if not job.done.is_set():
                process_tree.stop_group(job.proc)
            # done covers the child. The worker still owns settlement and notification.
            job.thread.join()
        # A check-in already in progress still owns a read or write on the store.
        if ticker is not None:
            ticker.join()
        # A registration overtaken by shutdown reaps its child and settles
        # the row before the runtime can close the store.
        with self.lock:
            self.lock.wait_for(lambda: self.starting_count == 0)


# A job's row as job/list gives it (protocol/messages.py's row.job): its
# fields by the jobs table's columns they come from, so a column renamed
# there changes no reply
JOB_COLUMNS = ("id", "session", "command", "pid", "state", "exit_code",
               "started_at", "ended_at", "stopped_by")


def listed_row(row, now):
    """A job, from its row in the jobs table, with its state in words."""
    return {**{name: row[name] for name in JOB_COLUMNS},
            "state_text": jobtools.state_text(row, now)}
