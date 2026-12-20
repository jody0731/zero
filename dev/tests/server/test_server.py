"""The server and the `zero` command, with no unit.

In-process tests run the server in a thread with scripted sessions; one test
starts the real command as a process (no model needed: it sends no message).
"""

import fcntl
import json
import os
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from operating_system import home_lock
from apps.cli import main as zero
from client.connection import Connection, request
from core import entries
from helpers import Reader
import assembly
from server.main import build_runtime
from protocol import version
from paths import Paths
from server.server import AlreadyRunning, Server
from dev.evalkit.scripted import ScriptedModel

HERE = Path(__file__).resolve().parents[3]


@pytest.fixture
def server(paths, tmp_path):
    """A running server; add scripted models by title to server.models."""
    models = {}

    def session(sid, info, log=None, ask=None):
        return assembly.server_session(
            paths,
            sid,
            info,
            log=log, ask=ask,
            client=models[info["title"]],
            instructions=None,
            workspace=tmp_path / "workspace",
            workspace_writes=True,
        )

    runtime = build_runtime(paths, session, model="scripted")
    svc = Server(runtime, paths)
    svc.models = models
    ready = threading.Event()
    thread = threading.Thread(target=svc.serve, kwargs={"ready": ready})
    thread.start()
    assert ready.wait(10)
    yield svc
    svc.stop()
    thread.join(15)
    assert not thread.is_alive()


def send(text, **fields):
    message = {"message": "session/send", "protocol": version.PROTOCOL,
               "id": f"m-{time.monotonic_ns()}",
               "text": text, "source": "cli"}
    return request(Paths().socket, {**message, **fields})


def raw(paths, data):
    """Send raw bytes, return the reply line."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(10)
        s.connect(str(paths.socket))
        s.sendall(data)
        s.shutdown(socket.SHUT_WR)
        return json.loads(s.makefile().readline())


def test_a_message_over_the_socket_is_answered(server, paths):
    server.models["How much free RAM?"] = ScriptedModel([{"content": "12 GB free"}])
    reply = send("How much free RAM?")
    assert reply["ok"] and reply["admitted"]
    assert server.runtime.wait(timeout=10)
    text = zero.show(Connection(paths), reply["session"])
    assert "you  How much free RAM?" in text
    assert "ZERO  12 GB free" in text


def test_hello_names_the_process_its_versions_and_what_keeps_it_busy(
    server, paths
):
    reply = request(paths.socket,
                    {"message": "server/hello", "protocol": version.PROTOCOL})
    assert reply["ok"] and reply["pid"] == os.getpid()
    assert reply["protocol"] == reply["server_protocol"] == version.PROTOCOL
    assert reply["version"] == version.release() != ""
    assert reply["build"] == version.build_hash()
    assert reply["busy_with"] == {} and reply["started_at"] <= time.time()
    from components.permissions.modes import MODES
    assert [m["name"] for m in reply["modes"]] == list(MODES)


def test_hello_answers_in_the_clients_protocol_from_the_oldest_it_reads(
    server, paths
):
    # Unversioned requests and older protocols are refused
    supported = f"protocols {version.OLDEST} to {version.PROTOCOL}"
    for asked in ({"protocol": 7}, {"protocol": 4}, {}):
        refused = request(paths.socket, {"message": "server/hello", **asked})
        assert not refused["ok"] and supported in refused["error"]
    # A newer client gets the server's own protocol, and reads what it knows
    newer = request(paths.socket, {"message": "server/hello", "protocol": version.PROTOCOL + 1})
    assert newer["ok"]
    assert newer["protocol"] == newer["server_protocol"] == version.PROTOCOL
    older = request(paths.socket, {"message": "server/hello", "protocol": 3})
    assert not older["ok"] and supported in older["error"]


def test_only_the_user_can_reach_the_socket(server, paths):
    assert stat.S_IMODE(paths.socket.stat().st_mode) == 0o600
    assert stat.S_IMODE(paths.run.stat().st_mode) == 0o700
    assert stat.S_IMODE(paths.state.stat().st_mode) == 0o700
    assert stat.S_IMODE(paths.home.stat().st_mode) == 0o700


def test_every_message_of_the_protocol_is_served_by_the_kernel_or_a_part(
    server
):
    from server.server import SERVED
    from protocol import messages

    served = [
        *SERVED,
        *server.runtime.messages,
        *server.runtime.streaming_messages,
    ]
    assert sorted(served) == sorted(set(served)) == sorted(messages.MESSAGES)


def test_an_unknown_message_lists_only_what_this_server_serves(paths):
    # A server without the services (a worker ZERO with no jobs) doesn't offer theirs
    from components.permissions.modes import MODES
    from server.runtime import Runtime

    runtime = Runtime(paths, None, tuple(MODES))
    reply = Server(runtime, paths).answer({
        "message": "job/list", "protocol": version.PROTOCOL,
    })
    assert not reply["ok"]
    assert reply["error"].startswith("unknown message 'job/list'")
    assert "job/list" not in reply["error"].split("messages: ")[1].split(", ")
    assert "server/stop" in reply["error"]


def test_a_refused_message_gets_its_reason(server):
    reply = send("Hello?", mode="yolo")
    assert not reply["ok"]
    assert "unknown mode" in reply["error"]


@pytest.mark.parametrize(
    "data, error",
    [
        (b"not json\n", "bad request"),
        (b"[1, 2]\n", "JSON object"),
        (b'{"message": "dance", "protocol": 15}\n', "unknown message"),
        (b'{"message": "session/send", "protocol": 15, "text": "no id"}\n', "id"),
        (b'{"message": "session/send", "protocol": 15, "id": "x", "text": 5}\n',
         "text"),
    ],
)
def test_a_bad_request_gets_an_error_and_the_server_goes_on(
    server, paths, data, error
):
    reply = raw(paths, data)
    assert not reply["ok"] and error in reply["error"]
    assert request(paths.socket, {
        "message": "server/hello", "protocol": version.PROTOCOL,
    })["ok"]


def test_a_second_server_is_refused(server, paths):
    with pytest.raises(AlreadyRunning, match="already running"):
        Server(server.runtime, paths, lock_wait=0.2).serve()
    assert home_lock.pid_holds_server_admission(os.getpid(), paths.home)
    assert not paths.lock.exists()
    assert request(paths.socket, {
        "message": "server/hello", "protocol": version.PROTOCOL,
    })["pid"] == os.getpid()


def test_sending_with_the_server_down_says_so(paths):
    with pytest.raises(zero.NotRunning, match="isn't running"):
        request(paths.socket, {
            "message": "server/hello", "protocol": version.PROTOCOL,
        })


def test_zero_p_sends_and_prints_the_answer_once_settled(server, capsys):
    server.models["Free disk?"] = ScriptedModel([{"content": "40 GB"}])
    assert zero.main(["-p", "Free disk?"]) == 0
    assert capsys.readouterr().out.startswith("40 GB")


def test_show_without_an_id_shows_the_newest_session(server, paths):
    server.models["First"] = ScriptedModel([{"content": "one"}])
    server.models["Second"] = ScriptedModel([{"content": "two"}])
    # The newest is the one touched last: the first turn ends before the
    # second is sent, so their order of finishing is the order sent
    first = send("First")["session"]
    assert server.runtime.wait(timeout=10)
    second = send("Second")["session"]
    assert server.runtime.wait(timeout=10)
    connection = Connection(paths)
    newest = zero.show(connection)
    assert "ZERO  two" in newest and "ZERO  one" not in newest
    connection.pin_session(first, True)
    rows = connection.sessions()
    assert [r["id"] for r in rows] == [second, first]
    assert [r["id"] for r in rows if r["pinned"]] == [first]
    assert zero.show(connection) == newest
    connection.reorder_session(first, second, "before")
    assert connection.sessions()[0]["id"] == first
    assert zero.show(connection) == newest


def test_show_takes_the_start_of_an_id(server, paths):
    server.models["Prefix?"] = ScriptedModel([{"content": "yes"}])
    sid = send("Prefix?")["session"]
    assert server.runtime.wait(timeout=10)
    assert "ZERO  yes" in zero.show(Connection(paths), sid[:15])


def test_show_says_how_a_turn_ended_when_there_is_no_answer(server, paths):
    server.models["Breaks"] = ScriptedModel([{"raise": RuntimeError("boom")}])
    sid = send("Breaks")["session"]
    assert server.runtime.wait(timeout=10)
    assert "crashed: RuntimeError: boom" in zero.show(Connection(paths), sid)


def test_show_with_no_sessions(server, paths):
    assert zero.show(Connection(paths)) == "No sessions yet."


def test_server_boot_admits_the_home_once_and_probes_before_serving(paths):
    code = """
import paths
from server import main
seen = []
check = paths.check_home
def track(home):
    seen.append(home)
    return check(home)
def serve(server):
    assert seen == [server.paths.home], seen
    assert main.operating_system._profile is not None
    server.runtime.stop()
    print("admitted")
paths.check_home = track
main.Server.serve = serve
main.run(paths.Paths())
"""
    result = subprocess.run([sys.executable, "-c", code], cwd=HERE, capture_output=True,
                            text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert "admitted" in result.stdout


def test_the_server_runs_as_a_process_and_stops_on_sigterm(paths):
    env = {**os.environ, "PYTHONUNBUFFERED": "1"}
    command = [sys.executable, str(HERE / "apps" / "cli" / "main.py"), "server"]
    proc = subprocess.Popen(
        command, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
    )
    try:
        deadline = time.monotonic() + 15
        while not paths.socket.exists():
            assert proc.poll() is None, proc.stdout.read()
            assert time.monotonic() < deadline, "no socket after 15 s"
            time.sleep(0.1)
        server_pid = request(paths.socket, {
            "message": "server/hello", "protocol": version.PROTOCOL,
        })["pid"]
        if sys.platform == "linux" and not os.environ.get("ZERO_SERVER_UNIT"):
            reaper = int(
                Path(f"/proc/{server_pid}/stat").read_text().rpartition(")")[2].split()[1]
            )
            assert reaper == proc.pid
        else:
            assert server_pid == proc.pid
        second = subprocess.run(
            command, env=env, capture_output=True, text=True, timeout=30
        )
        assert second.returncode == 1
        assert "already running" in second.stderr
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=15) == 0
        assert not paths.socket.exists()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_direct_take_lock_enforces_exclusivity_and_ignores_forged_lock_fd(paths, monkeypatch):
    from server.server import take_lock

    with take_lock(paths, lock_wait=0) as held:
        # An open description of the right directory still needs server admission.
        forged_fd = os.open(paths.home.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            monkeypatch.setenv(home_lock.LOCK_FD_ENV, str(forged_fd))
            with pytest.raises(AlreadyRunning):
                take_lock(paths, lock_wait=0)
            assert home_lock.LOCK_FD_ENV not in os.environ
            assert stat.S_ISDIR(os.fstat(forged_fd).st_mode)
        finally:
            os.close(forged_fd)

        inherited = os.dup(held.inheritable_fd)
        os.set_inheritable(inherited, True)
        monkeypatch.setenv(home_lock.LOCK_FD_ENV, str(inherited))
        with take_lock(paths, lock_wait=0) as adopted:
            assert adopted.inheritable_fd == inherited
            assert not os.get_inheritable(inherited)
            assert home_lock.pid_holds_server_admission(os.getpid(), paths.home)
        assert home_lock.active_slots(paths.home) == {home_lock.SERVER}
    assert home_lock.active_slots(paths.home) == set()
    assert not paths.run.exists()
    with take_lock(paths, lock_wait=0):
        assert home_lock.active_slots(paths.home) == {home_lock.SERVER}


def test_home_admission_uses_canonical_parent_and_keeps_starting_independent(tmp_path, monkeypatch):
    # Zero-wait admission includes the parent flock. Give these siblings a
    # parent independent of the other workers' short socket directories.
    paths = Paths(tmp_path / "zero")
    paths.home.mkdir(mode=0o700)
    alias = tmp_path / "alias"
    alias.symlink_to(paths.home, target_is_directory=True)
    sibling = Paths(paths.home.with_name(f"{paths.home.name}-sibling"))
    xdg = [tmp_path / name for name in ("first", "second")]
    for directory in xdg:
        directory.mkdir(mode=0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(xdg[0]))
    assert home_lock.home_id(alias) == home_lock.home_id(paths.home)
    assert home_lock.canonical_home(alias) == paths.home
    with pytest.raises(ValueError):
        home_lock.canonical_home("/")

    with (home_lock.acquire_maintenance_lock(paths),
          home_lock.acquire_start_lock(paths, wait_seconds=0),
          home_lock.acquire_door_start_lock(paths, wait_seconds=0),
          home_lock.acquire_server_lock(sibling, wait_seconds=0)):
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(xdg[1]))
        assert home_lock.active_slots(alias) == {
            home_lock.MAINTENANCE, home_lock.START, home_lock.DOOR_START,
        }
        assert home_lock.active_slots(sibling.home) == {home_lock.SERVER}
        with pytest.raises(home_lock.HomeLockBusy):
            home_lock.acquire_app_write_lock(alias, wait_seconds=0)
        for acquire in (home_lock.acquire_server_lock, home_lock.acquire_maintenance_lock,
                        home_lock.acquire_start_lock, home_lock.acquire_door_start_lock):
            with pytest.raises(home_lock.HomeLockBusy):
                acquire(paths, wait_seconds=0)
        assert not paths.run.exists() and not sibling.home.exists()

    with (home_lock.acquire_server_lock(paths, wait_seconds=0),
          home_lock.acquire_app_write_lock(alias, wait_seconds=0),
          home_lock.acquire_app_write_lock(paths.home, wait_seconds=0),
          home_lock.acquire_start_lock(paths, wait_seconds=0),
          home_lock.acquire_door_start_lock(paths, wait_seconds=0)):
        assert home_lock.active_slots(alias) == {
            home_lock.SERVER, home_lock.APP_WRITE, home_lock.START, home_lock.DOOR_START,
        }
        with pytest.raises(home_lock.HomeLockBusy):
            home_lock.acquire_maintenance_lock(paths)

    parent = tmp_path / "read-only-parent"
    parent.mkdir(mode=0o700)
    read_only_paths = Paths(parent / "zero")
    parent.chmod(0o500)
    try:
        with home_lock.acquire_maintenance_lock(read_only_paths):
            assert home_lock.active_slots(read_only_paths.home) == {home_lock.MAINTENANCE}
        with home_lock.acquire_server_lock(read_only_paths, wait_seconds=0):
            assert home_lock.active_slots(read_only_paths.home) == {home_lock.SERVER}
        assert not read_only_paths.home.exists()
    finally:
        parent.chmod(0o700)


def test_brief_sibling_registration_does_not_refuse_an_unoccupied_home(tmp_path, monkeypatch):
    paths = Paths(tmp_path / "mine")
    lock = fcntl.flock
    parent = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    lock(parent, fcntl.LOCK_EX)

    def sibling_leaves(fd, how):
        try:
            return lock(fd, how)
        except BlockingIOError:
            lock(parent, fcntl.LOCK_UN)
            raise

    monkeypatch.setattr(fcntl, "flock", sibling_leaves)
    try:
        with home_lock.acquire_maintenance_lock(paths, wait_seconds=0):
            assert home_lock.active_slots(paths.home) == {home_lock.MAINTENANCE}
            with pytest.raises(home_lock.HomeLockBusy):
                home_lock.acquire_server_lock(paths, wait_seconds=0)
    finally:
        os.close(parent)


def test_home_admission_deadline_includes_the_parent_flock(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    paths = Paths(tmp_path / "zero")

    def elapsed_refusal(acquire, wait_seconds):
        started = time.monotonic()
        with pytest.raises(home_lock.HomeLockBusy):
            acquire(paths, wait_seconds=wait_seconds)
        return time.monotonic() - started

    with ThreadPoolExecutor(max_workers=1) as contender:
        fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            maintenance = contender.submit(elapsed_refusal, home_lock.acquire_maintenance_lock, 0)
            assert maintenance.result(timeout=2) < 0.5
            server = contender.submit(elapsed_refusal, home_lock.acquire_server_lock, 0.15)
            assert 0.15 <= server.result(timeout=2) < 1.0
        finally:
            os.close(fd)

    with home_lock.acquire_maintenance_lock(paths):
        assert home_lock.active_slots(paths.home) == {home_lock.MAINTENANCE}
    with home_lock.acquire_server_lock(paths, wait_seconds=0):
        assert home_lock.active_slots(paths.home) == {home_lock.SERVER}
    assert not paths.home.exists()


def test_child_reaper_preserves_a_blocking_popens_status_and_reaps_an_orphan(tmp_path):
    script = """
import asyncio
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, sys.argv[1])
from operating_system.linux.process_identity import ChildReaper, direct_children_of, process_parent, process_state

execute_child = subprocess.Popen._execute_child
reaper = ChildReaper()

async def check_asyncio_child():
    child = await asyncio.create_subprocess_exec(
        sys.executable, "-c", "raise SystemExit(int(input()))",
        stdin=asyncio.subprocess.PIPE,
    )
    # Keep the Popen alive after the asyncio transport releases it.
    popen = child._transport.get_extra_info("subprocess")
    assert child.pid in reaper._tracked
    async with asyncio.timeout(3):
        await child.communicate(b"43\\n")
        while child.pid in reaper._tracked:
            await asyncio.sleep(0.02)
    assert child.returncode == popen.returncode == 43

try:
    marker = Path(sys.argv[2])
    # Keep the background sweep out of this check for synchronous retirement.
    with reaper._lock:
        for executable, expected_error in (
            (marker.with_name("missing-executable"), FileNotFoundError),
            (Path(sys.executable) / "executable", NotADirectoryError),
        ):
            try:
                subprocess.Popen([executable])
            except expected_error:
                pass
            else:
                raise AssertionError(f"{executable} launched")
            assert not reaper._tracked

    tracked = subprocess.Popen(["sleep", "30"])
    statuses = []
    waiter = threading.Thread(target=lambda: statuses.append(tracked.wait()))
    waiter.start()
    launch = subprocess.Popen([sys.executable, "-c", '''
import os
import sys
import time
from pathlib import Path
if os.fork():
    os._exit(42)
with Path(sys.argv[1]).open("w") as marker:
    print(os.getpid(), file=marker)
time.sleep(0.1)
os._exit(0)
''', str(marker)])
    assert launch.wait() == 42
    # Exercise an old Popen still being polled after its PID is reused.
    launch.pid = tracked.pid
    assert launch.poll() == 42 and tracked.pid in reaper._tracked
    deadline = time.monotonic() + 5
    while not marker.exists() or not marker.read_text().strip():
        assert time.monotonic() < deadline
        time.sleep(0.02)
    orphan = int(marker.read_text())
    while process_state(orphan) is not None:
        assert process_parent(orphan) in (os.getpid(), None)
        assert time.monotonic() < deadline
        time.sleep(0.02)
    assert tracked.pid in direct_children_of(os.getpid())
    asyncio.run(check_asyncio_child())
finally:
    reaper.shutdown_cleanup(drained=False)
assert not direct_children_of(os.getpid())
assert subprocess.Popen._execute_child is execute_child
waiter.join(2)
assert not waiter.is_alive()
"""
    result = subprocess.run(
        [sys.executable, "-IB", "-c", script, str(HERE), str(tmp_path / "orphan")],
        capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr


def test_active_fork_defers_only_zombies_it_might_own(tmp_path):
    from operating_system.linux.process_identity import _could_belong_to_active_fork

    parent, tid, zombie, live = 100, 101, 102, 103
    thread = tmp_path / str(parent) / "task" / str(tid)
    thread.mkdir(parents=True)
    (tmp_path / str(live)).mkdir()
    (tmp_path / str(live) / "stat").write_text(f"{live} (child) S {parent}\n")
    (thread / "children").write_text(f"{zombie} {live}\n")
    (thread / "stat").write_text(f"{tid} (launch) D {parent}\n")
    assert not _could_belong_to_active_fork(zombie, (tid,), set(), pid=parent, proc=tmp_path)
    assert _could_belong_to_active_fork(zombie, (tid,), {live}, pid=parent, proc=tmp_path)
    assert _could_belong_to_active_fork(zombie, (tid, tid + 1), set(), pid=parent, proc=tmp_path)
    (thread / "stat").write_text(f"{tid} (launch) R {parent}\n")
    assert _could_belong_to_active_fork(zombie, (tid,), set(), pid=parent, proc=tmp_path)


def run_reaper_script(script, *arguments):
    with subprocess.Popen(
        [sys.executable, "-IB", "-c", script, str(HERE), *map(str, arguments)],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True,
    ) as process:
        try:
            output, _ = process.communicate(timeout=12)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.communicate(timeout=5)
            raise
    assert process.returncode == 0, output


def test_child_reaper_finishes_admitted_forks_before_releasing_server_admission(paths):
    script = """
import os
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

sys.path.insert(0, sys.argv[1])
from operating_system import home_lock
from operating_system import process_identity
from paths import Paths

paths = Paths(sys.argv[2])
settle_seconds = 0.1
process_identity.LAUNCH_SETTLE_SECONDS = settle_seconds
fork_admitted = threading.Event()
allow_fork = threading.Event()
cleanup_started = threading.Event()
spawned_pids = []
native_fork = subprocess._fork_exec
terminate_children = process_identity.terminate_adopted_children

def hold_before_native_fork(*args):
    fork_admitted.set()
    assert allow_fork.wait(5)
    pid = native_fork(*args)
    spawned_pids.append(pid)
    return pid

def observe_cleanup(pid):
    cleanup_started.set()
    terminate_children(pid)

def stop_server():
    with lease:
        reaper.shutdown_cleanup(drained=False)
        assert home_lock.active_slots(paths.home) == {home_lock.SERVER}
        assert process_identity.direct_children_of(os.getpid()) == set()

with (home_lock.acquire_server_lock(paths) as lease, ThreadPoolExecutor(2) as pool,
      patch.object(subprocess, "_fork_exec", hold_before_native_fork),
      patch.object(process_identity, "terminate_adopted_children", observe_cleanup)):
    reaper = process_identity.ChildReaper()
    launch = pool.submit(subprocess.Popen, ["/bin/sleep", "60"])
    assert fork_admitted.wait(3)
    shutdown = pool.submit(stop_server)
    try:
        assert cleanup_started.wait(3)
        try:
            shutdown.result(timeout=3 * settle_seconds)
        except TimeoutError:
            pass
        else:
            raise AssertionError("shutdown returned before the admitted fork ran")
        assert home_lock.active_slots(paths.home) == {home_lock.SERVER}
        assert not spawned_pids
    finally:
        allow_fork.set()
    shutdown.result(timeout=3)
    try:
        launch.result(timeout=3)
    except RuntimeError as error:
        assert str(error) == process_identity.CHILD_CLEANUP_MESSAGE
    else:
        raise AssertionError("the canceled launch returned a Popen")
    assert len(spawned_pids) == 1
    assert process_identity.process_state(spawned_pids[0]) is None
    assert home_lock.active_slots(paths.home) == set()
"""
    run_reaper_script(script, paths.home)


@pytest.mark.parametrize("caller", ["popen", "asyncio", "failed-exec"])
def test_child_reaper_returns_the_exit_status_of_a_child_omitted_from_proc(caller, tmp_path):
    script = """
import asyncio
import gc
import os
import subprocess
import sys
import threading
import time
import warnings
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

source, caller, missing_executable = sys.argv[1:]
sys.path.insert(0, source)
from operating_system import process_identity

command = [missing_executable] if caller == "failed-exec" else ["/bin/sh", "-c", "exit 42"]
fork_returned = threading.Event()
allow_registration = threading.Event()
omitted_child = threading.Event()
native_fork = subprocess._fork_exec
thread_children = process_identity._thread_children
waitpid = os.waitpid
waits_for_child = []
child_pid = None
launch_tid = None

def hold_before_registration(*args):
    global child_pid, launch_tid
    pid = native_fork(*args)
    if args[0] == command:
        child_pid, launch_tid = pid, threading.get_native_id()
        fork_returned.set()
        assert allow_registration.wait(6)
    return pid

def children_without_fast_exit(pid, tid, **options):
    children = thread_children(pid, tid, **options)
    if int(tid) == launch_tid and children is not None and child_pid in children:
        children.remove(child_pid)
        omitted_child.set()
    return children

def record_wait(pid, options):
    if pid == child_pid:
        waits_for_child.append(options)
    return waitpid(pid, options)

async def wait_for_asyncio_child():
    child = await asyncio.create_subprocess_exec(*command, stdout=asyncio.subprocess.PIPE)
    await child.communicate()
    return child.returncode

def launch_and_wait():
    if caller == "asyncio":
        return asyncio.run(wait_for_asyncio_child())
    if caller == "failed-exec":
        with warnings.catch_warnings(record=True) as captured:
            warnings.simplefilter("always", ResourceWarning)
            try:
                subprocess.Popen(command)
            except FileNotFoundError as error:
                assert error.filename == missing_executable
            else:
                raise AssertionError("the missing executable launched")
            gc.collect()
        assert not [item.message for item in captured if issubclass(item.category, ResourceWarning)]
        return
    child = subprocess.Popen(command)
    status_at_launch = child.returncode
    status = child.wait(timeout=3)
    assert status == status_at_launch == 42
    return status

orphan_command = '''
import os
if os.fork():
    os._exit(0)
print(os.getpid(), flush=True)
input()
'''
with (patch.object(subprocess, "_fork_exec", hold_before_registration),
      patch.object(process_identity, "_thread_children", children_without_fast_exit),
      patch.object(os, "waitpid", record_wait),
      patch.object(subprocess._del_safe, "waitpid", record_wait),
      ThreadPoolExecutor(1) as pool):
    reaper = process_identity.ChildReaper()
    try:
        with subprocess.Popen(
            [sys.executable, "-IB", "-c", orphan_command],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        ) as parent:
            orphan_pid = int(parent.stdout.readline())
            assert parent.wait(timeout=3) == 0
            assert process_identity.process_parent(orphan_pid) == os.getpid()
            launch = pool.submit(launch_and_wait)
            assert fork_returned.wait(3)
            parent.stdin.write("\\n")
            parent.stdin.flush()
            deadline = time.monotonic() + 4
            while any(process_identity.process_state(pid) is not None for pid in (child_pid, orphan_pid)):
                assert time.monotonic() < deadline, (child_pid, orphan_pid)
                time.sleep(0.02)
            assert omitted_child.is_set()
            assert not launch.done()
        allow_registration.set()
        assert launch.result(timeout=3) == (None if caller == "failed-exec" else 42)
        assert not waits_for_child, waits_for_child
        assert not reaper._early_statuses
    finally:
        allow_registration.set()
        reaper.shutdown_cleanup(drained=False)
"""
    run_reaper_script(script, caller, tmp_path / "missing-executable")


def test_child_reaper_keeps_a_live_child_with_a_reused_pid_tracked():
    script = """
import subprocess
import sys
from unittest.mock import patch

sys.path.insert(0, sys.argv[1])
from operating_system.linux.process_identity import ChildReaper

native_fork = subprocess._fork_exec

def fork_with_orphan_status(*args):
    pid = native_fork(*args)
    with reaper._lock:
        token, = reaper._active_forks
        reaper._early_statuses[pid] = (99 << 8, {token})
    return pid

with patch.object(subprocess, "_fork_exec", fork_with_orphan_status):
    reaper = ChildReaper()
    try:
        with subprocess.Popen(
            [sys.executable, "-IB", "-c", "raise SystemExit(int(input()))"],
            stdin=subprocess.PIPE,
        ) as child:
            with reaper._lock:
                owner = reaper._tracked.get(child.pid)
                assert owner is not None and owner() is child
                assert not reaper._early_statuses
            assert child.returncode is None
            child.communicate(b"42\\n", timeout=3)
            assert child.returncode == 42
    finally:
        reaper.shutdown_cleanup(drained=False)
"""
    run_reaper_script(script)


@pytest.mark.parametrize(
    "stalled_at", ["before-fork", "before-exec", "before-exec-error", "during-vfork"],
)
def test_child_reaper_settles_stalled_launches_after_cleaning_children(stalled_at):
    script = """
import gc
import os
import select
import subprocess
import sys
import threading
import time
import warnings
from asyncio import unix_events
from unittest.mock import patch

source, stalled_at = sys.argv[1:]
sys.path.insert(0, source)
from operating_system.linux.process_identity import ChildReaper, direct_children_of, process_parent, process_state

def hooks():
    return (subprocess.Popen._execute_child, subprocess.Popen._try_wait,
            subprocess.Popen._internal_poll, subprocess._fork_exec, subprocess._USE_POSIX_SPAWN,
            unix_events._PidfdChildWatcher.add_child_handler,
            unix_events._ThreadedChildWatcher.add_child_handler)

def wait_until(check):
    deadline = time.monotonic() + 3
    while not check():
        assert time.monotonic() < deadline, "child did not reach the expected state"
        time.sleep(0.01)

original = hooks()
with patch.object(threading.Thread, "start", side_effect=RuntimeError("test reaper start failure")):
    try:
        ChildReaper()
    except RuntimeError as error:
        assert str(error) == "test reaper start failure"
    else:
        raise AssertionError("reaper started")
assert hooks() == original

reaper = ChildReaper()
assert not subprocess._USE_POSIX_SPAWN
server_pid = os.getpid()
stalls_during_fork = stalled_at == "during-vfork"
stalls_before_exec = stalled_at in ("before-exec", "before-exec-error")
stalled_command = ["/bin/cat"] if stalls_during_fork else ["/bin/sleep", "60"]
before_fork = threading.Event()
during_fork = threading.Event()
release_fork = threading.Event()
ready_read, ready_write = os.pipe()
exec_read, exec_write = os.pipe()
orphan_read, orphan_write = os.pipe()
stalled_pid = None
launch_outcomes = []
launch_warnings = []
expected_error = (RuntimeError, "ZERO's server is cleaning up its children")

if stalled_at == "before-exec-error":
    execute_child = reaper._execute_child
    expected_error = (OSError, "test launch failure during shutdown")

    def fail_during_shutdown(child, *args, **kwargs):
        execute_child(child, *args, **kwargs)
        if child.args == stalled_command:
            assert reaper._stopping.is_set() and child.returncode is None
            raise OSError(expected_error[1])

    reaper._execute_child = fail_during_shutdown

if stalls_during_fork:
    fork_exec = reaper._fork_exec

    def hold_fork_return(*args):
        global stalled_pid
        if args[0] != stalled_command:
            return fork_exec(*args)
        gid, groups, uid, _, preexec_fn = args[-5:]
        assert (gid, groups, uid, preexec_fn) == (None, None, None, None)
        assert args[4] == os.getcwd() and args[15]
        stalled_pid = fork_exec(*args)
        during_fork.set()
        # A native vfork cannot return until its child exits or execs.
        wait_until(lambda: process_state(stalled_pid) is None)
        return stalled_pid

    reaper._fork_exec = hold_fork_return

def audit(event, args):
    if event == "subprocess.Popen" and args[1] == stalled_command:
        before_fork.set()
        release_fork.wait()

def block_before_exec():
    os.write(ready_write, str(os.getpid()).encode())
    os.read(exec_read, 1)

def launch():
    with warnings.catch_warnings(record=True) as captured:
        warnings.simplefilter("always", ResourceWarning)
        try:
            child = subprocess.Popen(
                stalled_command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                stdin=subprocess.PIPE if stalls_during_fork else None,
                cwd=os.getcwd() if stalls_during_fork else None,
                start_new_session=stalls_during_fork,
                preexec_fn=block_before_exec if stalls_before_exec else None,
            )
        except Exception as error:
            launch_outcomes.append((type(error), str(error)))
        else:
            launch_outcomes.append(child)
        gc.collect()
    launch_warnings.extend(str(item.message) for item in captured
                           if issubclass(item.category, ResourceWarning))

if stalled_at == "before-fork":
    sys.addaudithook(audit)
launcher = threading.Thread(target=launch)
launcher.start()
cleaned = False
try:
    if stalls_before_exec:
        ready = select.poll()
        ready.register(ready_read, select.POLLIN)
        assert ready.poll(3000)
        stalled_pid = int(os.read(ready_read, 32))
        wait_until(lambda: stalled_pid in reaper._tracked)
        assert process_parent(stalled_pid) == server_pid
    elif stalls_during_fork:
        assert during_fork.wait(3), launch_outcomes
        # The blocked call keeps its test wrapper while shutdown restores the native hook.
        reaper._fork_exec = fork_exec
        assert process_parent(stalled_pid) == server_pid
    else:
        assert before_fork.wait(3)
        assert direct_children_of(server_pid) == set()
    assert launcher.is_alive()

    tracked = subprocess.Popen(["/bin/sleep", "30"], stdout=subprocess.DEVNULL)
    fork_orphan = '''
import os
import sys
if os.fork():
    os._exit(42)
print(os.getpid(), flush=True)
os.read(int(sys.argv[1]), 1)
os._exit(0)
'''
    with subprocess.Popen(
        [sys.executable, "-IB", "-c", fork_orphan, str(orphan_read)],
        pass_fds=(orphan_read,), stdout=subprocess.PIPE, text=True,
    ) as parent:
        orphan = int(parent.stdout.readline())
        assert parent.wait(3) == 42
        wait_until(lambda: process_parent(orphan) == server_pid)
        os.write(orphan_write, b"x")
        wait_until(lambda: process_state(orphan) is None)
    assert launcher.is_alive()
    assert tracked.poll() is None
    with reaper._lock:
        assert reaper._pending_launches == 1
        assert tuple(reaper._active_forks.values()) == (
            (launcher.native_id,) if stalls_during_fork else ()
        )

    started = time.monotonic()
    reaper.shutdown_cleanup(drained=False)
    cleaned = True
    assert time.monotonic() - started < 3
    assert direct_children_of(server_pid) == set()
    assert process_state(tracked.pid) is None
    assert hooks() == original
    if stalled_pid is not None:
        assert process_state(stalled_pid) is None
    if stalled_at == "before-fork":
        assert launcher.is_alive()
        release_fork.set()
    else:
        assert reaper._pending_launches == 0
    launcher.join(3)
    assert not launcher.is_alive()
    assert launch_outcomes == [expected_error], launch_outcomes
    assert not launch_warnings, launch_warnings
    assert all(child.pid != stalled_pid for child in subprocess._active)
    assert direct_children_of(server_pid) == set()
    assert not reaper._active_forks and reaper._pending_launches == 0
finally:
    if not cleaned:
        release_fork.set()
        os.write(exec_write, b"x")
        os.write(orphan_write, b"x")
        reaper.shutdown_cleanup(drained=False)
    for fd in (ready_read, ready_write, exec_read, exec_write, orphan_read, orphan_write):
        os.close(fd)
"""
    run_reaper_script(script, stalled_at)


@pytest.mark.parametrize("word", ["list", "ping", "show"])
def test_a_word_that_is_not_a_command_is_refused_with_the_commands(
    server, capsys, word
):
    # A stray word would start a session
    assert zero.main([word]) == 2
    err = capsys.readouterr().err
    assert f"unknown command {word!r}" in err
    assert "zero new" in err and "zero -p TEXT" in err
    assert server.runtime.store.sessions() == []


def test_list_shows_every_field_newest_first(paths):
    from datetime import datetime

    from server.store import Store

    store = Store(paths.db)
    rows = [
        ("older", "first title", "workspace", "off", "idle", 1000),
        ("newer", "second title", "readOnly", "on", "failed", 2000),
    ]
    for sid, title, mode, network, state, updated in rows:
        info = {"title": title, "source": "cli", "model": "scripted", "mode": mode,
                "network": network, "workspace": f"/{sid}"}
        store.admit(sid, sid, "user", "cli", {"text": title}, new_session=info)
        store.write(lambda db: db.execute(
            "UPDATE sessions SET state = ?, updated_at = ? WHERE id = ?",
            (state, updated, sid)))
    expected = []
    for sid, title, mode, network, state, updated in reversed(rows):
        clock = datetime.fromtimestamp(updated).astimezone()
        expected.append(
            f"{sid}  {state}  {mode}  {network}  {clock:%Y-%m-%d %H:%M}  /{sid}  {title}"
        )
    assert zero.list_sessions(Reader(paths)).splitlines() == expected


def test_show_counts_restarts_in_the_turn_duration(paths):
    from sessions.log import Log
    from helpers import assistant_entry
    from server.store import Store

    store = Store(paths.db)
    info = {"title": "new", "source": "cli", "model": "scripted",
            "mode": "workspace", "network": "on"}
    store.admit("m", "new", "user", "cli", {"text": "q"}, new_session=info)
    paths.sessions.mkdir(parents=True)
    log = Log(paths.sessions / "new.jsonl")
    log.append("session", system_prompt="new system")
    log.append("user", text="q")
    log.append("assistant", entry=assistant_entry({"content": "hidden"}))
    log.append("tool", result="hidden output")
    log.append("step", step=1, seconds=1)
    restart = log.append("note", kind="restarted", text="restart notice")
    log.append("turn_end", outcome="answered", answer="new answer", seconds=1)
    original = log.path.read_bytes()
    shown = zero.show(Reader(paths), "new")
    assert restart in log.records()
    assert "restart notice" not in shown and "resumed once" in shown
    assert "ZERO  new answer" in shown and "hidden" not in shown
    assert log.path.read_bytes() == original


def test_idle_exit_and_pooled_wakeup_are_one_admission_decision(paths, monkeypatch):
    from server import server as module

    server = Server(build_runtime(paths), paths)
    server.changing = 1
    assert not server.leave_idle()
    server.changing = 0
    server.connections = 1
    calls = []
    def waking(*args):
        assert server.leave_idle()
        assert server.stopping.is_set() and server.reason == "idle"
        return [True]
    monkeypatch.setattr(server, "serve_request", lambda conn: calls.append(conn) or module.REUSE)
    monkeypatch.setattr(module.selectors, "DefaultSelector", lambda: selector)
    from unittest.mock import MagicMock
    selector = MagicMock()
    selector.__enter__.return_value.select.side_effect = waking
    assert not server.serve_connection(None)
    assert calls == [None] and not server.leave_idle()
