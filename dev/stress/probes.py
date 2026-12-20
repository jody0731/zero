"""The probes: timers put into the real server from outside, at the stages of
its pipeline, so the stress run times ZERO as it ships without changing a line
of it. `install()` wraps each stage's function or lock where it is defined;
`dump()` writes what they saw.

A stage is timed as a span (its wall time, and the CPU its thread spent in it:
wall less CPU is waiting, on a lock, the disk or Python's one thread), as a
lock's wait and hold, or as a count. Each thread keeps its own samples, so the
probes add no lock of their own. The table of stages is STAGES, in the order
of the pipeline; a part rebuilt keeps its stages' names, so a run after the
change is read against the run before it (report.py's gate).
"""

import array
import functools
import json
import math
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from dev.stress.stats import summary, worst_each_second

# Each stage the server's probes time: (name, what it is). A name's first word
# is its part of the pipeline; "(count)" marks a count, every other a time in
# seconds. The run's own stages (a message's wait, the screen's) are run.py's.
STAGES = (
    ("socket: a request answered", "one request's reply, from its line read "
     "to its reply built (session/send, session/list, server/hello, ...)"),
    ("socket: an event written", "one event of a watch written to its "
     "connection (a blocked client holds it)"),
    ("watchers: an event's wait to go out", "from a record or draft put on a "
     "watcher's queue to its write"),
    ("watchers: a record's work", "what follows each record written: the "
     "ended mark, the watchers, the context meter"),
    ("watchers: the session list read", "the whole list built for a list "
     "watch, at each change"),
    ("watchers: rows in a list (count)", "how many sessions each list sent "
     "holds"),
    ("admission: a message admitted", "session/send's admit: checks, the "
     "inbox row committed"),
    ("dispatch: runners started", "a dispatch: the waiting sessions read, a "
     "runner thread started for each"),
    ("dispatch: a message's wait in the inbox", "from a message's row "
     "committed to its turn starting"),
    ("locks: the database's lock, wait", "the one SQLite connection's lock; "
     "from 7.5.2, a write's wait in the writer's queue for its transaction"),
    ("locks: the database's lock, hold", "before 7.5.2: every read and "
     "write held it, so its p95 is mostly a read's"),
    ("locks: the database's writer, hold", "from 7.5.2: the writer's commit "
     "of a batch, its flush; no read waits on it (not the lock's hold above, "
     "which held reads, so the two aren't compared)"),
    ("locks: the runtime's lock, wait", "the runtime's state: runners, "
     "running turns, admission; from 7.5.2, the door to its table of "
     "sessions"),
    ("locks: the runtime's lock, hold", ""),
    ("locks: a session's own lock, wait", "from 7.5.2: a session's own "
     "state (admission, its runner's next message, its turn's end)"),
    ("locks: a session's own lock, hold", ""),
    ("locks: the watchers' lock, wait", "the table of watchers (before "
     "7.5.2; since, each session's watchers are read without a lock)"),
    ("locks: the watchers' lock, hold", ""),
    ("locks: a session's file lock", "a session's lock file taken"),
    ("database: a transaction", "BEGIN to COMMIT, the caller's writes "
     "included; from 7.5.2, a write handed to the writer until committed"),
    ("database: writes a transaction (count)", "from 7.5.2: how many writes "
     "the writer commits together"),
    ("database: a commit", "COMMIT in WAL mode with synchronous NORMAL"),
    ("database: a query", "a read under the lock"),
    ("logs: a record written", "one flushed append, synced at a state boundary"),
    ("logs: a log read whole", "a session's log read and parsed"),
    ("request: the hooks before a call", "before_model's hooks (the room, "
     "the limits)"),
    ("request: the messages copied and sent", "from the loop's call to the "
     "model's call: the messages copied, the tools' schemas"),
    ("model: until the stream opens", "the HTTP request sent, its headers "
     "back"),
    ("model: the first chunk", "from the stream open to its first chunk "
     "that carries something (the model server's own wait included)"),
    ("model: a chunk folded", "one chunk parsed into the draft"),
    ("model: a draft to the watchers", "each chunk's draft put to the "
     "session's watchers"),
    ("model: a call, whole", "the agent's model call, from the request to "
     "the reply's end (the model server's pacing included)"),
    ("tools: bash", "a command in the sandbox, start to result"),
    ("tools: start_subagent", ""),
    ("tools: wait", "held until a subagent's report comes"),
    ("sandbox: the box's arguments", "bwrap mount plan for a command"),
    ("subagents: one started", "start_subagent's session made and admitted"),
    ("python: a thread's wait to run", "a thread that sleeps 5 ms: how much "
     "later than that it runs again (Python's one thread at a time)"),
)
STAGE_NAMES = tuple(name for name, _ in STAGES)
# How long the Python heartbeat sleeps between its looks, in seconds
HEARTBEAT_SECONDS = 0.005


class Recorder:
    """Samples by stage, each thread's in arrays of its own: (at, value, CPU)
    triples, `at` on the monotonic clock every process shares."""

    def __init__(self):
        self.local = threading.local()
        self.lock = threading.Lock()
        self.buffers = []

    def buffer(self, stage):
        mine = getattr(self.local, "buffers", None)
        if mine is None:
            mine = self.local.buffers = {}
        found = mine.get(stage)
        if found is None:
            found = mine[stage] = array.array("d")
            # Once per thread and stage: the dump finds every buffer here
            with self.lock:
                self.buffers.append((stage, found))
        return found

    def add(self, stage, at, value, cpu=math.nan):
        self.buffer(stage).extend((at, value, cpu))

    def samples(self):
        """{stage: [(at, value, cpu)]} of every thread."""
        with self.lock:
            buffers = list(self.buffers)
        found = {}
        for stage, values in buffers:
            rows = found.setdefault(stage, [])
            for i in range(0, len(values) - 2, 3):
                rows.append((values[i], values[i + 1], values[i + 2]))
        return found

    def nbytes(self):
        with self.lock:
            return sum(len(b) * b.itemsize for _, b in self.buffers)


RECORDER = Recorder()
# When the session begins preparing a model call on this thread.
REQUEST_TIMING = threading.local()


def span(stage, function, name=None):
    """`function` timed as `stage` (or name(*args) for a stage that depends on
    the call): wall time and its thread's CPU."""

    @functools.wraps(function)
    def timed(*args, **kwargs):
        at, cpu = time.monotonic(), time.thread_time()
        try:
            return function(*args, **kwargs)
        finally:
            RECORDER.add(name(*args, **kwargs) if name else stage, at,
                         time.monotonic() - at, time.thread_time() - cpu)

    return timed


class TimedLock:
    """A lock whose every acquire records its wait and every release its
    hold; a Condition built on it works as on the plain lock."""

    def __init__(self, name):
        self.inner = threading.Lock()
        self.wait_stage = f"locks: {name}, wait"
        self.hold_stage = f"locks: {name}, hold"
        self.since = 0.0
        self.owner = None

    def acquire(self, blocking=True, timeout=-1):
        at = time.monotonic()
        got = self.inner.acquire(blocking, timeout)
        if got:
            now = time.monotonic()
            RECORDER.add(self.wait_stage, at, now - at)
            self.since = now
            self.owner = threading.get_ident()
        return got

    def release(self):
        since = self.since
        self.owner = None
        self.inner.release()
        RECORDER.add(self.hold_stage, since, time.monotonic() - since)

    def locked(self):
        return self.inner.locked()

    def __enter__(self):
        self.acquire()
        return True

    def __exit__(self, *args):
        self.release()

    # threading.Condition's ways in: its wait lets go of the lock and takes it
    # back, each counted as here
    def _is_owned(self):
        return self.owner == threading.get_ident()

    def _release_save(self):
        self.release()

    def _acquire_restore(self, state):
        self.acquire()


class TimedDatabase:
    """The store's SQLite connection, its COMMIT timed (the disk's flush)."""

    def __init__(self, db):
        object.__setattr__(self, "db", db)

    def execute(self, sql, *args):
        if sql == "COMMIT":
            at, cpu = time.monotonic(), time.thread_time()
            try:
                return self.db.execute(sql, *args)
            finally:
                RECORDER.add("database: a commit", at, time.monotonic() - at,
                             time.thread_time() - cpu)
        return self.db.execute(sql, *args)

    def __getattr__(self, name):
        return getattr(self.db, name)

    def __setattr__(self, name, value):
        setattr(self.db, name, value)


class TimedApi:
    """A model API (model/apis/) as complete() calls it, the stream's opening,
    its first chunk and each chunk's fold timed."""

    def __init__(self, api, began):
        self.api = api
        self.began = began
        self.opened = None
        self.first = None

    def open_stream(self, *args, **kwargs):
        stream = self.api.open_stream(*args, **kwargs)
        self.opened = time.monotonic()
        RECORDER.add("model: until the stream opens", self.began,
                     self.opened - self.began)
        return stream

    def fold(self, draft, item):
        at, cpu = time.monotonic(), time.thread_time()
        carried = self.api.fold(draft, item)
        now = time.monotonic()
        RECORDER.add("model: a chunk folded", at, now - at,
                     time.thread_time() - cpu)
        if carried and self.first is None and self.opened is not None:
            self.first = now
            RECORDER.add("model: the first chunk", self.opened, now - self.opened)
        return carried

    def __getattr__(self, name):
        return getattr(self.api, name)


def timed_complete(complete):
    @functools.wraps(complete)
    def timed(api, *args, **kwargs):
        at, cpu = time.monotonic(), time.thread_time()
        sent = getattr(REQUEST_TIMING, "call_model_at", None)
        if sent is not None:
            REQUEST_TIMING.call_model_at = None
            RECORDER.add("request: the messages copied and sent", sent, at - sent)
        try:
            return complete(TimedApi(api, at), *args, **kwargs)
        finally:
            RECORDER.add("model: a call, whole", at, time.monotonic() - at,
                         time.thread_time() - cpu)

    return timed


def heartbeat(stop):
    """Python's one thread, felt: a thread that sleeps a little and records how
    much later than asked it runs again."""
    while not stop.is_set():
        at = time.monotonic()
        time.sleep(HEARTBEAT_SECONDS)
        late = time.monotonic() - at - HEARTBEAT_SECONDS
        RECORDER.add("python: a thread's wait to run", at, max(late, 0.0))


def install(scratch_list=None):
    """Every stage's probe, put into ZERO's modules (imported here, as the
    server's main would). `scratch_list`: a file each scratch folder the
    sandbox makes is written to, so the run removes exactly those."""
    import core.hooks
    import core.llm
    import core.loop
    import components.sandbox.sandbox as sandbox_mod
    import server.runtime
    import server.server
    import server.store
    import sessions.lock
    import sessions.log
    import components.subagents.service as subagents_service

    Server = server.server.Server
    Server.answer = span("socket: a request answered", Server.answer)
    Server.send_event = emitted(Server.send_event)

    Runtime = server.runtime.Runtime
    runtime_init = Runtime.__init__

    @functools.wraps(runtime_init)
    def init(self, *args, **kwargs):
        runtime_init(self, *args, **kwargs)
        if hasattr(self, "door"):
            # 7.5.2 on: the door to the table, and each session's own lock
            self.door = TimedLock("the runtime's lock")
            self.activity = threading.Condition(self.door)
            self.make_lock = lambda: TimedLock("a session's own lock")
        else:
            self.lock = TimedLock("the runtime's lock")
            self.changed = threading.Condition(self.lock)
            self.watch_lock = TimedLock("the watchers' lock")

    Runtime.__init__ = init
    Runtime.admit = span("admission: a message admitted", Runtime.admit)
    Runtime.dispatch = span("dispatch: runners started", Runtime.dispatch)
    Runtime.appended = span("watchers: a record's work", Runtime.appended)
    Runtime.sessions = listed(Runtime.sessions)
    Runtime.draft = span("model: a draft to the watchers", Runtime.draft)
    Runtime.run_turn = waited_in_inbox(Runtime.run_turn)
    server.runtime.Watcher.put = put_stamped(server.runtime.Watcher.put)
    if hasattr(server.runtime.Watcher, "_take_draft"):
        server.runtime.Watcher._take_draft = draft_taken_stamped(
            server.runtime.Watcher._take_draft
        )

    Store = server.store.Store
    store_init = Store.__init__
    one_writer = hasattr(server.store, "Writer")

    @functools.wraps(store_init)
    def store(self, *args, **kwargs):
        store_init(self, *args, **kwargs)
        if one_writer:
            self.writer.db = TimedDatabase(self.writer.db)
        else:
            self.lock = TimedLock("the database's lock")
            self.db = TimedDatabase(self.db)

    Store.__init__ = store
    if one_writer:
        # 7.5.2 on: a write's wait for the writer, its batch's transaction
        Store.write = span("database: a transaction", Store.write)
        Write = server.store.Write
        Write.__init__ = put_at_stamped(Write.__init__)
        Writer = server.store.Writer
        Writer.commit = batch_timed(Writer.commit)
    else:
        Store.transaction = timed_transaction(Store.transaction)
    Store.query = span("database: a query", Store.query)

    sessions.log.Log.append = span("logs: a record written", sessions.log.Log.append)
    sessions.log.Log.records = span("logs: a log read whole",
                                    sessions.log.Log.records)
    sessions.lock.SessionLock.acquire = span("locks: a session's file lock",
                                             sessions.lock.SessionLock.acquire)

    Hooks = core.hooks.HookRunner
    Hooks.decide = span(None, Hooks.decide, name=lambda self, name, *args: (
        "request: the hooks before a call" if name == "before_model"
        else f"hooks: {name}"))

    Session = core.loop.Session
    call_model = Session.call_model

    @functools.wraps(call_model)
    def stamped_call(self, step):
        REQUEST_TIMING.call_model_at = time.monotonic()
        return call_model(self, step)

    Session.call_model = stamped_call
    Session.execute = span(None, Session.execute,
                           name=lambda self, call: f"tools: {call.name}")

    # complete() is imported by name where it is called: each copy is wrapped
    original = core.llm.complete
    wrapped = timed_complete(original)
    for module in list(__import__("sys").modules.values()):
        if getattr(module, "complete", None) is original:
            module.complete = wrapped

    Sandbox = sandbox_mod.Sandbox
    Sandbox.mount_plan = span("sandbox: the mount plan", Sandbox.mount_plan)
    if scratch_list is not None:
        Scratch = sandbox_mod.Scratch
        Scratch.path = scratch_listed(Scratch.path, Path(scratch_list))

    Service = subagents_service.SubagentsService
    Service.start = span("subagents: one started", Service.start)

    stop = threading.Event()
    threading.Thread(target=heartbeat, args=(stop,), name="stress-heartbeat",
                     daemon=True).start()
    return stop


# When each event was put on a watcher's queue, by its id, until it is written:
# (when, the event), the event held so its id can't be another's meanwhile
PUT_AT = {}
# The most stamps kept: a draft replaced in the queue is never written
PUT_AT_MOST = 100_000


def put_stamped(put):
    @functools.wraps(put)
    def stamped(self, event):
        if len(PUT_AT) >= PUT_AT_MOST:
            PUT_AT.clear()
        PUT_AT[id(event)] = (time.monotonic(), event)
        return put(self, event)

    return stamped


def draft_taken_stamped(take_draft):
    @functools.wraps(take_draft)
    def stamped(self, buffer):
        event = take_draft(self, buffer)
        if event is not None:
            stamp = PUT_AT.get(id(buffer))
            if stamp is not None and stamp[1] is buffer:
                if len(PUT_AT) >= PUT_AT_MOST:
                    PUT_AT.clear()
                PUT_AT[id(event)] = (stamp[0], event)
        return event

    return stamped


def emitted(send_event):
    @functools.wraps(send_event)
    def timed(self, conn, name, event, protocol):
        at, cpu = time.monotonic(), time.thread_time()
        stamp = PUT_AT.pop(id(event), None)
        if stamp is not None and stamp[1] is event:
            RECORDER.add("watchers: an event's wait to go out", stamp[0],
                         at - stamp[0])
        try:
            return send_event(self, conn, name, event, protocol)
        finally:
            RECORDER.add("socket: an event written", at, time.monotonic() - at,
                         time.thread_time() - cpu)

    return timed


def listed(sessions):
    @functools.wraps(sessions)
    def timed(self, *args, **kwargs):
        at, cpu = time.monotonic(), time.thread_time()
        rows = sessions(self, *args, **kwargs)
        RECORDER.add("watchers: the session list read", at, time.monotonic() - at,
                     time.thread_time() - cpu)
        RECORDER.add("watchers: rows in a list (count)", at, len(rows))
        return rows

    return timed


def waited_in_inbox(run_turn):
    @functools.wraps(run_turn)
    def timed(self, sid, row, *args, **kwargs):
        created = row.get("created_at")
        if created is not None:
            # The row's time is the wall clock's, as the store writes it
            RECORDER.add("dispatch: a message's wait in the inbox", time.monotonic(),
                         max(time.time() - created, 0.0))
        return run_turn(self, sid, row, *args, **kwargs)

    return timed


def timed_transaction(transaction):
    @contextmanager
    @functools.wraps(transaction)
    def timed(self, *args, **kwargs):
        at, cpu = time.monotonic(), time.thread_time()
        try:
            with transaction(self, *args, **kwargs) as db:
                yield db
        finally:
            RECORDER.add("database: a transaction", at, time.monotonic() - at,
                         time.thread_time() - cpu)

    return timed


# When each write was handed to the writer, by its id while it waits
WRITE_PUT_AT = {}


def put_at_stamped(init):
    @functools.wraps(init)
    def stamped(self, *args, **kwargs):
        init(self, *args, **kwargs)
        WRITE_PUT_AT[id(self)] = time.monotonic()

    return stamped


def batch_timed(commit):
    """The writer's commit of a batch as its hold, and each write's wait
    for it as the database's lock's wait (what a write waited for before
    7.5.2 too)."""

    @functools.wraps(commit)
    def timed(self, batch):
        at = time.monotonic()
        for write in batch:
            put = WRITE_PUT_AT.pop(id(write), None)
            if put is not None:
                RECORDER.add("locks: the database's lock, wait", put, at - put)
        RECORDER.add("database: writes a transaction (count)", at, len(batch))
        try:
            return commit(self, batch)
        finally:
            RECORDER.add("locks: the database's writer, hold", at,
                         time.monotonic() - at)

    return timed


SCRATCH_LOCK = threading.Lock()


def scratch_listed(path, listing):
    @functools.wraps(path)
    def listed_path(self):
        new = self.made is None
        made = path(self)
        if new:
            with SCRATCH_LOCK, open(listing, "a") as stream:
                stream.write(made + "\n")
        return made

    return listed_path


def dump(out, window=None):
    """What the probes saw within `window` (from, to: the monotonic clock;
    None: all of it), each stage's summary of its values and of its CPU, and
    each second's worst, written to `out` as JSON."""
    start, end = window or (-math.inf, math.inf)
    found = {}
    series = {}
    for stage, rows in RECORDER.samples().items():
        rows = [r for r in rows if start <= r[0] <= end]
        if not rows:
            continue
        found[stage] = summary([r[1] for r in rows])
        cpu = summary([r[2] for r in rows])
        if cpu is not None:
            found[stage]["cpu_total"] = cpu["total"]
        series[stage] = worst_each_second([(r[0], r[1]) for r in rows],
                                          start if start > -math.inf else rows[0][0])
    Path(out).write_text(json.dumps({
        "stages": found,
        "series": series,
        "probe_bytes": RECORDER.nbytes(),
    }))
