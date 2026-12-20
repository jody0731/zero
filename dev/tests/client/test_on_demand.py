"""The server on demand: ZERO's config folder, a session's workspace, the
start, the idle exit, clean stops, versions and `bye`.

Servers run in-process where the server is a library; real processes where the
process is the point (two starters, a kill -9, systemd). Every one runs in
the test's own ZERO home, and a systemd unit only ever under a throwaway
name.
"""

from core import replay as replay_log
from core import entries
import fcntl
import io
import json
import os
import secrets
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

import assembly
from operating_system import home_lock
import home_update
from operating_system import process_identity
import settings
from protocol import entries as wire_entries, version
from paths import auth_file, permissions_file, zero_md_file
from client import launcher
from client.connection import Connection, NotRunning, Watch, request
from helpers import assert_history_valid, run_bash
from server import runtime as rt
from server.main import build_runtime
from operating_system.linux.process_tree import kill_leftover, pid_start
from server.server import AlreadyRunning, Server
from dev.evalkit.scripted import ScriptedModel
from sessions.log import Log
from test_jobs import bg
from helpers import bash
from test_park import FakeConsent, go, parking
from test_resume import FailingLog
from test_runtime import send
from test_runtime_resume import cut_off
from components.sandbox.sandbox import Sandbox, private_folders

SERVE_SCRIPTED = Path(__file__).parents[1] / "serve_scripted.py"
# The login session's runtime folder, read before any test points
# XDG_RUNTIME_DIR elsewhere: systemctl reaches the user's systemd through it
LOGIN_RUN = os.environ.get("XDG_RUNTIME_DIR")


def test_detached_start_explains_incompatible_home_before_spawning(paths, monkeypatch):
    marker = paths.home / "format.json"
    marker.write_text("{}")
    before = set(paths.home.rglob("*"))
    monkeypatch.setattr(launcher, "probe", lambda *_: None)
    with pytest.raises(NotRunning, match="zero update --home") as refused:
        launcher.ensure_server(paths, systemd=False, popen=lambda *_: pytest.fail("spawned a server"))
    assert str(marker) in str(refused.value)
    assert marker.read_text() == "{}"
    assert set(paths.home.rglob("*")) == before


def test_launcher_waits_for_maintenance_before_checking_home(paths, monkeypatch):
    marker = paths.home / "format.json"
    marker.unlink()
    paths.projects.write_text('{"file_format":1,"projects":{}}')
    monkeypatch.setattr(launcher, "probe", lambda *_: None)
    checking = threading.Event()
    acquire = home_lock.acquire_app_write_lock

    def waiting(*args, **kwargs):
        checking.set()
        return acquire(*args, **kwargs)

    def start(*args):
        with pytest.raises(home_lock.HomeLockBusy):
            home_lock.acquire_maintenance_lock(paths)
        return "started"

    monkeypatch.setattr(home_lock, "acquire_app_write_lock", waiting)
    monkeypatch.setattr(launcher, "start", start)
    updating, release = threading.Event(), threading.Event()
    check = home_update.check_source

    def pause(*args):
        updating.set()
        assert release.wait(5)
        check(*args)

    monkeypatch.setattr(home_update, "check_source", pause)
    with ThreadPoolExecutor(max_workers=2) as pool:
        update = pool.submit(home_update.update, paths.home)
        try:
            assert updating.wait(5)
            with pytest.raises(NotRunning, match="maintenance"):
                launcher.ensure_server(paths, systemd=False, seconds=0)
            checking.clear()
            future = pool.submit(launcher.ensure_server, paths, systemd=False, seconds=10)
            assert checking.wait(2)
            assert not future.done() and not marker.exists()
        finally:
            release.set()
        assert update.result(10).is_dir()
        assert future.result(10) == "started"
    assert not home_lock.active_slots(paths.home)


def wait_for(check, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = check()
        if result:
            return result
        time.sleep(0.02)
    raise AssertionError("the condition did not become true in time")


def serving(zero):
    """Run a server in a thread until it returns; (thread, ready)."""
    ready = threading.Event()
    thread = threading.Thread(target=zero.serve, kwargs={"ready": ready})
    thread.start()
    assert ready.wait(10)
    return thread


def scripted_runtime(paths, models, **options):
    """A runtime on the server's own profile (the session's workspace,
    writable), with scripted models by the session's title."""

    def session(sid, info, log=None, ask=None):
        return assembly.server_session(
            paths, sid, info, log=log, ask=ask, client=models[info["title"]],
            instructions=None,
        )

    return build_runtime(paths, session, model="scripted", **options)


def scripted_server_command(tmp_path, script, name="model.json", **config):
    path = tmp_path / name
    path.write_text(json.dumps({
        "workspace": str(tmp_path / "workspace"), "script": script, **config,
    }))
    return [sys.executable, str(SERVE_SCRIPTED), str(path)]


def gone(pid):
    """True once the process has exited; a child of this test is reaped."""
    try:
        return os.waitpid(pid, os.WNOHANG)[0] == pid
    except ChildProcessError:
        return pid_start(pid) is None


def stop_pid(pid):
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    wait_for(lambda: gone(pid), timeout=15)


# ------------------------------------------------------------ config


def test_config_toml_sets_the_servers_defaults_and_a_broken_one_stops(paths):
    assert settings.load() == settings.DEFAULTS
    config = paths.home / "config.toml"
    config.write_text('model = "scripted"\nmode = "readOnly"\nmax_jobs = 20\n'
                      "server_idle_minutes = 0.5\n")
    assert settings.load() == {
        **settings.DEFAULTS,
        "model": "scripted", "mode": "readOnly", "max_jobs": 20,
        "server_idle_minutes": 0.5,
    }
    for text, error in [
        ("server_idle_minutes = true\n", "wrong type"),
        ('max_jobs = "50"\n', "wrong type"),
        ("max_jobs = -1\n", "0 or more"),
        ("server_idle_minutes = 0\n", "above 0"),
        ('mode = "careful"\n', "unknown mode"),
        ("model = \n", "can't read"),
    ]:
        config.write_text(text)
        with pytest.raises(settings.SettingsError, match=error):
            settings.load()


def test_the_runtime_takes_its_defaults_from_the_server(paths, tmp_path):
    runtime = build_runtime(paths, model="scripted", mode="readOnly",
                         limits={"max_jobs": 7})
    sid = send(runtime, "q", workspace=str(tmp_path))["session"]
    info = runtime.store.session(sid)
    assert (info["mode"], info["model"]) == ("readOnly", "scripted")
    session = runtime.make_session(sid, info, log=runtime.log(sid))
    assert session.tool_context["limits"]["max_jobs"] == 7


def test_the_users_files_live_at_zeros_homes_top(paths):
    assert permissions_file() == paths.home / "permissions.toml"
    assert zero_md_file() == paths.home / "ZERO.md"
    assert auth_file() == paths.home / "custody/auth.json"


def test_zeros_whole_home_is_hidden_from_commands(
    visible_dir, tmp_path, monkeypatch
):
    top = visible_dir / "zero-home"
    monkeypatch.setenv("ZERO_HOME", str(top))
    files = [top / "keys.toml", top / "models.toml", top / "config.toml",
             top / "ZERO.md", top / "state" / "state.sqlite",
             top / "state" / "sessions" / "other.jsonl",
             top / "run" / "server.lock"]
    for path in [*files, visible_dir / "plain.toml"]:
        path.parent.mkdir(parents=True, exist_ok=True)
        # A comment: models.toml is read for the keys' names
        path.write_text("# secret = 1\n")
    box = Sandbox(tmp_path / "workspace", private=private_folders())
    for path in files:
        result = run_bash(f"cat {path}", sandbox=box)
        assert "secret = 1" not in result.text and "No such file" in result.text
    # Control: the same file beside them is readable
    plain = run_bash(f"cat {visible_dir}/plain.toml", sandbox=box)
    assert "secret = 1" in plain.text


def test_an_inactive_home_is_ordinary_but_the_active_link_is_hidden(
    visible_dir, tmp_path, monkeypatch
):
    user = visible_dir / "user"
    usual = user / ".zero"
    files = [usual / "keys.toml", usual / "state" / "state.sqlite"]
    for path in files:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# secret = 1\n")
    other = visible_dir / "other-home"
    other.mkdir()
    (other / "keys.toml").symlink_to(usual / "keys.toml")
    monkeypatch.setenv("HOME", str(user))
    monkeypatch.setenv("ZERO_HOME", str(other))
    box = Sandbox(tmp_path / "workspace", private=private_folders())
    for path in files:
        result = run_bash(f"cat {path}", sandbox=box)
        assert "secret = 1" in result.text
    result = run_bash(f"cat {other}/keys.toml", sandbox=box)
    assert "No such file" in result.text and "secret = 1" not in result.text


# ------------------------------------------------------------ workspaces


def test_a_session_runs_in_its_workspace_writable_with_a_scratch_folder(
    paths, tmp_path
):
    """Writable in default."""
    folder = tmp_path / "project"
    folder.mkdir()
    (folder / "notes.txt").write_text("kept\n")
    command = ("pwd; cat notes.txt; touch made; "
               'echo scratch > "$TMPDIR/s" && cat "$TMPDIR/s"')
    model = ScriptedModel([bash(command), {"content": "done"}])
    runtime = scripted_runtime(paths, {"look": model})
    sid = send(runtime, "look", workspace=str(folder))["session"]
    runtime.start()
    assert runtime.wait(timeout=10)
    assert runtime.store.session(sid)["workspace"] == str(folder)
    records = Log(paths.sessions / f"{sid}.jsonl").records()
    result = next(
        r.entry.get("result") for r in records if entries.has(r.entry, "tool_result")
    )
    assert str(folder) in result and "kept" in result and "scratch" in result
    assert "Read-only file system" not in result
    assert (folder / "made").exists()
    settings_record = records[0].entry.get("settings")
    assert settings_record["workspace"] == str(folder)
    prompt = entries.project(replay_log.system_entry(records[0]))
    assert f"workspace: {folder}" in prompt
    assert "sandbox: on, read-only" not in prompt
    assert "Commands can write to the workspace and $TMPDIR" in prompt
    assert "- $TMPDIR: /" in prompt
    runtime.stop(timeout=5)


def test_a_session_at_root_stays_read_only(paths):
    """A workspace of / is never bound writable: it would open the whole
    machine and cover the sandbox's /dev, /proc and /tmp."""
    model = ScriptedModel([bash("touch /zero-root-test"), {"content": "done"}])
    runtime = scripted_runtime(paths, {"look": model})
    sid = send(runtime, "look")["session"]
    runtime.start()
    assert runtime.wait(timeout=10)
    records = Log(paths.sessions / f"{sid}.jsonl").records()
    result = next(
        r.entry.get("result") for r in records if entries.has(r.entry, "tool_result")
    )
    assert "Read-only file system" in result
    assert not Path("/zero-root-test").exists()
    assert "sandbox: on, read-only" in entries.project(
        replay_log.system_entry(records[0])
    )
    runtime.stop(timeout=5)


def test_a_new_sessions_workspace_is_an_existing_absolute_folder(paths, tmp_path):
    runtime = build_runtime(paths, model="scripted")
    assert runtime.store.session(send(runtime, "q")["session"])["workspace"] == "/"
    with pytest.raises(rt.Refused, match="absolute"):
        send(runtime, "q", workspace="relative/folder")
    with pytest.raises(rt.Refused, match="no folder"):
        send(runtime, "q", workspace=str(tmp_path / "missing"))


def test_a_gone_workspace_ends_the_turn_and_keeps_the_history(paths, tmp_path):
    folder = tmp_path / "project"
    folder.mkdir()
    model = ScriptedModel([{"content": "first"}, {"content": "never"}])
    runtime = scripted_runtime(paths, {"q": model})
    sid = send(runtime, "q", workspace=str(folder))["session"]
    runtime.start()
    assert runtime.wait(timeout=10)
    folder.rmdir()
    send(runtime, "again", session=sid)
    assert runtime.wait(timeout=10)
    records = Log(paths.sessions / f"{sid}.jsonl").records()
    ends = [r for r in records if entries.has(r.entry, "turn_end")]
    assert [e.entry.get("outcome") for e in ends] == ["answered", "failed"]
    assert ends[1].entry.get("detail") == f"this session's workspace {folder} is gone"
    assert [
        r.entry.get("text") for r in records if entries.has(r.entry, "user_message")
    ] == ["q", "again"]
    assert runtime.store.session(sid)["state"] == "failed"
    assert_history_valid(replay_log.replay(records))
    runtime.stop(timeout=5)


def test_root_as_the_workspace_keeps_the_sandbox_whole(visible_dir):
    box = Sandbox("/", read_only=True)
    result = run_bash(
        'pwd; echo t > "$TMPDIR/t" && cat "$TMPDIR/t"; test -r /proc/self/stat '
        "&& echo proc; "
        f"touch {visible_dir}/made", sandbox=box,
    )
    assert result.text.split("Output:\n")[1].splitlines()[:3] == ["/", "t", "proc"]
    assert "Read-only file system" in result.text
    assert not (visible_dir / "made").exists()


def test_an_outside_command_writes_to_the_sessions_tmp_through_tmpdir(
    tmp_path,
):
    from components.sandbox.sandbox import Outside

    box = Sandbox(tmp_path / "workspace", read_only=True)
    outside = Outside(tmp_path / "workspace", sandbox=box)
    wrote = run_bash('echo fetched > "$TMPDIR/f"', outside_sandbox=True,
                           sandbox=box, outside=outside)
    assert "Exit code: 0" in wrote.text
    # One path, one place: the file is where the outside call put it, and the
    # sandbox reads it at the same path
    made = Path(box.private_tmp()) / "f"
    assert made.read_text() == "fetched\n"
    assert "fetched" in run_bash(f"cat {made}", sandbox=box).text
    assert "fetched" in run_bash('cat "$TMPDIR/f"', sandbox=box).text
    # So the tool has no /tmp of its own to explain
    from core.tools import TOOLS

    described = TOOLS["run_command"]["schema"]["function"]["parameters"]["properties"]
    assert "/tmp" not in described["outside_sandbox"]["description"]


# ------------------------------------------------------------ busy and idle


def test_what_keeps_the_server_busy(paths, parking):
    models = {"q": ScriptedModel([bash("touch made"), {"content": "ok"}])}
    runtime = parking(models, FakeConsent([True]))
    assert runtime.busy_with() == {}
    sid = send(runtime, "q")["session"]
    # Queued: it could start a turn, so the server can't go
    assert runtime.busy_with() == {"queued": [sid]}
    assert not runtime.close_if_idle() and runtime.accepting
    # Parked on an ask: it waits on disk and keeps nothing up
    go(runtime)
    assert runtime.store.session(sid)["state"] == "waiting"
    assert runtime.busy_with() == {}
    assert runtime.close_if_idle() and not runtime.accepting


def test_a_running_job_keeps_the_server_busy(paths, tmp_path):
    models = {"q": ScriptedModel([bg("sleep 30"), {"content": "started"}])}
    (tmp_path / "workspace").mkdir()
    runtime = scripted_runtime(paths, models, tick=0.05)
    send(runtime, "q", workspace=str(tmp_path / "workspace"))
    runtime.start()
    assert runtime.wait(timeout=10)
    [job] = runtime.services["jobs"].running_jobs()
    assert runtime.busy_with() == {"jobs": [job["id"]]}
    assert not runtime.close_if_idle()
    runtime.services["jobs"].stop_job(job["id"], by="user")
    wait_for(lambda: not runtime.services["jobs"].running_jobs())
    runtime.stop(timeout=5)


def test_a_session_left_to_the_next_repair_keeps_nothing_up(make_runtime, paths):
    runtime = make_runtime({"q": ScriptedModel([{"content": "a"}])})
    sid = send(runtime, "q")["session"]
    runtime.store.begin(runtime.store.rows(sid)[0]["arrival"], sid)
    # A queued message that isn't the log's open turn: run_turn raises
    log = runtime.log(sid)
    log.append("session", model="scripted", mode="workspace")
    log.append("user", inbox="other", text="x", source="cli")
    runtime.store.requeue(runtime.store.rows(sid)[0]["arrival"], sid)
    runtime.started = True
    runtime.dispatch()
    wait_for(lambda: sid in runtime.blocked)
    assert runtime.busy_with() == {}


def test_the_server_leaves_when_idle_but_not_while_a_client_is_connected(paths):
    zero = Server(build_runtime(paths, model="scripted"), paths,
                  server_idle_minutes=0.4 / 60)
    thread = serving(zero)
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.connect(str(paths.socket))
    try:
        time.sleep(1.2)
        assert thread.is_alive() and paths.socket.exists()
    finally:
        client.close()
    thread.join(5)
    assert not thread.is_alive()
    assert not paths.socket.exists()
    assert not paths.lock.exists()
    with home_lock.acquire_server_lock(paths, wait_seconds=0):
        assert home_lock.active_slots(paths.home) == {home_lock.SERVER}


def test_a_message_dropped_at_the_idle_exit_is_admitted_once_by_the_next_server(
    paths, tmp_path
):
    models = {"q": ScriptedModel([{"content": "one answer"}])}
    first = scripted_runtime(paths, models)
    ack = first.admit(
        rt.Message("m-1", "q", workspace=str(tmp_path), source="cli")
    )
    # The ack was lost with the server; the client resends the same id
    second = scripted_runtime(paths, models)
    again = rt.Message("m-1", "q", workspace=str(tmp_path), source="cli")
    # The first's ack again, what became of it included
    assert second.admit(again) == {
        "admitted": False, "session": ack["session"], "handled_as": "started",
    }
    second.start()
    assert second.wait(timeout=10)
    records = Log(paths.sessions / f"{ack['session']}.jsonl").records()
    assert [
        r.entry.get("text") for r in records if entries.has(r.entry, "user_message")
    ] == ["q"]
    second.stop(timeout=5)


# ------------------------------------------------------------ stops and bye


class Held(ScriptedModel):
    """Waits to be released, then answers."""

    def __init__(self, script):
        super().__init__(script)
        self.entered = threading.Event()
        self.release = threading.Event()

    def create(self, *args, **kwargs):
        if not self.calls:
            self.entered.set()
            assert self.release.wait(10)
        return super().create(*args, **kwargs)


def test_shutdown_asks_while_busy_then_drains_and_says_bye(paths, tmp_path):
    model = Held([{"content": "late"}])
    runtime = scripted_runtime(paths, {"slow": model})
    zero = Server(runtime, paths)
    thread = serving(zero)
    sid = send(runtime, "slow", workspace=str(tmp_path))["session"]
    assert model.entered.wait(5)
    watch = Watch(paths.socket, sid)
    try:
        reply = request(paths.socket, {
            "message": "server/stop", "protocol": version.PROTOCOL, "id": "s-1",
        })
        assert reply == {"ok": True, "stopping": False,
                         "busy_with": {"turns": [sid]}}
        # A restart for a newer build is never forced on a busy server
        reply = request(paths.socket, {
            "message": "server/stop", "protocol": version.PROTOCOL, "id": "s-2",
            "force": True, "reason": "restart",
        })
        assert not reply["stopping"]
        reply = request(paths.socket, {
            "message": "server/stop", "protocol": version.PROTOCOL, "id": "s-3",
            "force": True,
        })
        assert reply == {"ok": True, "stopping": True}
        model.release.set()
        events = list(watch)
        assert watch.bye == "stopped"
        assert any(
            wire_entries.entry_type(e.get("record")) == "chat/user_message"
            for e in events
        )
    finally:
        model.release.set()
        watch.close()
    thread.join(20)
    assert not thread.is_alive() and not paths.socket.exists()


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_a_clean_stop_resumes_without_a_try_and_a_crash_uses_one(
    make_runtime, paths
):
    # Clean: the stop's drain ends before the turn does, and the process goes
    # with it: no write after this
    model = Held([{"content": "never written"}])
    first = make_runtime({"q": model})
    sid = send(first, "q")["session"]
    first.start()
    assert model.entered.wait(5)
    session = first.live[sid]
    session.log = FailingLog(session.log.path, len(session.log.records()))
    assert not first.stop(timeout=0.2)
    model.release.set()
    wait_for(lambda: not first.runners)
    row = first.store.rows(sid)[0]
    assert row["clean_stop"] == 1 and row["resume_count"] == 0
    second = make_runtime({"q": ScriptedModel([{"content": "resumed"}])})
    second.start()
    assert second.wait(timeout=10)
    row = second.store.rows(sid)[0]
    assert (row["status"], row["resume_count"], row["clean_stop"]) == ("done", 0, 0)
    second.stop(timeout=5)
    # A crash: the same kind of cut-off turn, with no stop to mark it
    third = make_runtime({"c": ScriptedModel([bash("echo hi")])})
    crashed = send(third, "c")["session"]
    cut_off(third, crashed)
    fourth = make_runtime({"c": ScriptedModel([{"content": "back"}])})
    fourth.start()
    assert fourth.wait(timeout=10)
    assert fourth.store.rows(crashed)[0]["resume_count"] == 1
    fourth.stop(timeout=5)


# ------------------------------------------------------------ starting


def test_two_clients_starting_at_once_make_one_server(paths, tmp_path):
    command = scripted_server_command(tmp_path, [])
    replies, reports = [], []

    def client():
        replies.append(launcher.ensure_server(
            paths, command=command, systemd=False, report=reports.append,
        ))

    threads = [threading.Thread(target=client) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(20)
    try:
        assert len(replies) == 2
        assert replies[0]["pid"] == replies[1]["pid"]
        assert len([r for r in reports if r.startswith("Started")]) == 1
    finally:
        stop_pid(replies[0]["pid"])


def test_detached_launcher_retains_kernel_provenance_for_an_orphan(paths, tmp_path, monkeypatch):
    paths.make()
    proof = tmp_path / "provenance.json"
    code = """
import json
import os
from pathlib import Path
import sys
import time

sys.path.insert(0, sys.argv[1])
from server.peers import Peers
from operating_system.linux.process_identity import process_parent as parent

proof = Path(sys.argv[2])
user = int(sys.argv[3])
directory = proof.parent
pid_file = directory / "command.pid"
child = os.fork()
if child == 0:
    os.setsid()
    if os.fork():
        os._exit(0)
    unfinished = directory / "command-pending"
    unfinished.write_text(str(os.getpid()))
    unfinished.rename(pid_file)
    for _ in range(200):
        if (directory / "stop").exists():
            break
        time.sleep(0.01)
    os._exit(0)

os.waitpid(child, 0)
peers = Peers()
deadline = time.monotonic() + 2
while not pid_file.exists() or parent(int(pid_file.read_text())) != peers.subreaper_pid:
    if time.monotonic() >= deadline:
        raise SystemExit(1)
    time.sleep(0.01)
command = int(pid_file.read_text())
result = {"pid": os.getpid(), "subreaper": peers.subreaper_pid, "command": command,
          "command_classified": peers.is_zero_command(command),
          "user_classified": peers.is_zero_command(user)}
temporary = directory / "pending.json"
temporary.write_text(json.dumps(result))
temporary.rename(proof)
for _ in range(200):
    if (directory / "stop").exists() and not Path(f"/proc/{command}").exists():
        break
    time.sleep(0.01)
"""
    started = []

    def spawn(argv, **options):
        process = subprocess.Popen(argv, **options)
        started.append(process)
        return process

    def hello(_paths, timeout):
        return json.loads(proof.read_text()) if proof.exists() else None

    monkeypatch.setattr(launcher, "hello", hello)
    source = Path(__file__).resolve().parents[3]
    try:
        found = launcher.start(
            paths, paths.unit,
            [sys.executable, "-B", "-c", code, str(source), str(proof), str(os.getpid())],
            spawn, None, False, 4, lambda _line: None,
        )
        reaper, = started
        assert found["subreaper"] == reaper.pid
        assert found["command_classified"] and not found["user_classified"]
        (tmp_path / "stop").touch()
        assert reaper.wait(3) == 0
        assert not Path(f"/proc/{found['command']}").exists()
    finally:
        (tmp_path / "stop").touch(exist_ok=True)
        for process in started:
            if process.poll() is None:
                process.terminate()
                process.wait(3)


def orphan_command(tmp_path):
    ready = tmp_path / "orphan-pid"
    release = tmp_path / "release-orphan"
    script = tmp_path / "orphan.py"
    script.write_text("""
import os
import sys
import time
from pathlib import Path

if os.fork():
    os._exit(0)
os.setsid()
if os.fork():
    os._exit(0)
devnull = os.open(os.devnull, os.O_RDWR)
for fd in (0, 1, 2):
    os.dup2(devnull, fd)
os.close(devnull)
marker, release = map(Path, sys.argv[1:])
pending = marker.with_suffix(".tmp")
pending.write_text(str(os.getpid()))
pending.rename(marker)
deadline = time.monotonic() + 45
while not release.exists() and time.monotonic() < deadline:
    time.sleep(0.02)
""")
    command = shlex.join([sys.executable, "-IB", str(script), str(ready), str(release)])
    return command, ready, release


def test_an_orphan_is_reaped_while_a_tracked_job_keeps_exit_code_42(paths, tmp_path):
    command, ready, release = orphan_command(tmp_path)
    job = f"{command}; while [ ! -e {shlex.quote(str(release))} ]; do sleep 0.02; done; exit 42"
    argv = scripted_server_command(tmp_path, [bg(job), {"content": "Started."},
                                              {"content": "Finished."}])
    pid = launcher.ensure_server(paths, command=argv, systemd=False)["pid"]
    try:
        turn = Connection(paths).call({
            "message": "session/submit", "id": "orphan-and-job", "text": "Run the job.",
            "source": "cli", "mode": "full", "network": "on", "workspace": str(tmp_path),
        })
        assert turn["ok"], turn
        wait_for(ready.exists)
        orphan = int(ready.read_text())
        wait_for(lambda: process_identity.process_parent(orphan) == pid)
        release.touch()

        def ended_job():
            jobs = Connection(paths).call({"message": "job/list", "session": turn["session"]})
            return next((row for row in jobs["jobs"] if row["state"] == "ended"), None)

        assert wait_for(ended_job)["exit_code"] == 42
        wait_for(lambda: process_identity.process_state(orphan) is None)
        assert launcher.hello(paths)["pid"] == pid
    finally:
        release.touch(exist_ok=True)
        stop_pid(pid)


@pytest.mark.parametrize("inject_enfile", [False, True], ids=["normal", "transient-enfile"])
def test_drain_timeout_kills_children_before_releasing_server_identity(paths, tmp_path, inject_enfile):
    command, ready, release = orphan_command(tmp_path)
    receipt = tmp_path / "cleanup-order.json"
    job = f"{command}; while [ ! -e {shlex.quote(str(release))} ]; do sleep 0.05; done"
    argv = scripted_server_command(tmp_path, [
        {"tools": [("run_command", {"command": job})]}, {"content": "Finished."},
    ])
    runner = """
import errno
import json
import os
import select
import subprocess
import sys
import threading
from pathlib import Path
from unittest.mock import patch

folder, config, receipt, inject_enfile = sys.argv[1:]
sys.path.insert(0, folder)
import serve_scripted
from operating_system import home_lock
from operating_system import process_identity
from paths import Paths
from server import server

server.DRAIN_SECONDS = 0.05
accept = server.Server.accept
cleanup = process_identity.ChildReaper.shutdown_cleanup
stalled_pid = None
stalled_launch = None
launch_outcomes = []
ready_read, ready_write = os.pipe()
exec_read, exec_write = os.pipe()

def block_before_exec():
    os.write(ready_write, str(os.getpid()).encode())
    os.read(exec_read, 1)

def launch():
    try:
        child = subprocess.Popen(
            ["/bin/sleep", "60"], stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, preexec_fn=block_before_exec,
        )
    except Exception as error:
        launch_outcomes.append(error)
    else:
        launch_outcomes.append(child)

def accept_with_child(self, listener):
    global stalled_pid, stalled_launch
    stalled_launch = threading.Thread(target=launch)
    stalled_launch.start()
    ready = select.poll()
    ready.register(ready_read, select.POLLIN)
    assert ready.poll(3000), "the child did not reach preexec_fn"
    stalled_pid = int(os.read(ready_read, 32))
    accept(self, listener)

def check_cleanup(self, *, drained):
    home = Paths().home
    pid = os.getpid()
    children = process_identity.direct_children_of(pid)
    pin = os.pidfd_open
    pin_attempts = 0

    def pin_with_transient_failure(child, *args, **kwargs):
        nonlocal pin_attempts
        if child == stalled_pid:
            pin_attempts += 1
            assert home_lock.active_slots(home) == {home_lock.SERVER}
            assert process_identity.discover_role_holders(home) == ([("server", pid)], 0, set())
            if pin_attempts == 1:
                raise OSError(errno.ENFILE, os.strerror(errno.ENFILE))
        return pin(child, *args, **kwargs)

    if inject_enfile == "True":
        with patch.object(os, "pidfd_open", pin_with_transient_failure):
            cleanup(self, drained=drained)
        assert pin_attempts >= 2
    else:
        cleanup(self, drained=drained)
    assert not drained
    assert stalled_pid in children, children
    assert self._pending_launches == 0
    stalled_launch.join(2)
    assert not stalled_launch.is_alive()
    assert len(launch_outcomes) == 1
    assert type(launch_outcomes[0]) is RuntimeError, launch_outcomes
    assert str(launch_outcomes[0]) == "ZERO's server is cleaning up its children"
    assert process_identity.direct_children_of(pid) == set()
    assert all(process_identity.process_state(child) is None for child in children)
    assert process_identity.discover_role_holders(home) == ([("server", pid)], 0, set())
    assert home_lock.active_slots(home) == {home_lock.SERVER}
    Path(receipt).write_text(json.dumps(sorted(children)))

server.Server.accept = accept_with_child
process_identity.ChildReaper.shutdown_cleanup = check_cleanup
sys.argv = [folder, config]
try:
    serve_scripted.main()
finally:
    for fd in (ready_read, ready_write, exec_read, exec_write):
        os.close(fd)
"""
    env = {**os.environ, "ZERO_HOME": str(paths.home)}
    env.pop(process_identity.UNIT_ENV, None)
    server = subprocess.Popen(
        [sys.executable, "-IB", "-c", runner, str(SERVE_SCRIPTED.parent), argv[-1],
         str(receipt), str(inject_enfile)],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        start_new_session=True,
    )
    try:
        assert wait_for(lambda: launcher.hello(paths))["pid"] == server.pid
        turn = Connection(paths).call({
            "message": "session/submit", "id": "drain-timeout", "text": "Hold the turn.",
            "source": "cli", "mode": "full", "network": "on", "workspace": str(tmp_path),
        })
        assert turn["ok"], turn
        wait_for(ready.exists)
        orphan = int(ready.read_text())
        wait_for(lambda: process_identity.process_parent(orphan) == server.pid)
        server.terminate()
        output, _ = server.communicate(timeout=10)
        assert server.returncode == 0, output
        assert orphan in json.loads(receipt.read_text())
        assert process_identity.discover_role_holders(paths.home) == ([], 0, set())
        assert home_lock.active_slots(paths.home) == set()
    finally:
        release.touch(exist_ok=True)
        if server.poll() is None:
            server.terminate()
            try:
                server.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(server.pid, signal.SIGKILL)
                server.communicate(timeout=5)


@pytest.mark.skipif(sys.platform != "linux", reason="subreaper provenance is Linux-only")
@pytest.mark.parametrize("launch_mode", ["detached", "foreground"])
def test_reparented_helper_is_refused_and_terminated_across_restarts(
    paths, tmp_path, launch_mode, monkeypatch
):
    from apps.http_door.door import Door
    from apps.http_door.guard import sign_in_code
    import http.client
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from test_http_door import read_events, send

    paths.make()
    paths.app_token.write_text("reparent-token\n")
    source = Path(__file__).resolve().parents[3]
    cli_script = source / "apps" / "cli" / "main.py"
    door = Door(paths, 0, idle_seconds=60, ensure=lambda: None)
    door_thread = threading.Thread(target=door.serve, daemon=True)
    door_thread.start()

    helper_script = tmp_path / "helper.py"
    helper_script.write_text(
        "import http.client, json, os, socket, sys, time\n"
        "from pathlib import Path\n"
        "sock_path, port, token, out_file, probe_log = (\n"
        "    sys.argv[1], int(sys.argv[2]), sys.argv[3], Path(sys.argv[4]), Path(sys.argv[5])\n"
        ")\n"
        "if os.fork():\n"
        "    os._exit(0)\n"
        "os.setsid()\n"
        "if os.fork():\n"
        "    os._exit(0)\n"
        "devnull = os.open(os.devnull, os.O_RDWR)\n"
        "for fd in (0, 1, 2):\n"
        "    os.dup2(devnull, fd)\n"
        "os.close(devnull)\n"
        "def probe_once():\n"
        "    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:\n"
        "        conn.settimeout(2)\n"
        "        try:\n"
        "            conn.connect(sock_path)\n"
        f"            hello = dict(message='server/hello', protocol={version.PROTOCOL})\n"
        "            conn.sendall(json.dumps(hello).encode() + bytes([10]))\n"
        "            direct = json.loads(conn.makefile('rb').readline())\n"
        "        except (FileNotFoundError, ConnectionRefusedError, ConnectionResetError, BrokenPipeError):\n"
        "            direct = None\n"
        "    http_conn = http.client.HTTPConnection('127.0.0.1', port, timeout=2)\n"
        "    try:\n"
        "        http_conn.request('POST', '/api/request', body=json.dumps({'message': 'server/hello'}),\n"
        "                          headers={'Host': f'127.0.0.1:{port}', 'Content-Type': 'application/json',\n"
        "                                   'Authorization': f'Bearer {token}'})\n"
        "        resp = http_conn.getresponse()\n"
        "        relayed_status = resp.status\n"
        "        resp.read()\n"
        "    finally:\n"
        "        http_conn.close()\n"
        "    sse_conn = http.client.HTTPConnection('127.0.0.1', port, timeout=2)\n"
        "    try:\n"
        "        sse_conn.request('GET', '/api/events',\n"
        "                         headers={'Host': f'127.0.0.1:{port}',\n"
        "                                  'Authorization': f'Bearer {token}'})\n"
        "        sse_resp = sse_conn.getresponse()\n"
        "        sse_status = sse_resp.status\n"
        "        sse_type = sse_resp.getheader('Content-Type')\n"
        "        sse_error = (json.loads(sse_resp.read()).get('error')\n"
        "                     if sse_type == 'application/json' else None)\n"
        "    finally:\n"
        "        sse_conn.close()\n"
        "    return {'pid': os.getpid(), 'direct': direct,\n"
        "            'relayed_status': relayed_status,\n"
        "            'sse_status': sse_status, 'sse_type': sse_type, 'sse_error': sse_error}\n"
        "initial = probe_once()\n"
        "tmp = out_file.with_suffix('.tmp')\n"
        "tmp.write_text(json.dumps(initial))\n"
        "tmp.rename(out_file)\n"
        "while True:\n"
        "    sample = probe_once()\n"
        "    with open(probe_log, 'a', encoding='utf-8') as fh:\n"
        "        fh.write(json.dumps(sample) + '\\n')\n"
        "    time.sleep(0.05)\n"
    )
    probe_out = tmp_path / "helper-result.json"
    probe_log = tmp_path / "helper-probes.jsonl"
    command_to_run = (
        f"{sys.executable} -I {helper_script} {paths.socket} {door.port} "
        f"reparent-token {probe_out} {probe_log}"
    )

    model_calls = []

    class FakeModelHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_GET(self):
            payload = json.dumps({"data": [{"id": "scripted"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            if length:
                self.rfile.read(length)
            if not self.path.endswith("/chat/completions"):
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            step = len(model_calls)
            model_calls.append(step)
            if step == 0:
                chunks = [
                    {
                        "choices": [{
                            "delta": {
                                "role": "assistant",
                                "tool_calls": [{
                                    "index": 0,
                                    "id": "call-reparent-1",
                                    "type": "function",
                                    "function": {
                                        "name": "run_command",
                                        "arguments": json.dumps({"command": command_to_run}),
                                    },
                                }],
                            },
                            "finish_reason": None,
                        }],
                    },
                    {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
                ]
            else:
                chunks = [
                    {"choices": [{"delta": {"role": "assistant", "content": "done"}, "finish_reason": None}]},
                    {"choices": [{"delta": {}, "finish_reason": "stop"}]},
                ]
            body = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks) + "data: [DONE]\n\n"
            encoded = body.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

    fake_model = HTTPServer(("127.0.0.1", 0), FakeModelHandler)
    model_port = fake_model.server_address[1]
    model_thread = threading.Thread(target=fake_model.serve_forever, daemon=True)
    model_thread.start()
    (paths.home / "models.toml").write_text(
        "[ollama]\n"
        'api = "chat_completions"\n'
        f'url = "http://127.0.0.1:{model_port}/v1"\n'
        "context_window = 65536\n"
    )

    def start_real_server():
        if launch_mode == "detached":
            reply = launcher.ensure_server(
                paths, command=scripted_server_command(tmp_path, [
                    {"tools": [("run_command", {"command": command_to_run})]},
                    {"content": "done"},
                ]),
                systemd=False, report=lambda _line: None,
            )
            return None, reply["pid"]
        env = {**os.environ, "ZERO_HOME": str(paths.home)}
        env.pop("ZERO_SERVER_UNIT", None)
        env.pop("ZERO_SERVER_SUBREAPER_PID", None)
        proc = subprocess.Popen(
            [sys.executable, "-I", str(cli_script), "server", "--model", "ollama/scripted"],
            env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )
        deadline = time.monotonic() + 10
        reply = None
        while time.monotonic() < deadline:
            reply = launcher.hello(paths, timeout=0.5)
            if reply is not None:
                break
            time.sleep(0.05)
        assert reply is not None, "foreground zero server failed to start"
        return proc, reply["pid"]

    def check_user_client_ok():
        direct = request(paths.socket, {"message": "server/hello", "protocol": version.PROTOCOL})
        assert direct["ok"] is True
        conn = http.client.HTTPConnection("127.0.0.1", door.port, timeout=3)
        try:
            conn.request(
                "POST", "/api/request",
                body=json.dumps({"message": "server/hello"}),
                headers={
                    "Host": f"127.0.0.1:{door.port}",
                    "Content-Type": "application/json",
                    "Cookie": door.guard.set_cookie(door.guard.sign_in(sign_in_code("reparent-token")).cookie),
                },
            )
            resp = conn.getresponse()
            body = json.loads(resp.read())
            assert resp.status == 200 and body["ok"] is True
        finally:
            conn.close()

    fg_proc = None
    fg_proc2 = None
    server_pid = None
    server_pid2 = None
    helper_pid = None
    reaper_pid = None
    reaper_stopped = False
    maintenance = None
    try:
        fg_proc, server_pid = start_real_server()
        reaper_pid = int(Path(f"/proc/{server_pid}/stat").read_text().rpartition(")")[2].split()[1])
        assert reaper_pid > 1
        if fg_proc is not None:
            assert reaper_pid == fg_proc.pid
        check_user_client_ok()

        reply = request(paths.socket, {
            "message": "session/submit", "protocol": version.PROTOCOL,
            "id": f"spawn-helper-{launch_mode}",
            "text": "run helper", "mode": "full", "network": "on",
            "workspace": str(tmp_path), "source": "cli",
        })
        assert reply["ok"], reply

        wait_for(lambda: probe_out.exists(), timeout=10)
        found = json.loads(probe_out.read_text())
        helper_pid = found["pid"]
        refused = {"ok": False, "code": "authorization_refused", "error": process_identity.COMMAND_REFUSED}
        assert found["direct"] == refused
        wait_for(lambda: process_identity.process_parent(helper_pid) == server_pid)
        # The server must reject this PID even when a trusted client can reach its socket.
        direct = request(paths.socket, {
            "message": "server/hello", "protocol": version.PROTOCOL, "relayed_for_pid": helper_pid,
        })
        assert direct["ok"] is False
        assert direct["code"] == "authorization_refused"
        assert direct["error"] == process_identity.COMMAND_REFUSED
        assert found["relayed_status"] == 403
        assert found["sse_status"] == 403 and found["sse_type"] == "application/json"
        assert Path(f"/proc/{helper_pid}").exists()

        # A crash leaves the orphan with the stopped supervisor, whose role
        # and admission must outlast the cleanup.
        os.kill(reaper_pid, signal.SIGSTOP)
        reaper_stopped = True
        wait_for(lambda: process_identity.process_state(reaper_pid) == "T", timeout=5)
        server_target = process_identity.ProcessTarget(server_pid, os.pidfd_open(server_pid))
        try:
            server_target.send_signal(signal.SIGKILL)
            # The leader can be a zombie while other threads still hold the role socket.
            assert server_target.wait_exited(5), "the server's threads did not exit"
        finally:
            server_target.close()
        assert process_identity.process_state(server_pid) == "Z"
        wait_for(lambda: process_identity.process_parent(helper_pid) == reaper_pid)
        paths.socket.unlink(missing_ok=True)
        cleanup_roles = ([("supervisor", reaper_pid)], 0, set())
        wait_for(
            lambda: process_identity.discover_role_holders(paths.home) == cleanup_roles,
            timeout=5,
        )

        with pytest.raises(home_lock.HomeLockBusy):
            home_lock.acquire_maintenance_lock(paths, wait_seconds=0)

        force_stop = subprocess.run(
            [sys.executable, "-I", str(cli_script), "server", "stop", "--force"],
            env={**os.environ, "ZERO_HOME": str(paths.home)},
            capture_output=True, text=True, timeout=5,
        )
        assert force_stop.returncode == 0, force_stop.stderr
        assert "isn't running" in force_stop.stdout, force_stop.stdout
        assert process_identity.process_state(reaper_pid) == "T"

        def probe_samples():
            if not probe_log.exists():
                return []
            return [json.loads(line) for line in probe_log.read_text().splitlines() if line.strip()]

        supervisor_fds = process_identity.PROC / str(reaper_pid) / "fd"
        iterdir = Path.iterdir

        def unreadable_supervisor(path):
            if path == supervisor_fds:
                raise PermissionError(str(path))
            return iterdir(path)

        with monkeypatch.context() as unavailable:
            unavailable.setattr(Path, "iterdir", unreadable_supervisor)
            assert process_identity.discover_role_holders(paths.home) == ([], 1, {reaper_pid})
            before_count = len(probe_samples())

            def refused_for_unreadable_role():
                samples = probe_samples()[before_count:]
                for sample in samples:
                    assert sample["sse_status"] == 403, sample
                    assert sample["sse_type"] == "application/json", sample
                return any("pairing cookie" in sample["sse_error"]
                           for sample in samples)

            wait_for(refused_for_unreadable_role, timeout=5)
            paired, _ = send(door, "GET", "/?sign_in=" + sign_in_code("reparent-token"))
            assert paired.status == 303
            cookie = paired.getheader("Set-Cookie").split(";", 1)[0]
            conn, stream = send(door, "GET", "/api/events", extra={"Cookie": cookie},
                                read=False, timeout_seconds=5)
            try:
                assert stream.status == 200
                assert stream.getheader("Content-Type") == "text/event-stream"
                assert read_events(stream, lambda kind, _: kind == "asleep") == [
                    ("asleep", {"why": "no server"}),
                ]
            finally:
                stream.close()
                conn.close()
        assert not paths.socket.exists()

        waiting = threading.Event()
        maintenance_result = []

        def wait_for_maintenance():
            waiting.set()
            try:
                with home_lock.acquire_maintenance_lock(paths, wait_seconds=8):
                    maintenance_result.append(process_identity.process_state(helper_pid))
            except (OSError, home_lock.HomeLockBusy) as error:
                maintenance_result.append(error)

        maintenance = threading.Thread(target=wait_for_maintenance)
        maintenance.start()
        assert waiting.wait(2) and maintenance.is_alive()

        os.kill(reaper_pid, signal.SIGCONT)
        reaper_stopped = False
        if fg_proc is not None:
            assert fg_proc.wait(5) == 128 + signal.SIGKILL
        maintenance.join(10)
        assert maintenance_result == [None]
        fg_proc2, server_pid2 = start_real_server()
        assert not Path(f"/proc/{helper_pid}").exists()
        check_user_client_ok()

        # Verify zero probe samples from the old helper ever received authority.
        samples = probe_samples()
        assert samples
        for sample in samples:
            assert sample["direct"] in (None, refused), sample
            assert sample["relayed_status"] in (403, 503), sample
            assert sample["sse_status"] == 403, sample
            assert sample["sse_type"] == "application/json", sample
    finally:
        if reaper_stopped and reaper_pid is not None:
            try:
                os.kill(reaper_pid, signal.SIGCONT)
            except ProcessLookupError:
                pass
        if maintenance is not None:
            maintenance.join(10)
        if helper_pid is not None:
            try:
                os.kill(helper_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        for pid in (server_pid2, server_pid):
            if pid is not None:
                stop_pid(pid)
        for proc in (fg_proc2, fg_proc):
            if proc is not None and proc.poll() is None:
                proc.terminate()
                proc.wait(3)
        fake_model.shutdown()
        fake_model.server_close()
        model_thread.join(3)
        door.stop()
        door_thread.join(3)


@pytest.mark.skipif(sys.platform != "linux", reason="subreaper provenance is Linux-only")
@pytest.mark.parametrize("launch_mode", ["detached", "foreground"])
def test_subreaper_reaps_helper_when_spawn_cleanup_fails_before_replacement(
    paths, tmp_path, launch_mode
):
    paths.make()
    source = Path(__file__).resolve().parents[3]
    helper_pid_file = tmp_path / "orphan.pid"
    child_script = tmp_path / "spawn_orphan.py"
    child_script.write_text(
        "import os, sys, time\n"
        "from pathlib import Path\n"
        "pid_file = Path(sys.argv[1])\n"
        "if os.fork() == 0:\n"
        "    os.setsid()\n"
        "    if os.fork():\n"
        "        os._exit(0)\n"
        "    tmp = pid_file.with_suffix('.tmp')\n"
        "    tmp.write_text(str(os.getpid()))\n"
        "    tmp.rename(pid_file)\n"
        "    time.sleep(60)\n"
        "os.wait()\n"
        "time.sleep(60)\n"
    )
    # Fail after the child has inherited admission and spawned a helper.
    # The supervisor still owns cleanup when its post-spawn work raises.
    runner = (
        "import os, sys, time\n"
        "from pathlib import Path\n"
        f"sys.path.insert(0, {str(source)!r})\n"
        "from server import main as server_main\n"
        "set_inheritable = os.set_inheritable\n"
        f"pid_file = Path({str(helper_pid_file)!r})\n"
        "def fail_after_spawn(fd, inheritable):\n"
        "    set_inheritable(fd, inheritable)\n"
        "    if not inheritable:\n"
        "        deadline = time.monotonic() + 5\n"
        "        while not pid_file.exists() and time.monotonic() < deadline:\n"
        "            time.sleep(0.02)\n"
        "        raise OSError('simulated post-spawn failure')\n"
        "os.set_inheritable = fail_after_spawn\n"
        f"server_main.run_with_subreaper([sys.executable, '-I', {str(child_script)!r}, {str(helper_pid_file)!r}])\n"
    )
    env = {**os.environ, "ZERO_HOME": str(paths.home)}
    env.pop("ZERO_SERVER_UNIT", None)
    env.pop("ZERO_SERVER_SUBREAPER_PID", None)
    proc = subprocess.Popen(
        [sys.executable, "-I", "-c", runner],
        env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    helper_pid = None
    replacement_pid = None
    fg_proc = None
    try:
        wait_for(lambda: helper_pid_file.exists(), timeout=5)
        helper_pid = int(helper_pid_file.read_text().strip())
        assert proc.wait(timeout=8) != 0
        assert "simulated post-spawn failure" in proc.stderr.read().decode()
        assert not Path(f"/proc/{helper_pid}").exists()
        assert home_lock.active_slots(paths.home) == set()

        # Now start a normal replacement server and verify an independent client succeeds.
        if launch_mode == "detached":
            reply = launcher.ensure_server(
                paths, command=scripted_server_command(tmp_path, [{"content": "ok"}]),
                systemd=False, report=lambda _line: None,
            )
            replacement_pid = reply["pid"]
        else:
            cli_script = source / "apps" / "cli" / "main.py"
            fg_proc = subprocess.Popen(
                [sys.executable, "-I", str(cli_script), "server"],
                env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            )
            reply = wait_for(lambda: launcher.hello(paths, timeout=0.5), timeout=10)
            replacement_pid = reply["pid"]
        assert not Path(f"/proc/{helper_pid}").exists()
        assert request(paths.socket, {
            "message": "server/hello", "protocol": version.PROTOCOL,
        })["ok"] is True
    finally:
        if helper_pid is not None:
            try:
                os.kill(helper_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        if proc.poll() is None:
            proc.kill()
            proc.wait(3)
        if replacement_pid is not None:
            stop_pid(replacement_pid)
        if fg_proc is not None and fg_proc.poll() is None:
            fg_proc.terminate()
            fg_proc.wait(3)


def test_force_stop_stops_busy_pre_upgrade_server_and_allows_candidate_start(paths, tmp_path):
    from client.connection import ProtocolError

    paths.make()
    source = Path(__file__).resolve().parents[3]
    cli_script = source / "apps" / "cli" / "main.py"
    ready_file = tmp_path / "legacy-ready"
    legacy_script = tmp_path / "legacy_protocol9_server.py"
    # Emulate an eba4888 protocol-9 server: single-line PID in server.lock (no
    # second lock file), listening on zero.sock, and reporting a busy turn.
    legacy_script.write_text(
        "import fcntl, json, os, signal, socket, sys, time\n"
        "from pathlib import Path\n"
        "lock_path = Path(sys.argv[1])\n"
        "sock_path = Path(sys.argv[2])\n"
        "ready_path = Path(sys.argv[3])\n"
        "stopping = False\n"
        "def on_term(*_):\n"
        "    global stopping\n"
        "    stopping = True\n"
        "signal.signal(signal.SIGTERM, on_term)\n"
        "lock = open(lock_path, 'a+')\n"
        "fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
        "lock.seek(0)\n"
        "lock.truncate()\n"
        "lock.write(str(os.getpid()))\n"
        "lock.flush()\n"
        "sock_path.unlink(missing_ok=True)\n"
        "listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)\n"
        "listener.bind(str(sock_path))\n"
        "listener.listen()\n"
        "listener.settimeout(0.05)\n"
        "ready_path.write_text(str(os.getpid()))\n"
        "try:\n"
        "    while not stopping:\n"
        "        try:\n"
        "            conn, _ = listener.accept()\n"
        "        except TimeoutError:\n"
        "            continue\n"
        "        with conn:\n"
        "            conn.settimeout(1.0)\n"
        "            line = b''\n"
        "            while not line.endswith(b'\\n'):\n"
        "                chunk = conn.recv(4096)\n"
        "                if not chunk:\n"
        "                    break\n"
        "                line += chunk\n"
        "            if not line:\n"
        "                continue\n"
        "            req = json.loads(line)\n"
        "            if req.get('message') == 'server/hello':\n"
        "                reply = {\n"
        "                    'ok': True, 'protocol': 9, 'version': '0.6.11',\n"
        "                    'build': 'eba4888-legacy', 'pid': os.getpid(),\n"
        "                    'started_at': time.time(),\n"
        "                    'busy_with': {'turns': ['busy-legacy']},\n"
        "                }\n"
        "            else:\n"
        "                reply = {'ok': True, 'stopping': False, 'busy_with': {'turns': ['busy-legacy']}}\n"
        "            conn.sendall((json.dumps(reply) + '\\n').encode())\n"
        "finally:\n"
        "    listener.close()\n"
        "    sock_path.unlink(missing_ok=True)\n"
        "    lock.close()\n"
    )
    legacy = subprocess.Popen(
        [sys.executable, "-I", str(legacy_script), str(paths.lock), str(paths.socket), str(ready_file)],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    candidate_pid = None
    try:
        wait_for(ready_file.exists, timeout=5)
        with pytest.raises(ProtocolError, match="zero server stop --force"):
            launcher.ensure_server(
                paths, command=scripted_server_command(tmp_path, []),
                systemd=False, report=lambda _line: None,
            )
        force_stop = subprocess.run(
            [sys.executable, "-I", str(cli_script), "server", "stop", "--force"],
            env={**os.environ, "ZERO_HOME": str(paths.home)},
            capture_output=True, text=True, timeout=8,
        )
        assert force_stop.returncode == 0, force_stop.stderr
        assert f"Stopped ZERO's server (pid {legacy.pid})." in force_stop.stdout, force_stop.stdout
        assert legacy.wait(timeout=5) == 0

        reply = launcher.ensure_server(
            paths, command=scripted_server_command(tmp_path, []),
            systemd=False, report=lambda _line: None,
        )
        candidate_pid = reply["pid"]
        assert candidate_pid != legacy.pid
        assert request(paths.socket, {
            "message": "server/hello", "protocol": version.PROTOCOL,
        })["ok"] is True
    finally:
        if legacy.poll() is None:
            legacy.kill()
            legacy.wait(3)
        if candidate_pid is not None:
            stop_pid(candidate_pid)


def test_force_stop_leaves_a_waiting_launcher_alive_when_stopping_real_eba4888(paths, tmp_path, lab_dir):
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from paths import Paths

    source = Path(__file__).resolve().parents[3]
    archive = subprocess.check_output(
        ["git", "-C", str(lab_dir.parents[1]), "archive", "eba4888", "agents/zero/src"],
        timeout=10,
    )
    with tarfile.open(fileobj=io.BytesIO(archive)) as tree:
        tree.extractall(tmp_path, filter="data")
    legacy_script = tmp_path / "agents/zero/src/server/main.py"
    cli = [sys.executable, "-I", str(source / "apps/cli/main.py"), "server"]
    entered = threading.Event()
    release = threading.Event()

    class HeldModel(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            entered.set()
            assert release.wait(20)
            chunk = {"choices": [{"delta": {"content": "Finished."}, "finish_reason": "stop"}]}
            payload = (f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n").encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    with HTTPServer(("127.0.0.1", 0), HeldModel) as model:
        model_thread = threading.Thread(target=model.serve_forever, daemon=True)
        model_thread.start()
        try:
            with TemporaryDirectory(prefix="zero-eba4888-", dir="/tmp") as folder:
                historical = Paths(Path(folder))
                paths.run.mkdir()
                # Share the real listener and legacy lock. Give each executable
                # its own state because their database schemas differ.
                historical.run.symlink_to(paths.run, target_is_directory=True)
                (historical.home / "models.toml").write_text(
                    '[ollama]\napi = "chat_completions"\n'
                    f'url = "http://127.0.0.1:{model.server_port}/v1"\n'
                    'context_window = 65536\n'
                )
                legacy = subprocess.Popen(
                    [sys.executable, "-IB", str(legacy_script), "--model", "ollama/scripted"],
                    env={**os.environ, "ZERO_HOME": str(historical.home)},
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                )
                waiting = force = None
                try:
                    def legacy_hello():
                        try:
                            return request(paths.socket, {"message": "server/hello", "protocol": version.PROTOCOL})
                        except NotRunning:
                            return None

                    assert wait_for(legacy_hello)["pid"] == legacy.pid
                    queued = request(paths.socket, {
                        "message": "session/submit", "protocol": version.PROTOCOL, "id": "hold-old",
                        "text": "Wait in a real turn.", "mode": "readOnly",
                        "workspace": str(tmp_path), "source": "cli",
                    })
                    assert queued["ok"], queued
                    assert entered.wait(5)
                    assert legacy_hello()["busy_with"]["turns"]
                    waiting = subprocess.Popen([*cli, "run"], stdout=subprocess.PIPE,
                                               stderr=subprocess.STDOUT, text=True)
                    wait_for(lambda: home_lock.active_slots(paths.home) == {home_lock.SERVER})
                    assert waiting.poll() is None and legacy.poll() is None
                    assert process_identity.discover_role_holders(paths.home) == ([], 0, set())
                    assert home_lock.pid_holds_legacy_flock_write(legacy.pid, paths.lock)

                    force = subprocess.Popen([*cli, "stop", "--force"], stdout=subprocess.PIPE,
                                             stderr=subprocess.PIPE, text=True)
                    wait_for(lambda: not paths.socket.exists())
                    release.set()
                    out, err = force.communicate(timeout=12)
                    assert force.returncode == 0, err
                    assert f"Stopped ZERO's server (pid {legacy.pid})." in out
                    assert legacy.wait(5) == 0
                    assert waiting.poll() is None

                    reply = wait_for(lambda: launcher.hello(paths))
                    assert reply["protocol"] == version.PROTOCOL
                    server_pid = reply["pid"]
                    assert server_pid != legacy.pid
                    assert process_identity.discover_role_holders(paths.home) == (
                        [("server", server_pid), ("supervisor", waiting.pid)], 0, set(),
                    )
                    assert request(paths.socket, {
                        "message": "session/list", "protocol": version.PROTOCOL,
                    })["ok"]
                finally:
                    release.set()
                    for process in (force, waiting, legacy):
                        if process is not None:
                            if process.poll() is None:
                                process.terminate()
                            try:
                                process.communicate(timeout=5)
                            except subprocess.TimeoutExpired:
                                process.kill()
                                process.communicate(timeout=5)
        finally:
            release.set()
            model.shutdown()
            model_thread.join(3)


def test_force_stop_ignores_pid_text_and_maintenance(paths, monkeypatch, capsys):
    from apps.cli import main as cli

    signals = []
    monkeypatch.setattr(signal, "pidfd_send_signal", lambda *args: signals.append(args))
    paths.make()
    for pid in (os.getpid(), 2**31 - 1):
        paths.lock.write_text(f"{pid}\n")
        with paths.lock.open("rb"):
            assert cli.kill_server(paths, grace=0) == 0
        assert "isn't running" in capsys.readouterr().out
    assert cli.kill_server(paths, grace=0) == 0

    with home_lock.acquire_maintenance_lock(paths):
        assert cli.kill_server(paths, grace=0) == 0
        assert "isn't running" in capsys.readouterr().out
    with paths.lock.open("rb") as legacy:
        fcntl.flock(legacy, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert cli.kill_server(paths, grace=0) == 1
        assert "legacy server lock has no verified listener" in capsys.readouterr().err
    assert signals == []


def test_force_stop_refuses_unverified_server_sockets(paths, monkeypatch, capsys):
    from apps.cli import main as cli

    signals = []
    monkeypatch.setattr(signal, "pidfd_send_signal", lambda *args: signals.append(args))
    paths.make()
    with home_lock.acquire_server_lock(paths, wait_seconds=0):
        assert cli.kill_server(paths, grace=0) == 1
        assert "server admission has no verified server or supervisor" in capsys.readouterr().err
        with process_identity.bind_role(paths.home, "supervisor"):
            assert cli.kill_server(paths, grace=0) == 0
            assert "isn't running" in capsys.readouterr().out
    with process_identity.bind_role(paths.home, "server"):
        assert cli.kill_server(paths, grace=0) == 1
        assert "server role could not be verified" in capsys.readouterr().err
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as forged:
        name = (
            f"\0zero:{os.getuid()}:{home_lock.home_id(paths.home)}:"
            "server:2147483647:0123456789abcdef"
        )
        forged.bind(name.encode("ascii"))
        assert process_identity.discover_role_holders(paths.home, ("server",)) == (
            [], 1, {2147483647},
        )
        assert cli.kill_server(paths, grace=0) == 1
        assert "server role could not be verified" in capsys.readouterr().err
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(str(paths.socket))
        listener.listen()
        assert cli.kill_server(paths, grace=0) == 1
        assert "server socket has no verified lock holder" in capsys.readouterr().err
    assert signals == []


def test_force_stop_confirms_exit_of_a_frozen_current_server(paths):
    from apps.cli import main as cli

    server = subprocess.Popen(
        [*launcher.SERVER_PYTHON, str(launcher.SERVER_SCRIPT)],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    )
    try:
        assert wait_for(lambda: launcher.hello(paths))["pid"] == server.pid
        os.kill(server.pid, signal.SIGSTOP)
        wait_for(lambda: process_identity.process_state(server.pid) == "T")
        assert cli.kill_server(paths, grace=0.1) == 0
        assert server.wait(2) == -signal.SIGKILL
        assert home_lock.active_slots(paths.home) == set()
    finally:
        if server.poll() is None:
            server.kill()
            server.communicate(timeout=5)


@pytest.mark.skipif(sys.platform != "linux", reason="the foreground supervisor is Linux-only")
def test_foreground_server_run_keeps_its_relative_home(paths, tmp_path, monkeypatch):
    from paths import Paths

    with TemporaryDirectory(prefix="zero-relative-run-", dir="/tmp") as runtime:
        monkeypatch.setenv("XDG_RUNTIME_DIR", runtime)
        home = Paths(tmp_path / "fresh")
        cli = [sys.executable, "-IB", str(SERVE_SCRIPTED.parents[2] / "apps/cli/main.py"), "server"]
        env = {**os.environ, "ZERO_HOME": "fresh"}
        env.pop(process_identity.UNIT_ENV, None)
        env.pop(process_identity.SUBREAPER_ENV, None)
        server = subprocess.Popen(
            [*cli, "run"], cwd=tmp_path, env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        try:
            assert wait_for(lambda: launcher.hello(home) or server.poll() is not None)
            assert server.poll() is None, server.stdout.read()
            reply = request(home.socket, {"message": "server/hello", "protocol": version.PROTOCOL})
            assert reply["ok"]
            stopped = subprocess.run(
                [*cli, "stop", "--force"], cwd=tmp_path, env=env,
                capture_output=True, text=True, timeout=10,
            )
            assert stopped.returncode == 0, stopped.stderr
            assert f"Stopped ZERO's server (pid {reply['pid']})." in stopped.stdout
            assert server.wait(5) == 0
            assert not (home.state / "fresh").exists()
        finally:
            if server.poll() is None:
                server.terminate()
            server.communicate(timeout=10)


@pytest.mark.skipif(sys.platform != "linux", reason="subreaper provenance is Linux-only")
@pytest.mark.parametrize("launch_mode", ["detached", "foreground"])
def test_asleep_door_refuses_command_during_child_drain_after_supervisor_loss(
    paths, tmp_path, launch_mode
):
    import http.client
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from apps.http_door.door import Door
    from apps.http_door.guard import sign_in_code
    from test_http_door import read_events

    paths.make()
    paths.app_token.write_text("drain-token\n")
    paths.lock.write_text("stale PID\n")
    door = Door(paths, 0, idle_seconds=60, ensure=lambda: None)
    door_thread = threading.Thread(target=door.serve, daemon=True)
    door_thread.start()

    source = Path(__file__).resolve().parents[3]
    cli_script = source / "apps" / "cli" / "main.py"
    started_file = tmp_path / "drain-cmd-started.json"
    release_file = tmp_path / "drain-cmd-release"
    probe_log = tmp_path / "drain-cmd-probes.jsonl"
    cmd_script = tmp_path / "drain_probe.py"
    cmd_script.write_text(
        "import http.client, json, os, sys, time\n"
        "from pathlib import Path\n"
        "sock_path = Path(sys.argv[1])\n"
        "door_port = int(sys.argv[2])\n"
        "token = sys.argv[3]\n"
        "started_file = Path(sys.argv[4])\n"
        "release_file = Path(sys.argv[5])\n"
        "probe_log = Path(sys.argv[6])\n"
        "if os.fork():\n"
        "    os._exit(0)\n"
        "os.setsid()\n"
        "if os.fork():\n"
        "    os._exit(0)\n"
        "devnull = os.open(os.devnull, os.O_RDWR)\n"
        "for fd in (0, 1, 2):\n"
        "    os.dup2(devnull, fd)\n"
        "os.close(devnull)\n"
        "pending = started_file.with_suffix('.tmp')\n"
        "pending.write_text(json.dumps({'pid': os.getpid()}))\n"
        "pending.rename(started_file)\n"
        "deadline = time.monotonic() + 20\n"
        "while not release_file.exists() and time.monotonic() < deadline:\n"
        "    draining = (probe_log.parent / 'draining').exists()\n"
        "    sock_present = sock_path.exists()\n"
        "    status = None\n"
        "    ctype = None\n"
        "    try:\n"
        "        conn = http.client.HTTPConnection('127.0.0.1', door_port, timeout=2)\n"
        "        conn.request('GET', '/api/events', headers={\n"
        "            'Host': f'127.0.0.1:{door_port}',\n"
        "            'Authorization': f'Bearer {token}',\n"
        "        })\n"
        "        resp = conn.getresponse()\n"
        "        status = resp.status\n"
        "        ctype = resp.getheader('Content-Type')\n"
        "        resp.close()\n"
        "        conn.close()\n"
        "    except Exception as exc:\n"
        "        status = str(exc)\n"
        "    with open(probe_log, 'a', encoding='utf-8') as fh:\n"
        "        fh.write(json.dumps({'sock_present': sock_present, 'draining': draining,\n"
        "                             'status': status, 'ctype': ctype}) + '\\n')\n"
        "    time.sleep(0.05)\n"
    )
    command_to_run = (
        f"{sys.executable} -I {cmd_script} {paths.socket} {door.port} "
        f"drain-token {started_file} {release_file} {probe_log}; "
        f"while [ ! -e {release_file} ]; do sleep 0.1; done"
    )

    model_calls = []

    class FakeModelHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_GET(self):
            payload = json.dumps({"data": [{"id": "scripted"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            if length:
                self.rfile.read(length)
            if not self.path.endswith("/chat/completions"):
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            step = len(model_calls)
            model_calls.append(step)
            if step == 0:
                chunks = [
                    {
                        "choices": [{
                            "delta": {
                                "role": "assistant",
                                "tool_calls": [{
                                    "index": 0,
                                    "id": "call-drain-1",
                                    "type": "function",
                                    "function": {
                                        "name": "run_command",
                                        "arguments": json.dumps({"command": command_to_run}),
                                    },
                                }],
                            },
                            "finish_reason": None,
                        }],
                    },
                    {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
                ]
            else:
                chunks = [
                    {"choices": [{"delta": {"role": "assistant", "content": "done"}, "finish_reason": None}]},
                    {"choices": [{"delta": {}, "finish_reason": "stop"}]},
                ]
            body = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks) + "data: [DONE]\n\n"
            encoded = body.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

    fake_model = HTTPServer(("127.0.0.1", 0), FakeModelHandler)
    model_port = fake_model.server_address[1]
    model_thread = threading.Thread(target=fake_model.serve_forever, daemon=True)
    model_thread.start()
    (paths.home / "models.toml").write_text(
        "[ollama]\n"
        'api = "chat_completions"\n'
        f'url = "http://127.0.0.1:{model_port}/v1"\n'
        "context_window = 65536\n"
    )

    fg_proc = None
    server_pid = None
    cmd_pid = None
    replacement_pid = None
    try:
        if launch_mode == "detached":
            reply = launcher.ensure_server(
                paths, command=scripted_server_command(tmp_path, [
                    {"tools": [("run_command", {"command": command_to_run})]},
                    {"content": "done"},
                ]),
                systemd=False, report=lambda _line: None,
            )
            server_pid = reply["pid"]
        else:
            env = {**os.environ, "ZERO_HOME": str(paths.home)}
            env.pop("ZERO_SERVER_UNIT", None)
            env.pop("ZERO_SERVER_SUBREAPER_PID", None)
            fg_proc = subprocess.Popen(
                [sys.executable, "-I", str(cli_script), "server", "--model", "ollama/scripted"],
                env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            )
            reply = wait_for(lambda: launcher.hello(paths, timeout=0.5), timeout=10)
            server_pid = reply["pid"]

        reaper_pid = int(Path(f"/proc/{server_pid}/stat").read_text().rpartition(")")[2].split()[1])
        assert reaper_pid > 1

        ack = request(paths.socket, {
            "message": "session/submit", "protocol": version.PROTOCOL,
            "id": f"drain-turn-{launch_mode}",
            "text": "run drain probe", "mode": "full", "network": "on",
            "workspace": str(tmp_path), "source": "cli",
        })
        assert ack["ok"], ack
        wait_for(started_file.exists, timeout=10)
        cmd_pid = json.loads(started_file.read_text())["pid"]

        # The helper is already orphaned under the serving child when the
        # supervisor dies. Admission and role evidence must remain with the child.
        wait_for(lambda: process_identity.process_parent(cmd_pid) == server_pid)
        os.kill(reaper_pid, signal.SIGKILL)
        if fg_proc is not None:
            assert fg_proc.wait(timeout=5) == -signal.SIGKILL
        else:
            try:
                os.waitpid(reaper_pid, 0)
            except ChildProcessError:
                pass
        wait_for(lambda: not Path(f"/proc/{reaper_pid}").exists(), timeout=5)
        assert Path(f"/proc/{server_pid}").exists()

        # Begin graceful shutdown: zero.sock is unlinked while the turn drains.
        os.kill(server_pid, signal.SIGTERM)
        wait_for(lambda: not paths.socket.exists(), timeout=5)
        assert Path(f"/proc/{server_pid}").exists()
        assert process_identity.process_parent(cmd_pid) == server_pid
        assert home_lock.active_slots(paths.home) == {home_lock.SERVER}
        paths.lock.write_text(f"{os.getpid()}\n")
        paths.lock.write_bytes(b"")
        paths.lock.unlink()

        # Only the host can observe the unlink. A covered socket is absent from the start.
        (tmp_path / "draining").touch()

        def drain_samples():
            if not probe_log.exists():
                return []
            return [
                json.loads(line) for line in probe_log.read_text().splitlines()
                if line.strip() and json.loads(line)["draining"]
            ]

        wait_for(lambda: len(drain_samples()) >= 2, timeout=5)
        for sample in drain_samples():
            assert sample["sock_present"] is False, sample
            assert sample["status"] == 403, sample
            assert sample["ctype"] == "application/json", sample

        # Pair an independent browser and keep its stream open across replacement.
        conn = http.client.HTTPConnection("127.0.0.1", door.port, timeout=6)
        try:
            conn.request("GET", "/?sign_in=" + sign_in_code("drain-token"))
            paired = conn.getresponse()
            assert paired.status == 303
            cookie = paired.getheader("Set-Cookie").split(";", 1)[0]
            paired.read()
            conn.request("GET", "/api/events", headers={"Cookie": cookie})
            resp = conn.getresponse()
            assert resp.status == 200
            assert resp.getheader("Content-Type") == "text/event-stream"
            assert read_events(resp, lambda kind, _: kind == "asleep") == [
                ("asleep", {"why": "no server"}),
            ]
            force_stop = subprocess.run(
                [sys.executable, "-I", str(cli_script), "server", "stop", "--force"],
                capture_output=True, text=True, timeout=16,
            )
            assert force_stop.returncode == 0, force_stop.stderr
            assert f"(pid {server_pid})" in force_stop.stdout
            assert process_identity.process_state(server_pid) in (None, "Z")
            assert process_identity.process_state(cmd_pid) is None
            replacement_pid = launcher.ensure_server(
                paths, command=scripted_server_command(tmp_path, []), systemd=False,
                report=lambda _line: None,
            )["pid"]
            assert replacement_pid != server_pid
            changes = read_events(resp, lambda kind, _: kind == "list")
            assert [kind for kind, _ in changes] == ["awake", "list"]
        finally:
            conn.close()
    finally:
        release_file.write_text("go")
        if cmd_pid is not None:
            try:
                os.kill(cmd_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        for pid in (replacement_pid, server_pid):
            if pid is not None and process_identity.process_state(pid) not in (None, "Z"):
                stop_pid(pid)
        if fg_proc is not None and fg_proc.poll() is None:
            fg_proc.kill()
            fg_proc.wait(3)
        fake_model.shutdown()
        fake_model.server_close()
        model_thread.join(3)
        door.stop()
        door_thread.join(3)


def test_a_socket_left_by_a_kill_9_does_not_stop_the_next_start(paths, tmp_path):
    command = scripted_server_command(tmp_path, [])
    first = launcher.ensure_server(paths, command=command, systemd=False,
                              report=lambda text: None)["pid"]
    os.kill(first, signal.SIGKILL)
    wait_for(lambda: gone(first))
    assert paths.socket.exists()
    second = launcher.ensure_server(paths, command=command, systemd=False,
                               report=lambda text: None)["pid"]
    try:
        assert second != first
        assert request(paths.socket, {
            "message": "server/hello", "protocol": version.PROTOCOL,
        })["pid"] == second
    finally:
        stop_pid(second)


def test_a_new_server_waits_for_the_old_ones_lock(paths):
    paths.make()
    old = open(paths.lock, "a+")
    fcntl.flock(old, fcntl.LOCK_EX)
    zero = Server(build_runtime(paths, model="scripted"), paths, lock_wait=5)
    ready = threading.Event()
    thread = threading.Thread(target=zero.serve, kwargs={"ready": ready})
    thread.start()
    try:
        assert not ready.wait(0.5)
        # The old server exits and lets go
        old.close()
        assert ready.wait(5)
    finally:
        zero.stop()
        thread.join(15)


def test_a_server_that_never_answers_is_reported_and_never_replaced(paths):
    paths.make()
    paths.lock.write_text("4242")
    silent = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    silent.bind(str(paths.socket))
    silent.listen()

    def forbidden(*args, **kwargs):
        raise AssertionError("a second server was started")

    try:
        with pytest.raises(launcher.Hung, match=f"pid {os.getpid()}.*--force"):
            launcher.ensure_server(paths, popen=forbidden, systemd=False, seconds=0.5)
    finally:
        silent.close()


def test_a_newer_build_replaces_an_idle_server_and_not_a_busy_one(
    paths, monkeypatch
):
    started = []

    def spawn(argv, **options):
        zero = Server(build_runtime(paths, model="scripted"), paths)
        started.append(zero)
        threading.Thread(target=zero.serve, daemon=True).start()

    reports = []
    report = reports.append
    launcher.ensure_server(paths, popen=spawn, systemd=False, report=report)
    first = started[0]
    sid = send(first.runtime, "q", workspace="/")["session"]
    watch = Watch(paths.socket, sid)
    # Busy: it stays, and says it runs older code
    monkeypatch.setattr(version, "build_hash", lambda: "newer")
    busy_with = first.runtime.busy_with
    monkeypatch.setattr(first.runtime, "busy_with", lambda: {"turns": [sid]})
    kept = []
    reply = launcher.ensure_server(paths, popen=spawn, systemd=False, report=report,
                                   kept_older=lambda: kept.append(True))
    assert reply["pid"] == os.getpid() and len(started) == 1
    assert reports[-1] == launcher.KEPT_OLDER
    # The full screen learns it as data, not from the words
    assert kept == [True]
    # Idle: it goes, its watches told to follow again, and a fresh one starts
    monkeypatch.setattr(first.runtime, "busy_with", busy_with)
    assert first.runtime.wait(10)
    assert not first.runtime.busy_with()
    launcher.ensure_server(paths, popen=spawn, systemd=False, report=report)
    try:
        assert len(started) == 2
        assert "restarting it" in " ".join(reports)
        assert list(watch) == [] or watch.bye == "restart"
        assert watch.bye == "restart"
    finally:
        watch.close()
        for zero in started:
            zero.stop()


@pytest.mark.parametrize("protocol", (2, 3, 5, 8, 12, 13))
@pytest.mark.parametrize("busy", [False, True])
def test_old_server_is_never_restarted_or_sent_a_legacy_command(paths, monkeypatch, protocol, busy):
    sent = []

    def refuse(socket_path, request, timeout):
        sent.append(request)
        return {"ok": False, "protocol": protocol, "error": "unsupported protocol"}

    monkeypatch.setattr(launcher, "request", refuse)
    with pytest.raises(launcher.ProtocolError, match="unsupported protocol"):
        launcher.hello(paths)
    reply = {"protocol": protocol, "busy_with": {"turns": ["s"]} if busy else {}}
    with pytest.raises(launcher.ProtocolError, match="matching ZERO"):
        launcher.server_is_current(paths, reply, lambda _: None, 1)
    with pytest.raises(launcher.ProtocolError, match="matching ZERO"):
        launcher.shutdown(paths, protocol=protocol)
    assert sent == [{"message": "server/hello", "protocol": version.PROTOCOL}]


def test_retired_host_file_cannot_block_current_server_admission(paths):
    paths.make()
    retired = paths.run / "host.lock"
    retired.write_text("4242")
    with retired.open() as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        zero = Server(build_runtime(paths, model="scripted"), paths, lock_wait=0)
        with zero.take_lock():
            with pytest.raises(AlreadyRunning, match="already running"):
                zero.take_lock()
    assert retired.read_text() == "4242"


def test_connection_checks_the_server_once_then_only_when_it_is_gone(paths):
    calls = []
    connection = Connection(paths, ensure=lambda: calls.append(True))
    with pytest.raises(NotRunning):
        connection.call({"message": "server/hello"})
    assert calls == [True, True]


# ------------------------------------------------------------ jobs at boot


def test_a_lost_jobs_group_is_killed_at_boot_only_if_its_pid_is_still_it():
    proc = subprocess.Popen(["sleep", "60"], start_new_session=True)
    try:
        row = {"pid": proc.pid, "pid_start": pid_start(proc.pid)}
        # The pid now belongs to another process: left alone
        assert not kill_leftover({**row, "pid_start": "1"})
        assert proc.poll() is None
        assert not kill_leftover({**row, "pid_start": None})
        assert kill_leftover(row)
        assert proc.wait(timeout=5) == -signal.SIGKILL
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_a_job_row_keeps_its_pids_start_time(paths, tmp_path):
    (tmp_path / "workspace").mkdir()
    models = {"q": ScriptedModel([bg("sleep 30"), {"content": "started"}])}
    runtime = scripted_runtime(paths, models, tick=0.05)
    send(runtime, "q", workspace=str(tmp_path / "workspace"))
    runtime.start()
    assert runtime.wait(timeout=10)
    [job] = runtime.services["jobs"].running_jobs()
    assert job["pid_start"] == pid_start(job["pid"]) is not None
    runtime.stop(timeout=5)


# ------------------------------------------------------------ systemd


def login_run(argv, **options):
    """systemctl and systemd-run reach the user's systemd through the login
    session's runtime folder, whatever folder the test gives ZERO."""
    return subprocess.run(argv, env={**os.environ, "XDG_RUNTIME_DIR": LOGIN_RUN},
                          **options)


def systemd_ready():
    if not LOGIN_RUN or not shutil.which("systemd-run"):
        return False
    return launcher.services.available(login_run)


def cgroup_processes(unit, name):
    """Pids of processes called `name` in the unit's cgroup."""
    found = []
    for path in Path("/proc").glob("[0-9]*"):
        try:
            if (path / "comm").read_text().strip() != name:
                continue
            if f"/{unit}.service" in (path / "cgroup").read_text():
                found.append(int(path.name))
        except OSError:
            continue
    return found


@pytest.mark.skipif(not systemd_ready(), reason="no user systemd to start a unit")
def test_under_systemd_a_kill_9_takes_the_servers_jobs_and_the_next_start_resumes(
    paths, tmp_path
):
    unit = f"zero-test-{secrets.token_hex(4)}"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    marker = workspace / "started"
    # full: bare, so the escaped child is only the cgroup's to kill
    command = scripted_server_command(tmp_path, [{"tools": [["run_command", {
        "command": "setsid sleep 301 >/dev/null 2>&1 </dev/null & "
                   "printf ready > started; sleep 300",
    }]]}])
    options = {"unit": unit, "systemd": True, "run": login_run,
               "report": lambda text: None}
    try:
        first = launcher.ensure_server(paths, command=command, **options)["pid"]
        main = login_run(["systemctl", "--user", "show", "-p", "MainPID",
                          "--value", unit], capture_output=True, text=True)
        assert int(main.stdout) == first
        ack = request(paths.socket, {
            "message": "session/send", "protocol": version.PROTOCOL,
            "id": "m-1", "text": "go",
            "workspace": str(workspace),
            "mode": "full", "source": "cli",
        })
        assert ack["ok"]
        wait_for(marker.exists)
        escaped = wait_for(lambda: cgroup_processes(unit, "sleep"))
        assert len(escaped) == 2
        os.kill(first, signal.SIGKILL)
        wait_for(lambda: not cgroup_processes(unit, "sleep"), timeout=15)
        assert all(pid_start(pid) is None for pid in escaped)
        # The socket stays behind; the next start takes over and resumes
        scripted_server_command(tmp_path, [{"content": "resumed"}])
        second = launcher.ensure_server(paths, command=command, **options)["pid"]
        assert second != first
        sid = ack["session"]
        log = Log(paths.sessions / f"{sid}.jsonl")
        wait_for(lambda: entries.has(log.records()[-1].entry, "turn_end"))
        assert log.records()[-1].entry.get("answer") == "resumed"
        assert any(entries.has(r.entry, "note") and r.entry.get("kind") == "restarted"
                   for r in log.records())
    finally:
        login_run(["systemctl", "--user", "stop", unit], capture_output=True)
        login_run(["systemctl", "--user", "reset-failed", unit],
                  capture_output=True)
        listed = login_run(["systemctl", "--user", "list-units", "--all",
                            "--no-legend", f"{unit}*"],
                           capture_output=True, text=True)
        assert unit not in listed.stdout


# ------------------------------------------------------------ zero server


def test_busy_reads_as_a_sentence():
    assert launcher.busy_text({}) == "nothing is running"
    assert launcher.busy_text({"turns": ["a"]}) == "1 turn is running"
    assert launcher.busy_text({"turns": ["a", "b"], "jobs": ["j"]}) == (
        "2 turns and 1 job are running"
    )
    busy = {"turns": ["a"], "queued": ["b"], "jobs": ["j", "k"]}
    assert launcher.busy_text(busy) == (
        "1 turn, 1 queued message and 2 jobs are running"
    )
    assert launcher.busy_text({"dictation": ["active-1"]}) == (
        "1 dictation is running"
    )
    assert launcher.busy_text({"speech": ["s1", "s2"]}) == (
        "2 speech requests are running"
    )
    assert launcher.busy_text({
        "turns": ["a"],
        "dictation": ["active-1"],
        "speech": ["s1"],
    }) == "1 turn, 1 dictation and 1 speech request are running"


def test_zero_server_status_and_stop_ask_first_while_anything_runs(
    paths, tmp_path, capsys
):
    from apps.cli import main as zero

    assert zero.server_status(paths) == 1
    assert "isn't running" in capsys.readouterr().out
    model = Held([{"content": "done"}])
    runtime = scripted_runtime(paths, {"slow": model})
    thread = serving(Server(runtime, paths))
    send(runtime, "slow", workspace=str(tmp_path))
    try:
        assert model.entered.wait(5)
        assert zero.server_status(paths) == 0
        out = capsys.readouterr().out
        assert f"pid {os.getpid()}" in out and "1 turn is running" in out
        asked = []
        no = lambda question: asked.append(question) or False
        assert zero.server_stop(paths, confirm=no) == 1
        assert asked == ["1 turn is running: stop them? [y/N] "]
        assert thread.is_alive()
        model.release.set()
        assert zero.server_stop(paths, confirm=lambda question: True) == 0
        assert "Stopped ZERO's server" in capsys.readouterr().out
    finally:
        model.release.set()
        thread.join(20)
    assert not thread.is_alive()


def test_a_server_starts_under_its_homes_own_unit(paths, monkeypatch):
    import client.launcher as launcher

    started = []
    monkeypatch.setattr(launcher, "probe", lambda paths, seconds: None)
    monkeypatch.setattr(
        launcher, "start",
        lambda paths, unit, *rest: started.append(unit) or {"pid": 1},
    )
    launcher.ensure_server(paths, systemd=True)
    assert started == [paths.unit]
    # A test's home is never the usual one
    assert paths.unit.startswith("zero-server-")
