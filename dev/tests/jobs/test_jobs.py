"""Background jobs and their notices.

The runtime runs in-process with scripted models; commands are real processes
in the session's real bwrap sandbox.
"""

import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

import assembly
import settings
from components.jobs import process as jobs_process, tool as jobs_tool
from core import attribution, entries
from core.asking import PARK
from core.timeline import LogRecord
from server.main import build_runtime
from helpers import Reader, attach_ask_when, unsent
from server.store import Store
from components.jobs.store import JobStore
from dev.evalkit.scripted import ScriptedModel
from sessions.log import Log
from test_park import TOUCH_ASKS, FakeConsent
from test_runtime import send
from components.jobs.process import SPAWNER, OutputFiles
from components.sandbox.sandbox import Sandbox


def short_timeout(monkeypatch, seconds):
    """A shorter wait before a command moves to the background, for the
    sessions made from here (their limits) and bash called bare."""
    monkeypatch.setitem(settings.DEFAULTS, "command_foreground_seconds", seconds)


def bg(command, **extra):
    return {"tools": [("run_command", {"command": command, "background": True, **extra})]}


def job(**args):
    return {"tools": [("job", args)]}


def fg(command):
    return {"tools": [("run_command", {"command": command})]}


def wait_for(condition, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return False


def records(paths, sid):
    return Log(paths.sessions / f"{sid}.jsonl").records()


def results(paths, sid):
    return [
        r.entry.get("result")
        for r in records(paths, sid)
        if entries.has(r.entry, "tool_result")
    ]


def notices(paths, sid):
    return [r.entry for r in records(paths, sid)
            if entries.has(r.entry, "notice") and r.entry.get("source") == "job"]


def settle(runtime):
    """Every job ended and every turn done."""
    jobs = runtime.services["jobs"]
    assert wait_for(lambda: not jobs.running_jobs()), "a job is still running"
    runtime.dispatch()
    assert runtime.wait(timeout=10), "the runtime didn't go idle"


@pytest.fixture
def serving(paths, tmp_path):
    """serving(models, mode=..., ask_when=..., consent=..., **options) → a started
    Runtime whose sessions get their scripted model by their first message."""
    made = []

    def make(models, mode=None, ask_when=None, consent=None, **options):
        def session(sid, info, log=None, ask=PARK):
            built = assembly.server_session(
                paths, sid, info, log=log, ask=ask, client=models[info["title"]],
                instructions=None, workspace=tmp_path / "workspace",
                workspace_writes=True,
            )
            return attach_ask_when(built, ask_when, confinement=info.get("confinement"))

        consent = consent or FakeConsent()
        runtime = build_runtime(
            paths, session, model="scripted",
            make_consent=lambda model: consent, tick=0.05, **options,
        )
        runtime.start()
        made.append(runtime)
        return runtime

    yield make
    for runtime in made:
        runtime.stop(timeout=5)


@pytest.fixture
def ids(monkeypatch):
    """Job ids in order: job-000001, job-000002, ..."""
    count = iter(range(1, 1000))
    monkeypatch.setattr(jobs_process, "new_id", lambda: f"job-{next(count):06d}")


def held(name, then):
    """A command that waits for the file `name` in the workspace, then runs."""
    return f"until [ -e {name} ]; do sleep 0.05; done; {then}"


def release(runtime, tmp_path, name):
    # Under load the reply's record can land before the box makes the folder
    (tmp_path / "workspace").mkdir(parents=True, exist_ok=True)
    (tmp_path / "workspace" / name).touch()


def start(runtime, text, mode=None):
    sid = send(runtime, text, mode=mode)["session"]
    assert runtime.wait(timeout=10)
    return sid


# ------------------------------------------------------------ the output files


def test_output_files_keep_everything_under_the_cap(tmp_path):
    files = OutputFiles(tmp_path / "job-1", head=10, tail=10)
    files.add(b"hello ")
    files.add(b"world")
    assert files.read(0) == ("hello world", 0)
    assert files.read(6) == ("world", 0)
    assert files.size == 11


def test_output_files_past_the_cap_keep_the_start_and_end(tmp_path):
    files = OutputFiles(tmp_path / "job-1", head=4, tail=4)
    files.add(b"abcd" + b"1111" + b"2222" + b"3333" + b"wxyz")
    assert files.size == 20
    text, dropped = files.read(0)
    # The start, then the last one or two tail files; the middle counted
    assert text.startswith("abcd") and text.endswith("wxyz")
    assert dropped == 20 - len(text)
    assert dropped >= 4
    # A cursor inside the dropped middle says how much it missed
    text, dropped = files.read(5)
    assert text.endswith("wxyz") and dropped > 0
    # And the files on disk are bounded
    total = sum(p.stat().st_size for p in tmp_path.iterdir())
    assert total <= 4 + 2 * 4


def test_live_job_reader_returns_only_the_contiguous_tail(tmp_path):
    files = OutputFiles(tmp_path / "job", head=4, tail=4)
    assert files.recent(8) == ("", 0)
    files.add(b"abcdef")
    assert files.recent(5) == ("bcdef", 1)
    files.add(b"ghijklmnop")
    assert files.recent(20) == ("ijklmnop", 8)
    assert files.recent(3) == ("nop", 13)
    assert files.read_through(0) == ("abcdijklmnop", 4, 16)


def test_output_files_reopen_after_a_restart(tmp_path):
    files = OutputFiles(tmp_path / "job-1", head=4, tail=4)
    files.add(b"abcdefghijklmnop")
    again = OutputFiles(tmp_path / "job-1", head=4, tail=4)
    assert again.size == 16
    assert again.read(0) == files.read(0)


# ------------------------------------------------------------ the spawner


def started_by_a_thread(spawn):
    """Start argv from a short-lived thread, as a runner thread does."""
    box = {}

    def run():
        box["proc"] = spawn()
        # A runner thread lives on past the command's start (bwrap sets its
        # death signal as it starts), then leaves when its turn ends
        time.sleep(0.3)

    thread = threading.Thread(target=run)
    thread.start()
    thread.join()
    return box["proc"]


def test_a_sandboxed_command_outlives_the_thread_that_asked_for_it(tmp_path):
    # Kept: its scratch folder goes with it
    box = Sandbox(tmp_path / "ws")
    spec = box.prepare(["bash", "-c", "sleep 1; echo alive"], stdout=subprocess.PIPE)
    proc = started_by_a_thread(lambda: SPAWNER.spawn(box.spawn, spec))
    assert proc.wait(timeout=10) == 0
    assert proc.stdout.read() == b"alive\n"


def test_without_the_spawner_it_dies_with_its_thread(tmp_path):
    # Why the spawner exists: bwrap's --die-with-parent follows the thread
    # Kept: its scratch folder goes with it
    box = Sandbox(tmp_path / "ws")
    spec = box.prepare(["bash", "-c", "sleep 1; echo alive"], stdout=subprocess.PIPE)
    proc = started_by_a_thread(lambda: box.spawn(spec))
    proc.wait(timeout=10)
    assert proc.stdout.read() == b""


def tagged(notice):
    """A job's notice as the model reads it."""
    return f'<notice from="job">\n{attribution.delivered_text(notice)}\n</notice>'


def test_an_interrupted_turn_says_which_jobs_still_run(scripted):
    # A job outlives a stopped turn (seen once: a demo server kept
    # running after the user stopped the work)
    from core.control import Control

    class Jobs:
        def list(self):
            return [
                {"id": "job-3f9a2c", "state": "running",
                 "command": "python3 demo.py --port 8765"},
                {"id": "job-0b1c2d", "state": "ended", "command": "true"},
            ]

    session, _ = scripted([])
    session.tool_context["jobs"] = Jobs()
    control = Control()
    control.stop.set()
    assert session.run(session.open_turn("q", control=control)) == "interrupted"
    [note] = [r for r in session.log.records() if r.entry.get("kind") == "interrupted"]
    assert note.entry.get("text") == (
        '<notice from=\"environment\">\nThe user interrupted this turn.\n</notice>\n<notice from="job">\n'
        'These background jobs are still running: job-3f9a2c (`python3 demo.py --port 8765`).\n'
        '</notice>'
    )


def test_an_interrupted_turn_with_no_job_running_says_only_that(scripted):
    from core.control import Control

    session, _ = scripted([])
    control = Control()
    control.stop.set()
    session.run(session.open_turn("q", control=control))
    [note] = [r for r in session.log.records() if r.entry.get("kind") == "interrupted"]
    assert note.entry.get("text") == "<notice from=\"environment\">\nThe user interrupted this turn.\n</notice>"


# ------------------------------------------------------------ starting a job


def test_a_background_call_returns_at_once_and_its_end_comes_as_a_notice(
    serving, paths
):
    models = {"q": ScriptedModel([
        bg("sleep 0.5; echo done"),
        {"content": "started"},
        {"content": "it finished"},
    ])}
    runtime = serving(models)
    t0 = time.monotonic()
    sid = start(runtime, "q")
    assert time.monotonic() - t0 < 5
    first = results(paths, sid)[0]
    assert first.startswith("Started in the background as job-")
    assert jobs_tool.ENDS in first
    settle(runtime)
    [notice] = notices(paths, sid)
    assert attribution.delivered_text(notice).startswith("Background job job-")
    assert "ended: exit code 0" in attribution.delivered_text(
        notice
    ) and "done" in attribution.delivered_text(notice)
    # Whose it is, the tag says; what a notice is, the system message once
    assert "from the user" not in attribution.delivered_text(notice)
    # It started its own turn, which the model answered
    seen = models["q"].calls[-1][-1]
    assert seen["role"] == "user" and unsent(seen["content"]) == tagged(notice)
    assert "environment | job | subagent" in models["q"].calls[-1][0]["content"]
    row = runtime.services["jobs"].store.job(first.split()[5].rstrip("."))
    assert row["state"] == "ended" and row["exit_code"] == 0
    snapshot = {"id": row["session"]}
    runtime.services["jobs"].annotate([snapshot])
    assert (snapshot["jobs"], snapshot["finished_jobs"]) == (0, 1)
    # Data beside the words: the call's job, as bash declares it, and the
    # notice's summary without the output, which the judge reads
    [call] = [r for r in records(paths, sid) if entries.has(r.entry, "tool_result")]
    assert call.entry.get("fields") == {"job_id": row["id"]} and "failed" not in (
        call.entry.fields or {}
    )
    assert (
        notice.get("summary")
        == attribution.delivered_text(notice).split(" Last output:")[0]
    )
    assert notice.get("summary").endswith("Command: `sleep 0.5; echo done`.")


def test_a_command_still_running_at_the_timeout_moves_to_the_background(
    serving, paths, monkeypatch
):
    short_timeout(monkeypatch, 0.5)
    models = {"q": ScriptedModel([
        fg("echo early; sleep 1.5; echo late"),
        {"content": "moved"},
        {"content": "now it's done"},
    ])}
    runtime = serving(models)
    sid = start(runtime, "q")
    moved = results(paths, sid)[0]
    assert "Still running after 0.5 s; moved to the background as job-" in moved
    assert "early" in moved
    settle(runtime)
    [notice] = notices(paths, sid)
    assert "exit code 0" in attribution.delivered_text(
        notice
    ) and "late" in attribution.delivered_text(notice)


def test_a_moved_jobs_clock_starts_with_its_command(serving, paths, monkeypatch):
    # Not at the move: a 2 s command moved at 1 s would read "after 1 s"
    short_timeout(monkeypatch, 1)
    models = {"q": ScriptedModel([
        fg("sleep 2.2"), {"content": "moved"}, {"content": "done"},
    ])}
    runtime = serving(models)
    sid = start(runtime, "q")
    [row] = runtime.services["jobs"].running_jobs()
    assert time.time() - row["started_at"] >= 1
    settle(runtime)
    [notice] = notices(paths, sid)
    assert "ended: exit code 0 after 2 s" in attribution.delivered_text(notice)


def test_a_moved_command_has_its_first_check_in_after_30_minutes(
    serving, paths, monkeypatch
):
    short_timeout(monkeypatch, 0.3)
    models = {"q": ScriptedModel([fg("sleep 30"), {"content": "moved"}])}
    runtime = serving(models)
    start(runtime, "q")
    [row] = runtime.services["jobs"].running_jobs()
    assert "due_at" not in row
    assert row["next_checkin_at"] == pytest.approx(row["started_at"] + 30 * 60, abs=1)


@pytest.mark.parametrize("estimate", [True, 0, -5, "20"])
def test_retired_guess_parameter_is_rejected_before_launch(
    serving, paths, estimate
):
    models = {"q": ScriptedModel([
        bg("sleep 30", expect_minutes=estimate), {"content": "started"},
    ])}
    runtime = serving(models)
    sid = start(runtime, "q")
    assert not runtime.services["jobs"].running_jobs()
    assert "unknown arguments ['expect_minutes']" in results(paths, sid)[0]


def test_without_a_server_background_runs_in_the_foreground(scripted):
    session, _ = scripted([
        bg("echo hi"), job(), {"content": "ok"},
    ])
    session.run_turn("q")
    first, listed = [r.entry.get("result") for r in session.log.records()
                     if entries.has(r.entry, "tool_result")]
    assert first.startswith("Exit code: 0") and "hi" in first
    assert "aren't available in this session, so it ran in the foreground" in first
    assert listed == "Background jobs aren't available in this session."


def test_without_a_server_the_timeout_still_kills(scripted, monkeypatch):
    short_timeout(monkeypatch, 0.3)
    session, _ = scripted([fg("sleep 5"), {"content": "ok"}])
    session.run_turn("q")
    [result] = [
        r.entry.get("result")
        for r in session.log.records()
        if entries.has(r.entry, "tool_result")
    ]
    assert result.startswith("Timed out after 0.3 s and was killed")


# ------------------------------------------------------------ the job tool


def test_the_job_tool_lists_looks_and_reads_only_whats_new(serving, paths, ids):
    models = {"q": ScriptedModel([
        bg("echo one; sleep 0.8; echo two; sleep 30"),
        fg("sleep 0.3"),
        job(),
        job(id="job-000001"),
        fg("sleep 1"),
        job(id="job-000001"),
        job(id="job-000001", stop=True),
        {"content": "stopped it"},
    ])}
    runtime = serving(models)
    sid = start(runtime, "q")
    settle(runtime)
    listed, first, _, second, stopped = results(paths, sid)[2:7]
    assert "job-000001" in listed and "running" in listed and "sleep 30" in listed
    assert "about" not in listed and "running" in listed
    # Only what's new since the last look (the command line names both)
    first, second = (look.split("last look:")[1] for look in (first, second))
    assert "one" in first and "two" not in first
    assert "two" in second and "one" not in second
    assert stopped.startswith("Stop requested for job-000001")
    assert runtime.services["jobs"].store.job("job-000001")["state"] == "stopped"
    # The model stopped it itself: no notice
    assert notices(paths, sid) == []


def test_job_wait_releases_the_worker_and_returns_the_last_output(serving, paths, ids, tmp_path):
    runtime = serving({"q": ScriptedModel([
        bg(held("go", "echo finished")),
        job(id="000001", wait_seconds=30),
        job(id="000001", wait_seconds=30),
        {"content": "done"},
    ])})
    sid = send(runtime, "q")["session"]
    try:
        assert wait_for(lambda: sid in runtime.services["wait"].busy_with()["observing"])
        assert runtime.store.open_ask(sid)["kind"] == "observation"
    finally:
        release(runtime, tmp_path, "go")
    settle(runtime)
    first, second = results(paths, sid)[1:]
    assert "exit code 0" in first and first.strip().endswith("finished")
    assert "(no new output)" in second and not notices(paths, sid)


def test_job_wait_deadline_keeps_the_job_alive(serving, paths, ids):
    runtime = serving({"q": ScriptedModel([
        bg("sleep 30"), job(id="job-000001", wait_seconds=0.15),
        job(id="job-000001", stop=True), {"content": "done"},
    ])})
    before = time.monotonic()
    sid = start(runtime, "q")
    settle(runtime)
    assert 0.14 < time.monotonic() - before < 10
    waited, stopped = results(paths, sid)[1:]
    assert "running" in waited and "Stop requested for job-000001" in stopped


def test_job_wait_is_bounded_and_only_applies_to_inspection():
    from core.tools import check_problem

    for args in ({"wait_seconds": 5}, {"id": "j", "stop": True, "wait_seconds": 5},
                 {"id": "j", "wait_seconds": -1}, {"id": "j", "wait_seconds": 3601}):
        assert check_problem("job", json.dumps(args))[1]
    assert check_problem("job", json.dumps({"id": "j", "wait_seconds": 0.25}))[1] is None


def test_a_job_is_found_by_its_id_without_the_prefix(serving, paths, ids):
    # Found live: DeepSeek asked for "7936ee" three times and got "Unknown
    # job" each time
    runtime = serving({"q": ScriptedModel([
        bg("sleep 30"),
        job(id="000001"),
        job(id="000001", stop=True),
        {"content": "looked"},
    ])})
    sid = start(runtime, "q")
    settle(runtime)
    looked, stopped = results(paths, sid)[1:3]
    assert looked.startswith("job-000001") and "running" in looked
    assert stopped.startswith("Stop requested for job-000001")


def test_another_sessions_job_is_unknown(serving, paths, ids):
    runtime = serving({
        "a": ScriptedModel([bg("sleep 30"), {"content": "started"}]),
        "b": ScriptedModel([job(id="job-000001"), {"content": "nope"}]),
    })
    start(runtime, "a")
    sid_b = start(runtime, "b")
    assert results(paths, sid_b) == ["Unknown job job-000001."]
    runtime.services["jobs"].stop_job("job-000001", by="model")


def test_a_user_stop_tells_the_session(serving, paths):
    models = {"q": ScriptedModel([
        bg("sleep 30"), {"content": "started"}, {"content": "noted"},
    ])}
    runtime = serving(models)
    sid = start(runtime, "q")
    [row] = runtime.services["jobs"].running_jobs()
    assert runtime.services["jobs"].stop_job(row["id"], by="user")
    settle(runtime)
    [notice] = notices(paths, sid)
    assert "stopped by the user" in attribution.delivered_text(notice)
    assert runtime.services["jobs"].store.job(row["id"])["state"] == "stopped"


def test_a_look_that_saw_the_end_withdraws_the_notice(serving, paths, ids):
    # The look comes in the same step as the wait, before any model call
    # could take the notice in
    models = {"q": ScriptedModel([
        bg("echo quick"),
        {"tools": [("run_command", {"command": "sleep 0.8"}),
                   ("job", {"id": "job-000001"})]},
        {"content": "seen"},
    ])}
    runtime = serving(models)
    sid = start(runtime, "q")
    settle(runtime)
    looked = results(paths, sid)[2]
    assert "ended: exit code 0" in looked and "quick" in looked
    # The end was seen in a look first, so no notice reached the model
    assert notices(paths, sid) == []
    assert runtime.store.query(
        "SELECT status FROM inbox WHERE kind = 'job'"
    ) == [{"status": "done"}]


# ------------------------------------------------------------ when it arrives


def test_a_notice_joins_a_running_turn_at_its_next_step(serving, paths):
    # The job ends while the next step's command runs
    models = {"q": ScriptedModel([
        bg(held("go", "echo fast")), fg("touch go; sleep 1"),
        {"content": "both done"},
    ])}
    runtime = serving(models)
    sid = start(runtime, "q")
    settle(runtime)
    [notice] = notices(paths, sid)
    assert notice.get("steer") is True
    # A steer keeps the notice's summary as a turn's first message does
    assert notice.get("summary").startswith("Background job job-")
    # The last model call saw it after the sleep's result, in the same turn
    last = models["q"].calls[-1]
    assert unsent(last[-1]["content"]) == tagged(notice)
    assert last[-1]["role"] == "user"
    assert last[-1]["content"].count(notice.get("summary")) == 1
    assert last[-2]["role"] == "tool"
    assert sum(entries.has(r.entry, "turn_end") for r in records(paths, sid)) == 1


def test_several_notices_join_one_turn(serving, paths, tmp_path):
    # Both jobs wait for a file the test makes once the first turn has ended
    hold = "until [ -e go ]; do sleep 0.05; done; echo "
    models = {"q": ScriptedModel([
        {"tools": [
            ("run_command", {"command": hold + "a", "background": True}),
            ("run_command", {"command": hold + "b", "background": True}),
        ]},
        {"content": "started both"},
        {"content": "both ended"},
    ])}
    runtime = serving(models)
    # Both end before the session hears of either
    runtime.services["jobs"].wake = lambda: None
    sid = start(runtime, "q")
    (tmp_path / "workspace/go").touch()
    assert wait_for(lambda: len(runtime.store.query(
        "SELECT * FROM inbox WHERE kind = 'job'")) == 2)
    runtime.dispatch()
    settle(runtime)
    first, second = notices(paths, sid)
    assert not first.get("steer") and second.get("steer") is True
    # One turn for both: its only model call saw them together
    assert [unsent(m["content"]) for m in models["q"].calls[2][-4:]
            if m["role"] == "user"] == [
        tagged(first), tagged(second)
    ]
    assert len(models["q"].calls) == 3


def test_a_parked_turn_keeps_its_notice_until_the_ask_is_answered(
    serving, paths, tmp_path
):
    models = {"q": ScriptedModel([
        bg(held("go", "echo bg")),
        fg("touch made"),
        {"content": "made it"},
    ])}
    runtime = serving(models, ask_when=TOUCH_ASKS, consent=FakeConsent([True]))
    sid = start(runtime, "q")
    assert runtime.store.session(sid)["state"] == "waiting"
    release(runtime, tmp_path, "go")
    assert wait_for(lambda: not runtime.services["jobs"].running_jobs())
    runtime.dispatch()
    assert runtime.wait(timeout=10)
    # The notice waits: no reply was taken from it, nothing else ran
    assert runtime.store.session(sid)["state"] == "waiting"
    assert notices(paths, sid) == []
    ask = runtime.store.open_ask(sid)
    send(runtime, "yes", session=sid, reply_to=ask["id"])
    settle(runtime)
    [notice] = notices(paths, sid)
    assert notice.get("steer") is True
    # A steer keeps the notice's summary as a turn's first message does
    assert notice.get("summary").startswith("Background job job-")
    assert unsent(models["q"].calls[-1][-1]["content"]) == tagged(notice)
    assert (tmp_path / "workspace/made").exists()


# ------------------------------------------------------------ check-ins


def test_a_job_checks_in_and_the_next_interval_doubles(serving, paths, monkeypatch):
    monkeypatch.setattr(jobs_tool, "FIRST_CHECKIN", 0.6)
    models = {"q": ScriptedModel([
        bg("sleep 30"), {"content": "started"},
        {"content": "it's only slow"},
    ])}
    runtime = serving(models)
    sid = start(runtime, "q")
    assert wait_for(lambda: notices(paths, sid))
    runtime.dispatch()
    assert runtime.wait(timeout=10)
    [notice] = notices(paths, sid)
    assert "Check-in: background job" in attribution.delivered_text(notice)
    assert "still running" in attribution.delivered_text(notice)
    [row] = runtime.services["jobs"].running_jobs()
    assert row["checkin_count"] == 1
    ran = row["next_checkin_at"] - row["started_at"]
    # The next one comes after as long again as it has run so far
    assert ran >= 2 * 0.6 - 0.2
    runtime.services["jobs"].stop_job(row["id"], by="model")


@pytest.mark.parametrize("setup_fails", [False, True])
def test_background_job_is_recorded_only_after_a_single_successful_launch(
        serving, paths, tmp_path, monkeypatch, setup_fails):
    attempts = []

    from operating_system.linux import sandbox as linux

    def command(spec):
        argv = spec.argv
        attempts.append(argv)
        if setup_fails:
            diagnostic = f"bwrap: Can't mkdir {tmp_path / 'gone'}: Read-only file system"
            return [
                sys.executable, "-I", "-c",
                "import sys; print(sys.argv[1], file=sys.stderr); sys.exit(1)",
                diagnostic,
            ]
        return argv

    monkeypatch.setattr(linux, "command", command)
    runtime = serving({"q": ScriptedModel([
        bg("echo output; echo error >&2; exit 1"),
        {"content": "Started."},
        {"content": "Ended."},
    ])})
    sid = start(runtime, "q")
    settle(runtime)
    service = runtime.services["jobs"]
    assert len(attempts) == 1
    if setup_fails:
        assert not service.store.jobs(sid) and not service.live
        assert not notices(paths, sid)
        assert "bwrap" in results(paths, sid)[0]
        return
    [row] = service.store.jobs(sid)
    assert row["state"] == "ended" and row["exit_code"] == 1
    assert service.files(row["id"]).read(0)[0] == "output\nerror\n"
    assert len(notices(paths, sid)) == 1


def test_invalid_job_estimate_cannot_move_the_check_in(serving, paths, ids):
    runtime = serving({"q": ScriptedModel([
        bg("sleep 30"), job(id="job-000001", expect_minutes=45),
        {"content": "ok"},
    ])})
    sid = start(runtime, "q")
    row = runtime.services["jobs"].store.job("job-000001")
    assert "unknown arguments ['expect_minutes']" in results(paths, sid)[1]
    assert row["next_checkin_at"] == pytest.approx(row["started_at"] + 1800, abs=1)
    runtime.services["jobs"].stop_job("job-000001", by="model")


# ------------------------------------------------------------ the soft cap


@pytest.mark.parametrize("mode, loaded", [
    ("readOnly", True), ("workspace", True),
    ("full", False),
])
def test_the_cap_is_loaded_wherever_anything_asks(scripted, mode, loaded):
    from components.jobs.hooks import JobLimit

    session, _ = scripted([], mode=mode)
    found = any(isinstance(p, JobLimit) for p in session.hooks.hooks)
    assert found is loaded


@pytest.fixture
def one_job(monkeypatch):
    monkeypatch.setitem(settings.DEFAULTS, "max_jobs", 1)


# The answer to the second job's notice
NOTED = {"content": "noted"}


def two_jobs():
    return [bg("sleep 30"), bg("echo second", reason="a second download")]


def test_past_the_cap_a_job_asks_in_default(serving, paths, one_job):
    models = {"q": ScriptedModel([*two_jobs(), {"content": "started"}, NOTED])}
    runtime = serving(models, consent=FakeConsent([True]))
    sid = start(runtime, "q")
    ask = runtime.store.open_ask(sid)
    assert "would start a 2nd running job" in ask["why"]
    assert "this session's limit is 1" in ask["why"]
    assert "a second download" in ask["why"]
    log = [r for r in records(paths, sid) if entries.has(r.entry, "ask")]
    assert log[-1].entry.get("about") == (
        "It would start a 2nd running job, past this session's limit of 1."
    )
    send(runtime, "yes", session=sid, reply_to=ask["id"])
    runtime.dispatch()
    assert runtime.wait(timeout=10)
    assert results(paths, sid)[-1].startswith("Started in the background")
    assert len(runtime.services["jobs"].running_jobs()) >= 1
    for row in runtime.services["jobs"].running_jobs():
        runtime.services["jobs"].stop_job(row["id"], by="model")


def test_past_the_cap_readonly_refuses(serving, paths, one_job):
    models = {"q": ScriptedModel([*two_jobs(), {"content": "only one"}])}
    runtime = serving(models)
    sid = start(runtime, "q", mode="readOnly")
    refused = results(paths, sid)[-1]
    assert refused.startswith("Not run") and "readOnly, asks nothing" in refused
    assert "this session's limit is 1" in refused
    for row in runtime.services["jobs"].running_jobs():
        runtime.services["jobs"].stop_job(row["id"], by="model")


def test_past_the_cap_nothing_asks_in_bypass(serving, paths, one_job):
    models = {"q": ScriptedModel([*two_jobs(), {"content": "started"}, NOTED])}
    runtime = serving(models)
    sid = start(runtime, "q", mode="full")
    assert runtime.store.open_ask(sid) is None
    assert results(paths, sid)[-1].startswith("Started in the background")
    for row in runtime.services["jobs"].running_jobs():
        runtime.services["jobs"].stop_job(row["id"], by="model")


def test_at_the_cap_a_timed_out_command_is_killed_and_says_why(
    serving, paths, one_job, monkeypatch
):
    short_timeout(monkeypatch, 0.3)
    models = {"q": ScriptedModel([
        bg("sleep 30"), fg("sleep 5"), {"content": "ok"},
    ])}
    runtime = serving(models)
    sid = start(runtime, "q")
    killed = results(paths, sid)[-1]
    assert killed.startswith("Timed out after 0.3 s and was killed")
    assert "wasn't moved to the background" in killed
    assert "its limit" in killed
    assert len(runtime.services["jobs"].running_jobs()) == 1
    for row in runtime.services["jobs"].running_jobs():
        runtime.services["jobs"].stop_job(row["id"], by="model")


# ------------------------------------------------------------ restart


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # A zombie still answers; its state says it has ended
    with open(f"/proc/{pid}/stat") as stat:
        return stat.read().split(")")[-1].split()[0] != "Z"


def test_a_clean_stop_tells_each_jobs_session_then_kills_it(serving, paths):
    runtime = serving({"q": ScriptedModel([bg("sleep 60"), {"content": "started"}])})
    sid = start(runtime, "q")
    [row] = runtime.services["jobs"].running_jobs()
    pid = row["pid"]
    runtime.stop(timeout=5)
    assert wait_for(lambda: not alive(pid))
    assert runtime.services["jobs"].store.job(row["id"])["state"] == "lost"
    [queued] = runtime.store.query("SELECT * FROM inbox WHERE kind = 'job'")
    assert queued["status"] == "queued"
    assert "when ZERO was stopped" in json.loads(queued["payload"])["text"]
    # The next start delivers it as a turn
    after = serving({"q": ScriptedModel([{"content": "I'll check the state"}])})
    settle(after)
    [notice] = notices(paths, sid)
    assert "outcome is unknown" in attribution.delivered_text(notice)


def test_after_a_crash_boot_reports_running_jobs_as_lost(serving, paths):
    runtime = serving({"q": ScriptedModel([{"content": "started"}])})
    sid = start(runtime, "q")
    runtime.stop(timeout=5)
    # Recreate the durable state at crash time, after admission and before settlement.
    current = Store(paths.db)
    try:
        store = JobStore(current)
        now = time.time()
        store.add_job("job-crash", sid, "sleep 60", 12345, now, now + 60)
        [row] = store.jobs(sid, running=True)
    finally:
        current.close()
    assert row["state"] == "running"
    after = serving({"q": ScriptedModel([{"content": "I'll look"}])})
    settle(after)
    assert after.services["jobs"].store.job(row["id"])["state"] == "lost"
    [notice] = notices(paths, sid)
    assert "ZERO or the machine went down" in attribution.delivered_text(notice)


# ------------------------------------------------------------ clients


def test_one_jobs_lists_running_jobs_and_stops_one(serving, paths):
    from server.server import Server

    runtime = serving({"q": ScriptedModel([
        bg("sleep 60"), {"content": "started"}, {"content": "noted"},
    ])})
    sid = start(runtime, "q")
    server = Server(runtime, paths)
    listed = server.answer({"message": "job/list"})
    assert listed["ok"] and [j["session"] for j in listed["jobs"]] == [sid]
    jid = listed["jobs"][0]["id"]
    assert server.answer({"message": "job/stop", "job": jid}) == {
        "ok": True, "stopped": True
    }
    assert server.answer({"message": "job/stop", "job": jid})["stopped"] is False
    settle(runtime)
    assert "stopped by the user" in attribution.delivered_text(notices(paths, sid)[0])


def test_show_lists_a_sessions_jobs_and_marks_notices(serving, paths):
    from apps.cli import main as zero

    runtime = serving({"q": ScriptedModel([
        bg("echo out"), {"content": "started"}, {"content": "it ended"},
    ])})
    sid = start(runtime, "q")
    settle(runtime)
    text = zero.show(Reader(paths), sid)
    # The notice comes after the turn, or into it as a steer when the job
    # ends first (a loaded machine)
    assert re.search(r"job(?: \(steer\))?  Background job job-", text)
    assert "jobs:" in text and "ended" in text


def test_a_rewinds_note_names_the_jobs_started_there_that_still_run():
    from types import SimpleNamespace

    from components.jobs.hooks import RunningJobs

    rows = [
        {"id": "j-1", "command": "make", "state": "running", "started_from_seq": 7},
        {"id": "j-2", "command": "sleep 9", "state": "running",
         "started_from_seq": 3},
        {"id": "j-3", "command": "ls", "state": "ended", "started_from_seq": 8},
        {"id": "j-4", "command": "old", "state": "running", "started_from_seq": None},
    ]
    jobs = SimpleNamespace(list=lambda: rows)
    session = SimpleNamespace(tool_context={"jobs": jobs})
    note = entries.make("note", fields={"text": "Part of the prior branch"})
    left = [LogRecord(n, note) for n in (6, 7, 8)]
    assert RunningJobs().rewound(session, left) == (
        "\nJobs started there that still run: j-1. Their notices come "
        "here, each saying it started on a part left behind.")
    assert RunningJobs().rewound(session, [LogRecord(1, note)]) == ""
    assert RunningJobs().rewound(SimpleNamespace(tool_context={}), left) == ""


def test_a_read_starts_the_next_where_it_ended_not_where_the_size_was(tmp_path):
    # A look makes its files' view, the pump writes on, then the look reads:
    # what came between is read now, and not shown again at the next look
    files = OutputFiles(tmp_path / "job-1", head=100, tail=100)
    files.add(b"one\n")
    look = OutputFiles(tmp_path / "job-1", head=100, tail=100)
    files.add(b"two\n")
    text, dropped, through = look.read_through(0)
    assert text == "one\ntwo\n" and dropped == 0 and through == 8
    files.add(b"three\n")
    assert files.read(through) == ("three\n", 0)


# ------------------------------------------------------------ a job's end kept


def test_a_job_whose_output_cant_be_read_still_ends_with_its_notice(
        serving, paths, monkeypatch):
    # Its end's notice quotes no output then; the row never stays running
    from components.jobs.service import JobsService

    def unreadable(self, row):
        raise OSError("its output folder is gone")

    monkeypatch.setattr(JobsService, "last_output", unreadable)
    runtime = serving({"q": ScriptedModel([
        bg("echo hi"), {"content": "started"}, {"content": "it ended"}])})
    sid = start(runtime, "q")
    settle(runtime)
    [row] = runtime.services["jobs"].store.jobs(sid)
    assert (row["state"], row["exit_code"]) == ("ended", 0)
    [notice] = notices(paths, sid)
    assert "ended: exit code 0" in attribution.delivered_text(notice)


def test_a_job_whose_end_cant_be_written_is_settled_lost(serving, monkeypatch):
    # Anything else failing in its end: the row is settled, so nothing waits
    # on a job that is gone (it kept the server up before)
    from components.jobs.service import JobsService

    def broken(self, *args):
        raise RuntimeError("a bug in the end's notice")

    monkeypatch.setattr(JobsService, "end_notice", broken)
    runtime = serving({"q": ScriptedModel([bg("true"), {"content": "started"}])})
    sid = start(runtime, "q")
    jobs = runtime.services["jobs"]
    assert wait_for(lambda: not jobs.running_jobs())
    [row] = jobs.store.jobs(sid)
    assert row["state"] == "lost" and jobs.busy_with() == {"jobs": []}


def test_each_command_carries_its_session(tmp_path):
    from components.jobs.service import JobsService, SessionJobs
    from protocol.messages import SESSION_ID_ENV

    mine = SessionJobs(JobsService(), "s-1", {"max_jobs": 10})
    box = Sandbox(tmp_path)
    spec = box.prepare(
        ["bash", "-c", f'echo "${SESSION_ID_ENV}"'],
        env={"PATH": os.environ["PATH"], SESSION_ID_ENV: "inherited"},
        stdout=subprocess.PIPE,
    )
    proc = mine.spawn(box.spawn, spec)
    output, _ = proc.communicate(timeout=2)
    assert proc.returncode == 0 and output.decode().strip() == "s-1"


def test_person_reads_and_stops_job_without_consuming_zeros_result(serving, paths):
    models = {"q": ScriptedModel([
        bg("echo ready; sleep 30"), {"content": "started"},
        {"content": "received the stopped job"},
    ])}
    runtime = serving(models)
    sid = start(runtime, "q")
    service = runtime.services["jobs"]
    [job] = service.running_jobs()
    assert wait_for(lambda: "ready" in service.read_message(
        {"job": job["id"]})["output"])
    assert service.store.job(job["id"])["read_bytes"] == 0
    assert service.stop_message({"job": job["id"]})["stopped"]
    settle(runtime)
    shown = service.read_message({"job": job["id"]})
    assert shown["job"]["stopped_by"] == "user"
    assert shown["job"]["exit_code"] is not None
    assert "ready" in shown["output"]
    [notice] = notices(paths, sid)
    assert "ready" in attribution.delivered_text(
        notice
    ) and "stopped" in attribution.delivered_text(notice)
    assert not service.stop_message({"job": job["id"]})["stopped"]


def test_stop_job_and_wait_stopped_work_reap_process_group_after_leader_exits(
    serving, tmp_path,
):
    """When a job's group leader exits while a child in the process group keeps stdout
    open, stop_job and wait_stopped_work must still signal and reap the process group."""
    pid_file = tmp_path / "orphan_child.pid"
    child_code = (
        "import os, pathlib, sys, time; "
        f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid())); "
        "time.sleep(60)"
    )
    leader_code = (
        "import subprocess, sys; "
        f"subprocess.Popen([sys.executable, '-c', {child_code!r}]); "
    )
    runtime = serving({"q": ScriptedModel([{"content": "ok"}])})
    sid = start(runtime, "q")
    service = runtime.services["jobs"]
    proc = subprocess.Popen(
        [sys.executable, "-c", leader_code],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    job_id = service.start(sid, proc, "leader-spawns-child")
    # Wait until child has started AND group leader has already exited.
    assert wait_for(lambda: pid_file.exists() and pid_file.read_text().strip().isdigit(), timeout=5)
    child_pid = int(pid_file.read_text().strip())
    assert wait_for(lambda: proc.poll() is not None, timeout=5)
    assert alive(child_pid)
    with service.lock:
        live_job = service.live[job_id]
    assert live_job.thread.is_alive()

    # stop_job MUST return True even though proc.poll() is already non-None!
    started_at = time.monotonic()
    assert service.stop_job(job_id, by="ancestor_stop") is True
    assert service.wait_stopped_work([live_job], time.monotonic() + 5.0) is True
    elapsed = time.monotonic() - started_at
    assert elapsed < 4.0
    assert wait_for(lambda: not alive(child_pid), timeout=3)
    assert not live_job.thread.is_alive()
    assert service.store.job(job_id)["state"] == "stopped"


def test_job_reaps_detached_process_group_members_when_leader_exits_after_eof(
    serving, tmp_path,
):
    """Finding #7: if a background job spawns a detached worker that closes/redirects
    inherited stdout and the group leader exits immediately, Job.run must reap all
    remaining process-group members before marking the job done."""
    pid_file = tmp_path / "detached_worker.pid"
    marker = f"zero_detached_worker_{pid_file.name}"
    cmd = (
        f"(exec >/dev/null 2>&1; echo $$ > {pid_file}; "
        f"exec -a {marker} sleep 60) & "
        f"while [ ! -s {pid_file} ]; do sleep 0.02; done"
    )
    runtime = serving({"q": ScriptedModel([{"content": "ok"}])})
    sid = start(runtime, "q")
    service = runtime.services["jobs"]
    proc = subprocess.Popen(
        ["bash", "-c", cmd],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    job_id = service.start(sid, proc, "leader-spawns-detached-worker")
    assert wait_for(lambda: pid_file.exists() and pid_file.read_text().strip().isdigit(), timeout=5)
    worker_pid = int(pid_file.read_text().strip())
    # Job finishes once leader exits AND Job.run reaps the surviving group worker.
    assert wait_for(lambda: service.store.job(job_id)["state"] == "ended", timeout=5)
    assert not alive(worker_pid)
    # Ancestor stop on the session also reports settled with zero surviving group workers.
    reply = runtime.stop_turn(sid, "stop-after-detached-job", "cli", settle_timeout_seconds=5.0)
    assert reply["settled"] is True
    assert not alive(worker_pid)


def printing_child():
    return subprocess.Popen(
        [sys.executable, "-I", "-c", "import time; print('ready', flush=True); time.sleep(30)"],
        stdout=subprocess.PIPE, start_new_session=True,
    )


@pytest.mark.parametrize("failure", ["store", "refused", "thread"])
def test_failed_job_admission_reaps_the_process_and_closes_the_pipe(serving, monkeypatch, failure):
    from server.services import Refused

    runtime = serving({"start": ScriptedModel([{"content": "Ready."}])})
    sid = start(runtime, "start")
    service = runtime.services["jobs"]

    def fail(*args, **kwargs):
        raise sqlite3.OperationalError("synthetic write failure")

    if failure == "refused":
        monkeypatch.setattr(runtime, "refuse_admit_reason", lambda sid: "stopping")
    elif failure == "store":
        monkeypatch.setattr(service.store, "add_job", fail)
    else:
        monkeypatch.setattr(jobs_process.Job, "start", fail)
    proc = printing_child()
    try:
        with pytest.raises(Refused if failure == "refused" else sqlite3.OperationalError):
            service.start(sid, proc, "print then wait")
        assert proc.returncode is not None and proc.stdout.closed
        assert not service.live and not service.store.jobs(sid, running=True)
        assert not jobs_process.process_tree.group_alive(proc.pid)
    finally:
        jobs_process.stop_and_close(proc)


@pytest.mark.parametrize("failure", [OSError(28, "No space left on device"), RuntimeError("pump failed")])
def test_output_failure_reaps_the_process_before_publishing_done(tmp_path, monkeypatch, failure):
    files = OutputFiles(tmp_path / "output")
    ended = []

    def fail(*args, **kwargs):
        raise failure

    def on_end(job, code):
        ended.append((job.done.is_set(), job.proc.returncode, job.proc.stdout.closed, code))

    monkeypatch.setattr(files, "add", fail)
    proc = printing_child()
    job = jobs_process.Job("test", proc, files, on_end)
    try:
        job.start()
        assert job.done.wait(4)
        assert proc.returncode is not None and proc.stdout.closed
        assert not jobs_process.process_tree.group_alive(proc.pid)
        job.thread.join(timeout=1)
        assert not job.thread.is_alive()
        assert ended == [(True, proc.returncode, True, proc.returncode)]
        assert job.output_error == str(failure) and ended[0][-1] != 0
        assert not job.stop("model")
    finally:
        jobs_process.stop_and_close(proc)


def test_shutdown_owns_a_registration_until_the_child_is_settled(serving, monkeypatch):
    from server.services import Refused

    runtime = serving({"start": ScriptedModel([{"content": "Ready."}])})
    sid = start(runtime, "start")
    jobs = runtime.services["jobs"]
    recorded = threading.Event()
    resume = threading.Event()
    add = jobs.store.add_job

    def register(*args):
        add(*args)
        recorded.set()
        assert resume.wait(5)

    monkeypatch.setattr(jobs.store, "add_job", register)
    proc = printing_child()
    try:
        with ThreadPoolExecutor(max_workers=2) as threads:
            pending = threads.submit(jobs.start, sid, proc, "print then wait")
            assert recorded.wait(3)
            shutdown = threads.submit(runtime.stop, timeout=0)
            assert jobs.stopping.wait(3)
            assert not shutdown.done()
            resume.set()
            with pytest.raises(Refused, match="stopping"):
                pending.result(timeout=4)
            assert shutdown.result(timeout=4)
        assert not jobs.live and proc.stdout.closed and proc.returncode is not None
        assert not jobs_process.process_tree.group_alive(proc.pid)
        row, = jobs.store.jobs(sid)
        assert row["state"] == "lost" and row["exit_code"] == proc.returncode
        late = printing_child()
        try:
            with pytest.raises(Refused, match="stopping"):
                jobs.start(sid, late, "late")
            assert late.stdout.closed and late.returncode is not None
            assert len(jobs.store.jobs(sid)) == 1
        finally:
            jobs_process.stop_and_close(late)
    finally:
        resume.set()
        jobs_process.stop_and_close(proc)


def test_failed_thread_start_never_publishes_a_join_handle(serving, monkeypatch):
    runtime = serving({"start": ScriptedModel([{"content": "Ready."}])})
    sid = start(runtime, "start")
    jobs = runtime.services["jobs"]
    cleaning = threading.Event()
    release_cleanup = threading.Event()
    cleanup = jobs_process.stop_and_close

    def fail(job):
        assert job.id not in jobs.live
        raise RuntimeError("thread start failed")

    def paused_cleanup(proc):
        cleaning.set()
        assert release_cleanup.wait(5)
        cleanup(proc)

    monkeypatch.setattr(jobs_process.Job, "start", fail)
    monkeypatch.setattr(jobs_process, "stop_and_close", paused_cleanup)
    proc = printing_child()
    try:
        with ThreadPoolExecutor(max_workers=1) as threads:
            pending = threads.submit(jobs.start, sid, proc, "print then wait")
            try:
                assert cleaning.wait(3)
                handles = jobs.stop_session_work(sid)
                assert not handles and jobs.wait_stopped_work(handles, time.monotonic() + 1)
            finally:
                release_cleanup.set()
            with pytest.raises(RuntimeError, match="thread start failed"):
                pending.result(timeout=4)
        assert not jobs.live and not jobs.running_jobs()
        assert proc.stdout.closed and proc.returncode is not None
    finally:
        cleanup(proc)


@pytest.mark.parametrize("failure", ["output", "sqlite"])
def test_shutdown_reaps_every_child_when_one_loss_write_fails(serving, monkeypatch, failure):
    runtime = serving({"start": ScriptedModel([{"content": "Ready."}])})
    sid = start(runtime, "start")
    jobs = runtime.services["jobs"]
    processes = [printing_child(), printing_child()]
    try:
        ids = [jobs.start(sid, proc, "print then wait") for proc in processes]
        handles = [jobs.live[key] for key in ids]
        settle_job = jobs.store.settle_job
        last_output = jobs.last_output

        def settle_loss(key, **fields):
            if key == ids[0] and failure == "sqlite":
                raise sqlite3.OperationalError("cannot persist loss")
            return settle_job(key, **fields)

        def read_output(row):
            if row["id"] == ids[0] and failure == "output":
                raise OSError(28, "cannot read output")
            return last_output(row)

        monkeypatch.setattr(jobs.store, "settle_job", settle_loss)
        monkeypatch.setattr(jobs, "last_output", read_output)
        runtime.stop()
        assert not jobs.live
        for job in handles:
            assert job.done.is_set() and not job.thread.is_alive()
            assert job.proc.returncode is not None and job.proc.stdout.closed
            assert not jobs_process.process_tree.group_alive(job.proc.pid)
        assert jobs.store.job(ids[1])["state"] == "lost"
        assert jobs.store.job(ids[0])["state"] == ("lost" if failure == "output" else "running")
        notices = runtime.store.query("SELECT id FROM inbox WHERE kind = 'job'")
        expected = ids if failure == "output" else ids[1:]
        assert {row["id"] for row in notices} == {f"job:{key}:lost" for key in expected}
        if failure == "sqlite":
            after = serving({"start": ScriptedModel([{"content": "Recovered."}])})
            assert after.services["jobs"].store.job(ids[0])["state"] == "lost"
            assert after.wait(timeout=5)
    finally:
        for proc in processes:
            jobs_process.stop_and_close(proc)


@pytest.mark.parametrize("first, second", [("user", "model"), ("model", "user")])
def test_stop_claim_and_completion_have_one_winner(tmp_path, first, second):
    claimed = threading.Event()
    release_claim = threading.Event()
    owners = []

    def pause(job):
        claimed.set()
        assert release_claim.wait(4)

    proc = printing_child()
    job = jobs_process.Job(
        "race", proc, OutputFiles(tmp_path / "race"), lambda job, code: owners.append(job.stopped_by),
    )
    try:
        job.start()
        with ThreadPoolExecutor(max_workers=1) as threads:
            pending = threads.submit(job.stop, first, before_signal=pause)
            try:
                assert claimed.wait(2)
                assert not job.stop(second)
                proc.terminate()
                assert job.done.wait(2)
                assert not job.stop("shutdown")
            finally:
                release_claim.set()
            assert pending.result(timeout=2)
        job.thread.join(timeout=2)
        assert not job.thread.is_alive() and owners == [first]
        assert job.stopped_by == first and proc.stdout.closed and proc.returncode is not None
    finally:
        jobs_process.stop_and_close(proc)


def test_shutdown_drains_a_check_in_before_its_store_can_close(serving, monkeypatch):
    runtime = serving({"start": ScriptedModel([{"content": "Ready."}])})
    sid = start(runtime, "start")
    service = runtime.services["jobs"]
    assert service.ticker is None
    entered = threading.Event()
    resume = threading.Event()
    original = service.check_ins

    def check():
        entered.set()
        if resume.wait(5):
            original()

    monkeypatch.setattr(service, "check_ins", check)
    service.start(sid, printing_child(), "print then wait")
    ticker = service.ticker
    with ThreadPoolExecutor(max_workers=1) as pool:
        assert entered.wait(3)
        stopped = pool.submit(service.shutdown)
        try:
            assert service.stopping.wait(2)
            with pytest.raises(TimeoutError):
                stopped.result(timeout=.1)
        finally:
            resume.set()
        stopped.result(timeout=2)
    assert not ticker.is_alive() and service.ticker is None


def test_the_job_clock_leaves_between_jobs_and_starts_again(serving):
    runtime = serving({"start": ScriptedModel([{"content": "Ready."}])})
    sid = start(runtime, "start")
    service = runtime.services["jobs"]
    for _ in range(2):
        job = service.start(sid, printing_child(), "print then wait")
        ticker = service.ticker
        assert ticker.is_alive()
        assert service.stop_job(job, by="ancestor_stop")
        ticker.join(timeout=3)
        assert not ticker.is_alive() and service.ticker is None


def test_shutdown_joins_through_fallback_settlement(serving, monkeypatch):
    runtime = serving({"q": ScriptedModel([bg("true"), {"content": "started"}])})
    jobs = runtime.services["jobs"]
    entered = threading.Event()
    release = threading.Event()
    original = jobs.store.settle_job

    def settle(*args, **kwargs):
        if kwargs["state"] == "ended":
            raise OSError("first settlement failed")
        if kwargs["state"] == "lost":
            entered.set()
            assert release.wait(5)
        return original(*args, **kwargs)

    monkeypatch.setattr(jobs.store, "settle_job", settle)
    sid = start(runtime, "q")
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            assert entered.wait(3)
            job, = jobs.live.values()
            assert job.done.is_set()
            stopped = pool.submit(jobs.shutdown)
            assert jobs.stopping.wait(2)
            with pytest.raises(TimeoutError):
                stopped.result(timeout=.1)
        finally:
            release.set()
        stopped.result(timeout=2)
    assert not job.thread.is_alive() and not jobs.live
    assert jobs.store.jobs(sid)[0]["state"] == "lost"


def test_rotated_segment_and_split_utf8_keep_exact_cursor(tmp_path, monkeypatch):
    from pathlib import Path

    files = OutputFiles(tmp_path / "piece", head=1, tail=3)
    files.add(b"A123456")
    old, _ = files.tails()
    original = Path.read_bytes
    def retire(path):
        if path == old:
            old.unlink()
        return original(path)
    monkeypatch.setattr(Path, "read_bytes", retire)
    assert files.read_through(0) == ("A456", 3, 7)
    euro = "€".encode()
    files.add(euro[:1])
    assert files.read_through(7) == ("", 0, 7)
    files.add(euro[1:] + b"!\xe2")
    assert files.read_through(7) == ("€!", 0, 11)
    assert files.read_through(11, final=True) == ("�", 0, 12)


def test_job_wait_retries_the_same_output_after_admission_rolls_back(
        serving, paths, ids, tmp_path, monkeypatch):
    runtime = serving({"q": ScriptedModel([
        bg(held("go", "echo finished")), job(id="000001", wait_seconds=30), {"content": "done"},
    ])})
    waits = runtime.services["wait"]
    service = runtime.services["jobs"]
    original = waits.resume
    pending = threading.Event()
    def hold(sid, key, watch):
        pending.set()
        return False
    monkeypatch.setattr(waits, "resume", hold)
    sid = send(runtime, "q")["session"]
    assert pending.wait(5)
    release(runtime, tmp_path, "go")
    assert wait_for(lambda: service.store.job("job-000001")["state"] == "ended")
    key, watch = waits.pending[sid]
    def observe():
        return (service.store.job("job-000001")["read_bytes"],
                runtime.store.query("SELECT status FROM inbox WHERE id='job:job-000001:end'")[0]["status"])
    assert observe() == (0, "queued")
    def interrupt(db, session, payload):
        assert "finished" in payload["text"]
        assert db.execute("SELECT read_bytes FROM jobs").fetchone()[0] == len(b"finished\n")
        assert db.execute("SELECT status FROM inbox WHERE id='job:job-000001:end'").fetchone()[0] == "done"
        raise RuntimeError("interrupted admission")
    admit = runtime.store.admit
    def fail(*args, claims=(), **options):
        return admit(*args, claims=(*claims, interrupt), **options)
    with monkeypatch.context() as patch:
        patch.setattr(runtime.store, "admit", fail)
        with pytest.raises(RuntimeError, match="interrupted admission"):
            original(sid, key, watch)
    assert observe() == (0, "queued")
    monkeypatch.setattr(waits, "resume", original)
    waits.notify({sid})
    settle(runtime)
    assert observe() == (len(b"finished\n"), "done")
    assert results(paths, sid)[1].strip().endswith("finished")


def test_stop_requested_is_distinct_from_completion():
    from unittest.mock import Mock

    jobs = Mock()
    jobs.row.return_value = {"state": "running"}
    jobs.stop.return_value = True
    assert jobs_tool.job("job-1", stop=True, jobs=jobs) == "Stop requested for job-1."
    jobs.stop.return_value = False
    assert jobs_tool.job("job-1", stop=True, jobs=jobs) == "Stop pending for job-1."


def test_job_settling_during_observation_keeps_its_unreported_notice(tmp_path, monkeypatch):
    from components.jobs.service import JobsService

    service = JobsService(clock=lambda: 10)
    db = Store(tmp_path / "jobs.sqlite", [service.schema])
    try:
        service.store = jobs = JobStore(db)
        service.folder = tmp_path / "output"
        db.admit("first", "s", "user", "cli", {"text": "start"}, new_session={
            "title": "test", "source": "cli", "model": "test/chat", "mode": "workspace", "network": "off",
        })
        jobs.add_job("j", "s", "build", 1234, 0, 60)
        service.files("j").add(b"finished")
        original = jobs.job

        def settle_after_snapshot(id):
            row = original(id)
            if row["state"] == "running":
                assert jobs.settle_job(id, ("job:j:end", "exit 7", "exit 7"),
                                       state="ended", exit_code=7, ended_at=10)
            return row

        monkeypatch.setattr(jobs, "job", settle_after_snapshot)
        for attempt, expected in enumerate(("queued", "done")):
            claims = []
            result = service.wait_result("s", "j", elapsed=True, claims=claims)
            assert original("j")["state"] == "ended"
            if attempt == 0:
                assert "running 10 s" in result and result.endswith("finished")
                assert original("j")["read_bytes"] == 0
            else:
                assert "exit code 7" in result and "no new output" in result
            assert db.admit(f"resume:{attempt}", "s", "answer", "server",
                            {"text": result}, claims=claims) == (True, "s")
            assert original("j")["read_bytes"] == 8
            assert db.query("SELECT status FROM inbox WHERE id='job:j:end'")[0]["status"] == expected
    finally:
        db.close()
