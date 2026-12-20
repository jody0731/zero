"""What the bwrap sandbox lets a command touch.

These run real bash in real bwrap. Each checks the world from outside the
sandbox, not what the command printed.
"""

from operating_system.linux import sandbox as linux
import gc
import http.server
import os
import shlex
import socket
import socketserver
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

import assembly
import settings
import confinement
import components.sandbox.sandbox as sandbox
from components.files import reader_worker
from components.jobs.service import JobsService, SessionJobs
from components.permissions.approval import crossing_of
from components.permissions.modes import MODES, NETWORKS
from core import tools
from helpers import run_bash, tool_results
from dev.evalkit.exam import ExamRoom
from dev.evalkit.scripted import ScriptedModel


@pytest.fixture
def command_box(tmp_path):
    return sandbox.Sandbox(tmp_path / "workspace")


def run(box, command):
    return run_bash(command, sandbox=box).text


def test_the_system_is_read_only(command_box):
    name = f"agent-sandbox-test-{uuid.uuid4().hex}"
    result = run(command_box, f"touch /etc/{name}")
    assert "Read-only file system" in result
    assert not Path(f"/etc/{name}").exists()


def test_home_is_read_only(command_box):
    target = Path.home() / f"agent-sandbox-test-{uuid.uuid4().hex}"
    result = run(command_box, f"touch {target}")
    assert "Exit code: 0" not in result
    assert not target.exists()


def test_tmp_is_the_machines_and_read_only(command_box):
    # One path, one place: /tmp in the sandbox is the machine's /tmp
    name = f"agent-sandbox-test-{uuid.uuid4().hex}"
    result = run(command_box, f"echo kept > /tmp/{name}")
    assert "Read-only file system" in result and "Exit code: 0" not in result
    assert not Path(f"/tmp/{name}").exists()
    machine = Path("/tmp") / f"{name}-machine"
    machine.write_text("the machine's\n")
    try:
        assert "the machine's" in run(command_box, f"cat {machine}")
    finally:
        machine.unlink()


def test_the_sessions_scratch_is_at_its_own_path_and_lasts(command_box):
    # $TMPDIR is a folder of the session's own, the same path in and out
    name = f"agent-sandbox-test-{uuid.uuid4().hex}"
    assert "Exit code: 0" in run(command_box, f'echo kept > "$TMPDIR/{name}"')
    scratch = Path(command_box.private_tmp())
    assert run(command_box, "echo $TMPDIR").split("Output:\n")[1].strip() == str(scratch)
    assert (scratch / name).read_text() == "kept\n"
    assert "kept" in run(command_box, f"cat {scratch / name}")


def test_concurrent_first_readers_share_one_scratch_directory(tmp_path, monkeypatch):
    box = sandbox.Unsandboxed(tmp_path)
    monkeypatch.setattr(linux, "require_bwrap", lambda: "bwrap")
    allocate = sandbox.tempfile.mkdtemp
    made = []
    start = threading.Barrier(2, timeout=3)
    second_allocation = threading.Event()

    def allocate_scratch(*, prefix):
        folder = allocate(dir=tmp_path, prefix=prefix)
        made.append(folder)
        if len(made) == 2:
            second_allocation.set()
        second_allocation.wait(0.15)
        return folder

    def reader(name):
        start.wait()
        spec, _ = reader_worker.prepare_worker(
            box, target_path=tmp_path / name, work_dir=tmp_path / f"work-{name}",
        )
        return linux.command(spec)

    monkeypatch.setattr(sandbox.tempfile, "mkdtemp", allocate_scratch)
    with ThreadPoolExecutor(max_workers=2) as pool:
        plans = list(pool.map(reader, ("first", "second")))
    assert made == [box.private_tmp()]
    assert all(made[0] in plan for plan in plans)
    assert Path(made[0]).is_dir()
    del box
    gc.collect()
    assert not Path(made[0]).exists()


def test_boxes_given_one_scratch_folder_share_it_and_it_outlives_them(tmp_path):
    # The server gives each box of a session (a switch builds it again) the
    # same scratch folder; it goes when the last holder lets it go
    scratch = sandbox.Scratch()
    first = sandbox.Sandbox(tmp_path / "ws", scratch=scratch)
    folder = Path(first.private_tmp())
    (folder / "kept").write_text("x")
    del first
    gc.collect()
    second = sandbox.Sandbox(tmp_path / "ws", read_only=True, scratch=scratch)
    assert second.private_tmp() == str(folder)
    assert (folder / "kept").read_text() == "x"
    del second, scratch
    gc.collect()
    assert not folder.exists()


def test_a_box_given_no_scratch_folder_has_its_own_gone_with_it(tmp_path):
    box = sandbox.Sandbox(tmp_path / "ws")
    folder = Path(box.private_tmp())
    assert folder.is_dir() and folder.name.startswith("agent-tmp-")
    assert sandbox.Sandbox(tmp_path / "ws").private_tmp() != str(folder)
    del box
    gc.collect()
    assert not folder.exists()


def test_the_line_says_how_long_the_scratch_folder_lasts(tmp_path):
    for read_only in (False, True):
        line = sandbox.Sandbox(tmp_path / "ws", read_only=read_only).environment_line()
        assert ("the scratch folder is kept until ZERO restarts, and a new, "
                "empty one takes its place then") in line


def test_the_workspace_is_writable_and_the_working_directory(command_box):
    assert "Exit code: 0" in run(command_box, "echo hi > note.txt")
    assert (command_box.workspace / "note.txt").read_text() == "hi\n"


def test_git_in_the_workspace_is_writable(command_box):
    (command_box.workspace / ".git").mkdir(parents=True)
    result = run(command_box, "touch .git/config")
    assert "Exit code: 0" in result
    assert (command_box.workspace / ".git" / "config").exists()


def test_the_line_describes_whole_workspace_writes(command_box):
    line = command_box.environment_line()
    assert "only the workspace and this session's scratch folder" in line
    assert ".git" not in line and "ZERO.md is read-only" not in line


def test_a_command_sees_only_its_own_processes_as_the_line_says(
    tmp_path, monkeypatch
):
    # A `ps` that showed no job was read as the job gone
    box = sandbox.Sandbox(tmp_path / "workspace")
    outside = subprocess.Popen(["sleep", "30"])
    try:
        listed = run(box, "ps -e -o comm=")
        assert "Exit code: 0" in listed and "sleep" not in listed
    finally:
        outside.kill()
        outside.wait()
    for read_only in (False, True):
        line = sandbox.Sandbox(tmp_path / "ws", read_only=read_only).environment_line()
        assert ("each command sees only its own processes, so ps there shows "
                "neither a job nor another command") in line


def test_zeros_home_reads_as_missing_as_the_line_says(tmp_path, monkeypatch):
    # A `cat` of SOUL.md that came back empty was read as the memory files
    # being empty
    own = tmp_path / "zero-home"
    own.mkdir()
    (own / "SOUL.md").write_text("I am ZERO.\n")
    monkeypatch.setenv("ZERO_HOME", str(own))
    box = sandbox.Sandbox(tmp_path / "workspace")
    result = run(box, f"cat {own}/SOUL.md")
    assert "I am ZERO" not in result and "No such file" in result
    line = box.environment_line()
    assert (f"ZERO's own folder ({own}), including SOUL.md, the user's ZERO.md and system_prompts, "
            "is hidden. Its files read as missing there. The opening includes the active instructions.") in line
    plain = sandbox.Sandbox(tmp_path / "ws")
    assert f"ZERO's own folder ({sandbox.paths.home()})" in plain.environment_line()


def test_the_line_says_each_command_has_a_loopback_of_its_own(tmp_path):
    # Found twice: a server started as a job, then
    # reached for from another command
    for read_only in (False, True):
        line = sandbox.Sandbox(tmp_path / "ws", read_only=read_only).environment_line()
        assert line.endswith(
            "there is no network, and each command has a loopback of its own, "
            "so a server one command starts can't be reached from another"
        )


def test_each_command_has_a_loopback_of_its_own(command_box):
    box = command_box
    serve = ("import socket, time; s = socket.create_server(('127.0.0.1', 8765)); "
             "print('up', flush=True); time.sleep(10)")
    server = subprocess.Popen(linux.command(box.prepare(["python3", "-c", serve])),
                              stdout=subprocess.PIPE)
    reach = ("import socket; socket.create_connection(('127.0.0.1', 8765)); "
             "print('reached')")
    try:
        assert server.stdout.readline() == b"up\n"
        assert "ConnectionRefusedError" in run(command_box, f'python3 -c "{reach}"')
    finally:
        server.kill()
        server.wait()
    # Within one command, a server and its client meet
    both = ("import socket; s = socket.create_server(('127.0.0.1', 8765)); "
            "socket.create_connection(('127.0.0.1', 8765)); print('reached')")
    assert "reached" in run(command_box, f'python3 -c "{both}"')


def test_no_network_not_even_localhost(command_box):
    # A real listener on the server: without --unshare-net the command would reach it
    server = socket.create_server(("127.0.0.1", 0))
    port = server.getsockname()[1]
    reached = []
    server.settimeout(5)

    def accept():
        try:
            reached.append(server.accept())
        except OSError:
            pass

    listener = threading.Thread(target=accept)
    listener.start()
    result = run(command_box, f"echo hi > /dev/tcp/127.0.0.1/{port}")
    server.close()
    listener.join()
    assert "Exit code: 1" in result
    assert not reached


def test_runtime_directory_is_visible_but_bus_pointer_is_stripped(command_box, tmp_path):
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    (runtime / "bus").write_text("ordinary")
    result = run(command_box, f"cat {runtime}/bus; echo bus=${{DBUS_SESSION_BUS_ADDRESS:-none}}")
    assert "ordinarybus=none" in result
    argv = linux.command(command_box.prepare(["true"]))
    assert f"/run/user/{os.getuid()}" not in argv


def test_without_bwrap_nothing_runs(command_box, monkeypatch):
    monkeypatch.setattr(sandbox.shutil, "which", lambda name: None)
    marker = command_box.workspace / "should-not-exist"
    result = tools.run(
        "run_command", {"command": f"touch {marker}"}, {"limits": assembly.DEFAULT_LIMITS, "sandbox": command_box}
    )
    assert "SandboxError" in result.text
    assert not marker.exists()


def test_a_timed_out_command_takes_its_children_with_it(command_box, monkeypatch):
    monkeypatch.setitem(settings.DEFAULTS, "command_foreground_seconds", 1)
    result = run(command_box, "(sleep 2; touch survived) & sleep 30")
    assert result.startswith("Timed out")
    time.sleep(2.5)
    assert not (command_box.workspace / "survived").exists()


def test_out_of_view_hides_a_folder_but_not_the_workspace_inside(
    visible_dir, monkeypatch
):
    # The eval's exam room (evalkit/exam.py): the project is out of view, its
    # workspace isn't
    project = visible_dir / "project"
    (project / "evals").mkdir(parents=True)
    # Not "42": a random part of the path can hold it
    (project / "evals" / "answers.txt").write_text("the answer is forty-two")
    read = f"cat {project}/evals/answers.txt"
    # Control: without the exam room the answer is readable
    assert "forty-two" in run(sandbox.Sandbox(project / "workspace"), read)
    box = ExamRoom(project / "workspace", out_of_view=[project])
    result = run(box, f"{read}; ls -A {project}")
    assert "forty-two" not in result
    assert "No such file" in result
    run(box, "echo ok > written")
    assert (project / "workspace" / "written").read_text() == "ok\n"
    # Outside the sandbox nothing moved
    assert "forty-two" in (project / "evals" / "answers.txt").read_text()


def session_in(workspace, script, mode="workspace"):
    """A scripted session with its own workspace and trajectory folder."""
    return assembly.make_session(
        "scripted",
        workspace.parent / f"{workspace.name}-trajectories",
        client=ScriptedModel(script),
        mode=mode,
        ask=None,
        workspace=workspace,
        instructions=None,
    )


def test_sessions_side_by_side_keep_their_own_sandboxes(tmp_path):
    # The runtime runs sessions side by side. A session made later must not
    # swap the sandbox of one made earlier (as a module global would)
    pwd = [{"tools": [("run_command", {"command": "pwd"})]}, {"content": "done"}]
    first = session_in(tmp_path / "first", pwd)
    later = session_in(tmp_path / "later", pwd, mode="full")
    first.run_turn("where are you?")
    later.run_turn("where are you?")
    assert str(tmp_path / "first") in tool_results(first)[0]
    assert str(tmp_path / "later") in tool_results(later)[0]
    # The later session's lack of a sandbox didn't leak into the first one
    assert "sandbox: on" in first.entries[0].get("text")
    assert "sandbox: off" in later.entries[0].get("text")


def test_a_session_tells_the_model_its_own_workspace(tmp_path):
    first = session_in(tmp_path / "first", [])
    session_in(tmp_path / "later", [])
    assert f"workspace: {tmp_path / 'first'}" in first.entries[0].get("text")


# ------------------------------------------------- what the box hides


def test_the_desktops_pointers_are_left_out_of_the_environment(tmp_path):
    env = sandbox.Sandbox(tmp_path / "w").env()
    for name in ("DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "TMUX",
                 "XDG_RUNTIME_DIR", "SSH_AUTH_SOCK"):
        assert name not in env


def test_a_hidden_folder_stays_hidden_when_it_contains_the_workspace(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("ZERO_HOME", str(home / "active"))
    workspace = home / "active" / "project"
    workspace.mkdir(parents=True)
    (workspace / "note.txt").write_text("private sample\n")
    box = sandbox.Sandbox(workspace)
    result = run(box, "cat note.txt")
    assert "Exit code: 1" in result
    assert "private sample" not in result


def test_the_workspace_instruction_file_persists(command_box):
    result = run(command_box, "echo 'project instructions' > ZERO.md")
    assert "Exit code: 0" in result
    assert (command_box.workspace / "ZERO.md").read_text() == "project instructions\n"


def test_git_works_entirely_inside_the_workspace(command_box):
    result = run(command_box, """
set -eu
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1
export GIT_AUTHOR_NAME=Reviewer GIT_COMMITTER_NAME=Reviewer
export GIT_AUTHOR_EMAIL=review@example.invalid GIT_COMMITTER_EMAIL=review@example.invalid
test ! -e .git && test ! -e ZERO.md
git init -q -b trunk .
git config --local commit.gpgSign false
touch .git/hooks/example
test -z "$(git status --porcelain)"
echo note > file
git add file
git commit -qm start
git branch feature
git switch -q feature
echo later >> file
git stash -q
git stash pop -q
git commit -qam feature
git checkout -q trunk
git merge -q feature
git rebase feature
git clone -q --bare . remote.git
git clone -q remote.git copy
git -C copy fetch
git -C copy pull
git -C copy push
git -c protocol.file.allow=always submodule add -q ./remote.git module
git gc --quiet
""")
    assert "Exit code: 0" in result, result
    for item in (".git/hooks/example", "remote.git/HEAD", "copy/.git/FETCH_HEAD", "module/file"):
        assert (command_box.workspace / item).is_file()


def test_nested_repositories_are_writable(command_box):
    for inner in ("app", "libs/core"):
        (command_box.workspace / inner / ".git").mkdir(parents=True)
    result = run(command_box, "touch app/.git/hook libs/core/.git/hook")
    assert "Exit code: 0" in result
    for inner in ("app", "libs/core"):
        assert (command_box.workspace / inner / ".git/hook").exists()


def test_a_git_pointer_outside_the_workspace_stays_read_only(command_box, tmp_path):
    outside = tmp_path / "other"
    subprocess.run(["git", "init", "-q", str(outside)], check=True)
    command_box.workspace.mkdir(parents=True)
    (command_box.workspace / ".git").write_text(f"gitdir: {outside}/.git\n")
    result = run(command_box, "git config --local example.escaped true")
    assert "Read-only" in result
    assert "escaped" not in (outside / ".git/config").read_text()


def test_the_workspace_top_never_contains_fabricated_files(command_box):
    assert "Exit code: 0" in run(command_box, "test ! -e .git && test ! -e ZERO.md && echo hi > note.txt")
    assert (command_box.workspace / "note.txt").read_text() == "hi\n"
    assert not (command_box.workspace / "ZERO.md").exists()
    assert not (command_box.workspace / ".git").exists()


def test_a_killed_command_leaves_user_created_git_intact(command_box):
    run(command_box, "mkdir .git && kill -KILL $$")
    git = command_box.workspace / ".git"
    identity = git.stat().st_ino
    assert "Exit code: 0" in run(command_box, "test -d .git")
    assert git.stat().st_ino == identity


def test_real_empty_workspace_files_are_preserved(command_box):
    command_box.workspace.mkdir(parents=True)
    path = command_box.workspace / "ZERO.md"
    path.touch()
    identity = path.stat().st_ino
    assert "Exit code: 0" in run(command_box, "test -f ZERO.md && test ! -s ZERO.md")
    assert path.stat().st_ino == identity


@pytest.fixture
def instance(tmp_path, monkeypatch):
    login = tmp_path / "user"
    runtime = login / "runtime"
    monkeypatch.setenv("HOME", str(login))
    monkeypatch.setenv("ZERO_HOME", str(login / ("active-" + "x" * 90)))
    monkeypatch.setenv("ZERO_CUSTODY_DIR", str(login / "secrets"))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    control = sandbox.paths.Paths().control
    assert control.run.parent == runtime
    for folder in control:
        folder.mkdir(parents=True)
        (folder / "sample").write_text("private")
    return login, control


def ordinary_folders(login):
    for name in (".one", ".one-dev", ".zero", ".zero-dev", ".ssh",
                 ".zero.backup-20261213", ".one.update.1", ".zero-dev.staging",
                 ".one-dev.rollback-2", "runtime"):
        folder = login / name
        folder.mkdir(exist_ok=True)
        (folder / "sample").write_text("ordinary")
        yield folder


@pytest.mark.parametrize("box_type", [sandbox.Sandbox, sandbox.Unsandboxed, sandbox.Outside])
@pytest.mark.parametrize("allow_network", [False, True])
def test_commands_bind_one_instance_independently_of_network(instance, monkeypatch, box_type, allow_network):
    login, control = instance
    box = box_type(login, allow_network=allow_network)
    ordinary = tuple(ordinary_folders(login))
    monkeypatch.setenv("ZERO_HOME", str(login / ".zero"))
    monkeypatch.setenv("ZERO_CUSTODY_DIR", str(login / ".one"))
    argv = linux.command(box.prepare(["true"]))
    assert ("--unshare-net" in argv) is not allow_network
    assert ("--dev-bind" if not box.sandboxed else "--ro-bind") == argv[argv.index("/") - 1]
    assert ("--unshare-pid" in argv) is box.sandboxed
    assert ("--proc" in argv) is box.sandboxed
    assert "--unshare-user" in argv
    covered = {Path(argv[i+1]) for i, arg in enumerate(argv) if arg == "--tmpfs"}
    assert covered == (set(control) if box.sandboxed else set())
    assert f"/run/user/{os.getuid()}" not in argv
    assert not any(str(folder) in argv for folder in ordinary)
    if not box.sandboxed:
        assert not set(argv) & {"--dev", "--remount-ro", "--ro-bind", "--ro-bind-try", "--tmp-overlay"}
    for folder in control:
        with pytest.raises(ValueError):
            sandbox.Sandbox(login, control_paths=control, writable_paths=[folder])
        with pytest.raises(ValueError):
            confinement.normalize_writable_paths([str(folder)], extra_forbidden=control)
    for folder in ordinary:
        confinement.normalize_writable_paths([str(folder)], extra_forbidden=control)
        sandbox.Sandbox(login, control_paths=control, writable_paths=[folder])


@pytest.mark.parametrize("mode", [*MODES, "outside"])
@pytest.mark.parametrize("allow_network", [False, True])
def test_only_confined_commands_hide_instance_files(instance, mode, allow_network):
    login, control = instance
    if mode == "full":
        box = sandbox.Unsandboxed(login, allow_network=allow_network)
    elif mode == "outside":
        box = sandbox.Outside(login, sandbox.Sandbox(login), allow_network=allow_network)
    else:
        box = sandbox.Sandbox(login, read_only=mode == "readOnly", allow_network=allow_network)
    ordinary = tuple(ordinary_folders(login))
    script = """
import sys
from pathlib import Path
mode, *folders = sys.argv[1:]
for index, folder in enumerate(folders):
    path = Path(folder) / "sample"
    if index < 3 and mode not in ("full", "outside"):
        assert not path.exists(), path
        continue
    assert path.read_text() == ("private" if index < 3 else "ordinary")
    if mode != "readOnly":
        path.write_text("updated")
"""
    result = _run_sandboxed(box, [sys.executable, "-I", "-c", script, mode,
                                  *map(str, (*control, *ordinary))])
    assert result.returncode == 0, result.stderr
    for folder in control:
        expected = "updated" if mode in ("full", "outside") else "private"
        assert (folder / "sample").read_text() == expected
    for folder in ordinary:
        assert (folder / "sample").read_text() == ("ordinary" if mode == "readOnly" else "updated")


def test_a_linked_home_shares_skills_without_following_redirects_inside_it(instance, monkeypatch):
    login, control = instance
    alias = login / "linked"
    alias.symlink_to(control.home, target_is_directory=True)
    monkeypatch.setenv("ZERO_HOME", str(alias))
    skills = alias / "skills"
    skills.mkdir()
    state = alias / "state"
    state.mkdir()
    (state / "private").write_text("secret")
    (skills / "public").write_text("guide")
    link = skills / "redirect"
    link.symlink_to(state, target_is_directory=True)
    box = sandbox.Sandbox(login, shown=[skills, link], read_only=True)
    assert box.mount_plan().readable == (skills.resolve(),)
    result = run(box, f'cat "{skills}/public" && test ! -e "{link}/private" && echo " only"')
    assert "guide only" in result


@pytest.mark.parametrize("box_type", [sandbox.Sandbox, sandbox.Unsandboxed])
def test_aliases_into_instance_state_are_not_session_shares(instance, box_type):
    login, control = instance
    skills = control.home / "skills"
    skills.mkdir()
    aliases = []
    for folder in control:
        state = folder / "state"
        state.mkdir()
        alias = skills / folder.name
        alias.symlink_to(state, target_is_directory=True)
        aliases.append(alias)
    box = box_type(login, shown=[skills, *aliases])
    argv = linux.command(box.prepare(["true"]))
    assert (str(skills) in argv) is box.sandboxed
    for alias in aliases:
        assert str(alias) not in argv
        assert str(alias.resolve()) not in argv
        assert linux._path_is_covered(alias.resolve(), argv) is box.sandboxed


@pytest.mark.parametrize("exists", [True, False])
@pytest.mark.parametrize("allow_network", [True, False])
def test_shown_directory_keeps_only_its_bound_custody_hidden(tmp_path, monkeypatch, exists, allow_network):
    workspace = tmp_path / "workspace"
    shown = workspace / "shown"
    shown.mkdir(parents=True)
    path = shown / "credentials"
    if exists:
        path.mkdir()
    ordinary = shown / ".one"
    ordinary.mkdir()
    monkeypatch.setenv("ZERO_CUSTODY_DIR", str(path))
    box = sandbox.Sandbox(workspace, shown=[shown], allow_network=allow_network)
    argv = linux.command(box.prepare(["true"]))
    if not exists:
        assert argv.count("--tmp-overlay") == 1
    assert linux._path_is_covered(path, argv)
    assert not linux._path_is_covered(ordinary, argv)
    assert any(arg == "--tmpfs" and argv[i+1] == str(path)
               for i, arg in enumerate(argv) if i > argv.index(str(shown)))


def test_mount_order_and_network_flags(tmp_path, monkeypatch):
    holder = tmp_path / "holder"
    home = holder / "home"
    home.mkdir(parents=True)
    sibling = tmp_path / "desktop"
    sibling.mkdir()
    private = home / ".zero"
    shown = private / "skills"
    shown.mkdir(parents=True)
    monkeypatch.setenv("ZERO_HOME", str(private))
    (home / ".one").mkdir()
    (home / ".ssh").mkdir()
    monkeypatch.setattr(linux, "require_bwrap", lambda: "bwrap")
    online = sandbox.Sandbox(
        home, shown=[shown],
        allow_network=True,
    )
    for box in (online, online.without_changes()):
        argv = linux.command(box.prepare(["true"]))
        workspace_mount = argv.index(str(home))
        assert str(holder) not in argv and str(sibling) not in argv and str(home / ".ssh") not in argv
        assert workspace_mount < argv.index(str(private)) < argv.index(box.private_tmp())
        assert str(home / ".one") not in argv
        assert argv.index(box.private_tmp()) < argv.index(str(shown))
        assert ("--unshare-net" in argv) is (not box.allow_network)
        assert argv[argv.index(box.private_tmp()) - 1] == (
            "--ro-bind" if box.no_changes else "--bind"
        )
        assert "--unshare-user" in argv and "--unshare-pid" in argv
    assert "host network" in online.environment_line()
    assert "no network" not in online.walls()
    assert "no network" in online.without_changes().environment_line()


@pytest.mark.parametrize("active_home", [".zero", ".zero-dev", "disposable"])
def test_sandbox_covers_only_active_instance_and_shows_session_files_read_only(
    tmp_path, monkeypatch, active_home,
):
    login = tmp_path / "login"
    homes = [login / name for name in (".zero", ".zero-dev", ".one")]
    for home in homes:
        home.mkdir(parents=True)
    active = (tmp_path / ("disposable-" + "x" * 90)
              if active_home == "disposable" else login / active_home)
    runtime = tmp_path / "runtime"
    monkeypatch.setenv("HOME", str(login))
    monkeypatch.setenv("ZERO_HOME", str(active))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    monkeypatch.setattr(linux, "require_bwrap", lambda: "bwrap")
    run = sandbox.paths.run_folder(active)
    run.mkdir(parents=True)
    skills = active / "skills"
    attachments = active / "attachments" / "session"
    for shown in (skills, attachments):
        shown.mkdir(parents=True)

    box = sandbox.Sandbox(
        tmp_path / "workspace", read_only=True, shown=[skills, lambda: attachments],
    )
    argv = linux.command(box.prepare(["true"]))
    covered = [argv[i + 1] for i, argument in enumerate(argv) if argument == "--tmpfs"]
    assert set(covered) == {str(active), *([] if run.is_relative_to(active) else [str(run)])}
    assert any(run.is_relative_to(path) for path in covered)
    if active_home == "disposable":
        assert str(run) in covered
    assert covered.count(str(active)) == 1
    for shown in (skills, attachments):
        bind = argv.index(str(shown)) - 1
        assert argv[bind:bind + 3] == ["--ro-bind-try", str(shown), str(shown)]
        assert argv.index(str(active)) < bind


def test_verification_scripts_use_the_same_protected_home_inventory(tmp_path, monkeypatch, lab_dir):
    scripts = lab_dir / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    import protected_homes

    from masked_homes import PROTECTED_HOME_NAMES
    assert protected_homes.PROTECTED_HOME_NAMES is PROTECTED_HOME_NAMES
    assert len(set(PROTECTED_HOME_NAMES)) == 4
    assert protected_homes.protected_paths(tmp_path, None) == tuple(
        tmp_path / name for name in PROTECTED_HOME_NAMES
    )


@pytest.mark.parametrize("box_type", [sandbox.Unsandboxed, sandbox.Outside])
@pytest.mark.parametrize("available", [False, True], ids=["missing", "unusable"])
@pytest.mark.parametrize("allow_network", [False, True])
def test_required_bwrap_fails_closed_for_shell_jobs_and_reader(
        tmp_path, monkeypatch, box_type, available, allow_network):
    executable = tmp_path / "bwrap"
    if available:
        executable.write_text("#!/bin/sh\necho 'bwrap: namespace failed' >&2\nexit 1\n")
        executable.chmod(0o700)
    monkeypatch.setattr(sandbox.shutil, "which", lambda name: str(executable) if available else None)
    work = tmp_path / "workspace"
    work.mkdir()
    box = box_type(work, allow_network=allow_network)
    assert not box.sandboxed
    assert box.mount_plan().writable is None
    marker = tmp_path / "must-stay-absent.txt"
    command = shlex.join(["touch", str(marker)])
    with pytest.raises(sandbox.SandboxError):
        run_bash(command, sandbox=box)
    jobs = SessionJobs(JobsService(), "session", {"max_jobs": 1})
    with pytest.raises(sandbox.SandboxError):
        run_bash(command, sandbox=box, jobs=jobs, background=True)
    with pytest.raises(sandbox.SandboxError):
        reader_worker.run_worker(box, {"path": str(marker)})
    assert not marker.exists()


def test_shell_reports_network_walls_only_when_the_box_has_one(tmp_path, monkeypatch):
    online = sandbox.Sandbox(tmp_path, allow_network=True)
    offline = sandbox.Outside(tmp_path, allow_network=False)
    for box in (online, offline):
        result = run_bash("echo 'Could not resolve host'; exit 6", sandbox=box)
        assert (sandbox.NETWORK_WALL in result.text) is (not box.allow_network)
        assert "This ran in the sandbox" not in result.text
    crossing = crossing_of("run_command", {"outside_sandbox": True}, {"outside": offline})
    assert "no network" in crossing["fact"] and "setuid" in crossing["fact"]
    assert "no network" in offline.environment_line()


@pytest.fixture
def local_endpoints():
    class HttpReply(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"http")

        def log_message(self, *args):
            pass

    class UdpReply(socketserver.DatagramRequestHandler):
        def handle(self):
            self.wfile.write(b"udp")

    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), HttpReply) as http_server:
        with socketserver.UDPServer(("127.0.0.1", 0), UdpReply) as udp_server:
            servers = (http_server, udp_server)
            threads = [threading.Thread(target=server.serve_forever, args=(0.03,),
                                        daemon=True) for server in servers]
            for thread in threads:
                thread.start()
            try:
                yield tuple(server.server_address[1] for server in servers)
            finally:
                for server in servers:
                    server.shutdown()
                for thread in threads:
                    thread.join(1)


NETWORK_PROBE = """
import http.client
import socket
import sys

http_port, udp_port = map(int, sys.argv[1:3])
connection = http.client.HTTPConnection("127.0.0.1", http_port, timeout=0.5)
try:
    connection.request("GET", "/")
    print(connection.getresponse().read().decode())
except OSError:
    print("http closed")
finally:
    connection.close()
try:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client:
        client.settimeout(0.5)
        client.sendto(b"ping", ("127.0.0.1", udp_port))
        print(client.recv(100).decode())
except OSError:
    print("udp closed")
"""


def shell_probe(box, script, *arguments):
    command = shlex.join([sys.executable, "-I", "-c", script, *map(str, arguments)])
    result = run_bash(command, sandbox=box)
    assert result.fields.get("exit_code") == 0, result.text
    return result.text


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("network", NETWORKS)
def test_session_shell_runs_with_both_permissions(scripted, tmp_path, local_endpoints, mode, network):
    outside_file = tmp_path / "outside.txt"
    write = """
from pathlib import Path
for path in sys.argv[3:]:
    try:
        Path(path).write_text('written')
    except OSError:
        print('read-only')
"""
    command = shlex.join([sys.executable, "-I", "-c", NETWORK_PROBE + write,
                          *map(str, local_endpoints), "inside.txt", str(outside_file)])
    steps = [{"tools": [("run_command", {"command": command})]}]
    if mode == "workspace":
        steps.append({"tools": [("run_command", {"command": command, "outside_sandbox": True})]})
    asked = []
    session, _ = scripted([*steps, {"content": "Shell checked."}], mode=mode, network=network,
                          ask=lambda call, why: asked.append(why) or True)
    session.run_turn("Check the shell.")
    results = tool_results(session)
    for result in results:
        assert "Exit code: 0" in result, result
        assert ("http closed" in result, "udp closed" in result) == (network != "on",) * 2
    assert len(asked) == (1 if mode == "workspace" else 0)
    if asked:
        assert ("with no network" in asked[0]) is (network != "on")
    assert (session.tool_context["sandbox"].workspace / "inside.txt").exists() is (mode != "readOnly")
    assert outside_file.exists() is (mode in ("workspace", "full"))


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("network", NETWORKS)
def test_session_build_keeps_filesystem_and_network_independent(scripted, mode, network):
    session, _ = scripted([], mode=mode, network=network)
    box = session.tool_context["sandbox"]
    assert session.settings["network"] == session.tool_context["network"] == network
    assert box.allow_network is (network == "on")
    assert box.sandboxed is (mode != "full")
    command = linux.command(box.prepare(["true"]))
    assert any(Path(argument).name == "bwrap" for argument in command)
    outside = session.tool_context["outside"]
    assert (outside is not None) is (mode == "workspace")
    if outside is not None:
        assert outside.allow_network is box.allow_network
    if box.sandboxed:
        assert not box.without_changes().allow_network
        assert "runs outside the sandbox" not in box.environment_line()
    elif not box.allow_network:
        assert "bwrap with no network and no sudo" in box.environment_line()
    else:
        assert "host network" in box.environment_line()
        assert "filesystem sandbox: off" in box.environment_line()


@pytest.mark.parametrize("layout", ["subdir", "home", "home-parent", "tmp"])
@pytest.mark.parametrize("read_only", [False, True])
def test_online_sandbox_preserves_network_and_filesystem_boundaries(
        tmp_path, monkeypatch, local_endpoints, layout, read_only):
    home = tmp_path / "parent" / "home"
    home.mkdir(parents=True)
    secret_paths = [home / name for name in (
        ".zero/run/note.txt", ".zero/note.txt",
    )]
    for path in secret_paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("hidden sample")
    monkeypatch.setenv("ZERO_HOME", str(home / ".zero"))
    shown = home / ".zero" / "skills"
    shown.mkdir()
    (shown / "public.txt").write_text("visible")
    workspace = {
        "subdir": home / "work",
        "home": home,
        "home-parent": home.parent,
        "tmp": Path("/tmp"),
    }[layout]
    workspace.mkdir(exist_ok=True)
    public = tmp_path if layout == "tmp" else workspace
    ordinary = public / "ordinary.txt"
    ordinary.write_text("workspace")
    protected = public / "ZERO.md"
    protected.write_text("instructions")
    outside = tmp_path / "outside.txt"
    outside.write_text("outside")
    (public / ".git").mkdir()
    box = sandbox.Sandbox(
        workspace,
        shown=[shown],
        allow_network=True, read_only=read_only,
    )
    result = shell_probe(box, NETWORK_PROBE, *local_endpoints)
    assert "\nhttp\nudp" in result

    checks = """
import sys
from pathlib import Path

ordinary, protected, shown, outside, *secrets = map(Path, sys.argv[1:])
assert ordinary.read_text() == "workspace"
assert protected.read_text() == "instructions"
assert shown.read_text() == "visible"
for path in secrets:
    try:
        contents = path.read_bytes()
    except (FileNotFoundError, PermissionError):
        continue
    assert contents == b"", str(path)
protected_paths = [shown]
if not outside.is_relative_to(Path.cwd()):
    protected_paths.append(outside)
for path in protected_paths:
    try:
        path.write_text("blocked")
    except OSError:
        continue
    raise AssertionError(str(path))
try:
    ordinary.write_text("changed")
    protected.write_text("changed")
    (protected.parent / ".git/sample").write_text("changed")
    print("workspace writable")
except OSError:
    print("workspace read-only")
"""
    result = shell_probe(
        box, checks, ordinary, protected, shown / "public.txt",
        outside, *secret_paths,
    )
    assert ("workspace read-only" if read_only else "workspace writable") in result
    assert ordinary.read_text() == ("workspace" if read_only else "changed")
    assert protected.read_text() == ("instructions" if read_only else "changed")
    assert (public / ".git/sample").exists() is (not read_only)
    assert outside.read_text() == "outside"
    assert all(path.read_text() == "hidden sample" for path in secret_paths)
    if layout == "subdir" and not read_only:
        strict = box.without_changes()
        result = shell_probe(strict, NETWORK_PROBE, *local_endpoints)
        assert "\nhttp closed\nudp closed" in result
        result = shell_probe(strict, """
import os
from pathlib import Path

try:
    (Path(os.environ["TMPDIR"]) / "scratch.txt").touch()
except OSError:
    print("scratch read-only")
else:
    raise AssertionError("scratch accepted a write")
""")
        assert "scratch read-only" in result


@pytest.mark.parametrize("box_type", [sandbox.Unsandboxed, sandbox.Outside])
def test_network_only_confinement_keeps_host_writes(
        tmp_path, local_endpoints, box_type):
    workspace = tmp_path / "work"
    outside_file = tmp_path / "outside.txt"
    scratch = sandbox.Sandbox(workspace)
    options = {"sandbox": scratch} if box_type is sandbox.Outside else {}
    script = NETWORK_PROBE + """
from pathlib import Path

Path(sys.argv[3]).write_text("written")
"""
    for allow_network in (True, False):
        box = box_type(workspace, allow_network=allow_network, **options)
        if box_type is sandbox.Outside:
            assert box.env()["TMPDIR"] == scratch.private_tmp()
        result = shell_probe(box, script, *local_endpoints, outside_file)
        assert ("\nhttp\nudp" if allow_network else "\nhttp closed\nudp closed") in result
        assert outside_file.read_text() == "written"
        outside_file.unlink()


@pytest.fixture
def shared_custody_box(tmp_path, monkeypatch, request):
    from custody import CustodyStore
    from dev.tests.credential_fixtures import seed_model_key

    workspace, shown = tmp_path / "work", tmp_path / "work" / "shown"
    shown.mkdir(mode=0o755, parents=True)
    custody = shown / "custody"
    name = workspace / "shared-custody" if request.param else custody
    if request.param:
        name.symlink_to(custody, target_is_directory=True)
    # Seed the real directory even when environment paths are symbolic.
    monkeypatch.setenv(sandbox.paths.CUSTODY_DIR_ENV, str(custody))
    seed_model_key("openai", "fixture-shared-key")
    assert CustodyStore().get_secret("model:openai") == {"api_key": "fixture-shared-key"}
    monkeypatch.setenv(sandbox.paths.CUSTODY_DIR_ENV, str(name))
    (shown / "visible.txt").write_text("visible through the shown folder")
    box = sandbox.Sandbox(workspace, shown=[shown, custody])
    assert box.private[0] == sandbox.paths.home()
    assert custody in box.private and name in box.private
    return box, custody, shown, name


@pytest.mark.parametrize("shared_custody_box", [False, True], ids=["direct", "through-symlink"], indirect=True)
def test_shared_custody_mount_order_keeps_the_shown_folder_but_covers_secrets(shared_custody_box):
    box, custody, shown, _ = shared_custody_box
    argv = linux.command(box.prepare(["true"]))
    show = argv.index("--ro-bind-try")
    assert argv[show:show + 3] == ["--ro-bind-try", str(shown), str(shown)]
    assert ["--tmpfs", str(custody)] == argv[show + 3:show + 5]
    assert argv.count("--ro-bind-try") == 1


@pytest.mark.parametrize("shared_custody_box", [False, True], ids=["direct", "through-symlink"], indirect=True)
def test_shared_custody_is_covered_in_the_workspace_and_shown_folders(shared_custody_box):
    box, custody, shown, name = shared_custody_box
    command = [
        "sh", "-ec",
        'test -f "$1/visible.txt"; test ! -e "$1/custody/auth.local.json"; test ! -e "$2/auth.local.json"',
        "check", str(shown), str(name),
    ]
    result = subprocess.run(linux.command(box.prepare(command)), env=box.env(), capture_output=True, text=True, timeout=5)
    assert result.returncode == 0, result.stderr
    assert (custody / "auth.local.json").is_file()


def _start_sandboxed_ready(box, argv, ready, *, timeout=5):
    proc = subprocess.Popen(
        linux.command(box.prepare(argv)), env=box.env(), stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True,
    )
    deadline = time.monotonic() + timeout
    while not ready.exists() and time.monotonic() < deadline:
        if proc.poll() is not None:
            return proc, proc.communicate(timeout=timeout)[1]
        time.sleep(0.02)
    return proc, ""


def _run_sandboxed(box, argv, *, timeout=5):
    return subprocess.run(
        linux.command(box.prepare(argv)), env=box.env(), capture_output=True, text=True, timeout=timeout,
    )


@pytest.mark.parametrize(
    "layout",
    ["tmp-nested", "shown-direct", "shown-through-symlink", "workspace-direct"],
)
def test_external_custody_created_after_sandbox_launch_stays_hidden(tmp_path, monkeypatch, layout):
    from custody import CustodyStore
    from dev.tests.credential_fixtures import seed_model_key

    workspace = tmp_path / "work"
    workspace.mkdir(mode=0o755)
    shown = workspace / "shown"
    shown.mkdir(mode=0o755)
    (shown / "visible.txt").write_text("visible through shown")

    if layout == "tmp-nested":
        custody = tmp_path / "created-later" / "custody"
        env_path = custody
        shown_list = [shown]
    elif layout == "shown-direct":
        custody = shown / "custody"
        env_path = custody
        shown_list = [shown, custody]
    elif layout == "shown-through-symlink":
        custody = shown / "custody"
        env_path = workspace / "shared-custody"
        env_path.symlink_to(custody, target_is_directory=True)
        shown_list = [shown, custody]
    else:
        custody = workspace / "custody"
        env_path = custody
        shown_list = [shown]

    assert not custody.exists()
    monkeypatch.setenv(sandbox.paths.CUSTODY_DIR_ENV, str(env_path))
    box = sandbox.Sandbox(workspace, shown=shown_list)
    ready = workspace / "ready"
    proceed = workspace / "proceed"
    script = (
        'touch "$1"; '
        'while [ ! -f "$2" ]; do sleep 0.02; done; '
        'test -f "$3/visible.txt"; '
        'test ! -e "$4/auth.local.json"; '
        'test ! -e "$5/auth.local.json"; '
        'if [ -d "$4" ]; then test -z "$(ls -A "$4")"; fi'
    )
    proc, start_err = _start_sandboxed_ready(
        box,
        [
            "sh", "-ec", script, "check",
            str(ready), str(proceed), str(shown), str(custody), str(env_path),
        ],
        ready,
    )
    try:
        assert proc.poll() is None, start_err
        assert ready.exists(), "sandboxed process did not signal ready"
        if layout != "workspace-direct":
            assert not custody.exists()
        # Create ZERO_CUSTODY_DIR and save a credential on the host while the sandbox is running.
        monkeypatch.setenv(sandbox.paths.CUSTODY_DIR_ENV, str(custody))
        seed_model_key("openai", "late-created-secret")
        assert CustodyStore().get_secret("model:openai") == {"api_key": "late-created-secret"}
        assert (custody / "auth.local.json").is_file()
        proceed.touch()
        out, err = proc.communicate(timeout=5)
        assert proc.returncode == 0, f"stdout={out!r} stderr={err!r}"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_missing_custody_overlay_preserves_writable_children(tmp_path, monkeypatch):
    workspace = tmp_path / "project"
    pin = workspace / "outputs"
    pin.mkdir(parents=True)
    custody = workspace / "credentials"
    monkeypatch.setenv(sandbox.paths.CUSTODY_DIR_ENV, str(custody))
    box = sandbox.Sandbox(workspace, writable_paths=[pin])
    ready, proceed = pin / "ready", pin / "proceed"
    proc, error = _start_sandboxed_ready(box, [
        "sh", "-ec",
        'touch outputs/ready; while [ ! -f outputs/proceed ]; do sleep 0.02; done; '
        'test ! -e credentials/key; touch outputs/answer; '
        'touch outputs/ZERO.md; ! touch unpinned 2>/dev/null',
    ], ready)
    try:
        assert proc.poll() is None and ready.exists(), error
        assert not custody.exists()
        custody.mkdir()
        (custody / "key").write_text("private")
        proceed.touch()
        _, error = proc.communicate(timeout=5)
        assert proc.returncode == 0, error
        assert (pin / "answer").exists()
        assert not (workspace / "unpinned").exists()
        assert (pin / "ZERO.md").exists()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_missing_custody_cover_does_not_expose_covered_before_folders(tmp_path, monkeypatch):
    from custody import CustodyStore
    from dev.tests.credential_fixtures import seed_model_key

    shared_root = tmp_path / "shared"
    workspace = shared_root / "work"
    workspace.mkdir(mode=0o755, parents=True)
    secret_exam = shared_root / "exam-answers"
    secret_exam.mkdir(mode=0o755)
    (secret_exam / "answer.txt").write_text("TOP_SECRET")
    custody = shared_root / "late-custody" / "custody"
    assert not custody.exists()
    monkeypatch.setenv(sandbox.paths.CUSTODY_DIR_ENV, str(custody))

    class ExamBox(sandbox.Sandbox):
        def covered_folders(self):
            return [secret_exam]

    box = ExamBox(workspace)
    ready = workspace / "ready"
    proceed = workspace / "proceed"
    script = (
        'touch "$1"; '
        'while [ ! -f "$2" ]; do sleep 0.02; done; '
        'test ! -e "$3/answer.txt"; '
        'test ! -e "$4/auth.local.json"; '
        'if [ -d "$4" ]; then test -z "$(ls -A "$4")"; fi'
    )
    proc, start_err = _start_sandboxed_ready(
        box,
        ["sh", "-ec", script, "check", str(ready), str(proceed), str(secret_exam), str(custody)],
        ready,
    )
    try:
        assert proc.poll() is None, start_err
        assert ready.exists(), "sandboxed process did not signal ready"
        assert not custody.exists()
        seed_model_key("openai", "late-exam-secret")
        assert CustodyStore().get_secret("model:openai") == {"api_key": "late-exam-secret"}
        assert (custody / "auth.local.json").is_file()
        proceed.touch()
        out, err = proc.communicate(timeout=5)
        assert proc.returncode == 0, f"stdout={out!r} stderr={err!r}"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


@pytest.mark.parametrize(
    "shown_kind",
    ["symlink-shown", "symlink-ancestor", "workspace-symlink-shown", "workspace-symlink-ancestor"],
)
@pytest.mark.parametrize("custody_state", ["existing", "missing"])
def test_symlinked_shown_keeps_siblings_visible_and_covers_custody(
    tmp_path, monkeypatch, shown_kind, custody_state
):
    from custody import CustodyStore
    from dev.tests.credential_fixtures import seed_model_key

    workspace = tmp_path / "work"
    workspace.mkdir(mode=0o755)
    link_base = workspace if shown_kind.startswith("workspace-") else tmp_path
    if shown_kind.endswith("symlink-shown"):
        real_shown = tmp_path / "real-shown"
        real_shown.mkdir(mode=0o755)
        shown_path = link_base / "linked-shown"
        shown_path.symlink_to(real_shown, target_is_directory=True)
    else:
        real_parent = tmp_path / "real-parent"
        real_shown = real_parent / "sub"
        real_shown.mkdir(mode=0o755, parents=True)
        link_parent = link_base / "linked-parent"
        link_parent.symlink_to(real_parent, target_is_directory=True)
        shown_path = link_parent / "sub"

    (real_shown / "visible.txt").write_text("sibling content")
    custody = real_shown / "custody"
    custody_via_shown = shown_path / "custody"
    monkeypatch.setenv(sandbox.paths.CUSTODY_DIR_ENV, str(custody))
    if custody_state == "existing":
        seed_model_key("openai", "existing-shown-secret")
        assert (custody / "auth.local.json").is_file()
    else:
        assert not custody.exists()

    box = sandbox.Sandbox(workspace, shown=[shown_path])
    ready = workspace / "ready"
    proceed = workspace / "proceed"
    script = (
        'touch "$1"; '
        'while [ ! -f "$2" ]; do sleep 0.02; done; '
        'test "$(cat "$3/visible.txt")" = "sibling content"; '
        'test "$(cat "$4/visible.txt")" = "sibling content"; '
        'test ! -e "$5/auth.local.json"; '
        'test ! -e "$6/auth.local.json"; '
        'if [ -d "$5" ]; then test -z "$(ls -A "$5")"; fi; '
        'if [ -d "$6" ]; then test -z "$(ls -A "$6")"; fi'
    )
    proc, start_err = _start_sandboxed_ready(
        box,
        [
            "sh", "-ec", script, "check",
            str(ready), str(proceed), str(shown_path), str(real_shown),
            str(custody), str(custody_via_shown),
        ],
        ready,
    )
    try:
        assert proc.poll() is None, start_err
        assert ready.exists(), "sandboxed process did not signal ready"
        if custody_state == "missing":
            assert not custody.exists()
            seed_model_key("openai", "late-shown-secret")
            assert CustodyStore().get_secret("model:openai") == {"api_key": "late-shown-secret"}
            assert (custody / "auth.local.json").is_file()
        proceed.touch()
        out, err = proc.communicate(timeout=5)
        assert proc.returncode == 0, f"stdout={out!r} stderr={err!r}"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_missing_custody_inside_writable_git_folder_launches_and_stays_covered(tmp_path, monkeypatch):
    from custody import CustodyStore
    from dev.tests.credential_fixtures import seed_model_key

    workspace = tmp_path / "work"
    git_dir = workspace / ".git"
    git_dir.mkdir(mode=0o755, parents=True)
    custody = git_dir / "custody"
    assert not custody.exists()
    monkeypatch.setenv(sandbox.paths.CUSTODY_DIR_ENV, str(custody))

    box = sandbox.Sandbox(workspace, read_only=False)
    ready = workspace / "ready"
    proceed = workspace / "proceed"
    script = (
        'touch "$1"; '
        'while [ ! -f "$2" ]; do sleep 0.02; done; '
        'touch "$3/writable.txt"; '
        'touch "$4/writable.txt"; '
        '! touch "$5/blocked.txt" 2>/dev/null; '
        'test ! -e "$5/auth.local.json"; '
        'if [ -d "$5" ]; then test -z "$(ls -A "$5")"; fi'
    )
    proc, start_err = _start_sandboxed_ready(
        box,
        [
            "sh", "-ec", script, "check",
            str(ready), str(proceed), str(workspace), str(git_dir), str(custody),
        ],
        ready,
    )
    try:
        assert proc.poll() is None, start_err
        assert ready.exists(), "sandboxed process did not signal ready"
        assert custody.is_dir() and custody.stat().st_mode & 0o777 == 0o700
        seed_model_key("openai", "late-git-secret")
        assert CustodyStore().get_secret("model:openai") == {"api_key": "late-git-secret"}
        assert (custody / "auth.local.json").is_file()
        proceed.touch()
        out, err = proc.communicate(timeout=5)
        assert proc.returncode == 0, f"stdout={out!r} stderr={err!r}"
        assert (workspace / "writable.txt").is_file()
        assert (git_dir / "writable.txt").is_file()
        assert not (custody / "blocked.txt").exists()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_missing_custody_inside_absent_writable_git_folder_keeps_workspace_writable(tmp_path, monkeypatch):
    from custody import CustodyStore
    from dev.tests.credential_fixtures import seed_model_key

    workspace = tmp_path / "work"
    workspace.mkdir(mode=0o755)
    git_dir = workspace / ".git"
    custody = git_dir / "custody"
    assert not git_dir.exists()
    assert not custody.exists()
    monkeypatch.setenv(sandbox.paths.CUSTODY_DIR_ENV, str(custody))

    box = sandbox.Sandbox(workspace, read_only=False)
    planned = linux.command(box.prepare(["/bin/true"]))
    remount_targets = [
        planned[index + 1]
        for index, token in enumerate(planned[:-1])
        if token == "--remount-ro"
    ]
    assert str(workspace) not in remount_targets
    assert str(git_dir) not in remount_targets
    assert str(custody) in remount_targets

    # An explicitly configured credential directory in a writable tree needs its own mount point.
    quick = _run_sandboxed(
        box,
        ["sh", "-ec", 'printf "first\\n" > "$1/first.txt"', "check", str(workspace)],
    )
    assert quick.returncode == 0, f"stdout={quick.stdout!r} stderr={quick.stderr!r}"
    assert (workspace / "first.txt").read_text() == "first\n"
    assert custody.is_dir() and not any(custody.iterdir())

    # Now verify workspace writes succeed and custody stays empty even if created while running.
    ready = workspace / "ready"
    proceed = workspace / "proceed"
    script = (
        'touch "$1"; '
        'while [ ! -f "$2" ]; do sleep 0.02; done; '
        'printf "hello\\n" > "$3/hello.txt"; '
        'touch "$4/writable.txt"; '
        '! touch "$5/blocked.txt" 2>/dev/null; '
        'test ! -e "$5/auth.local.json"; '
        'if [ -d "$5" ]; then test -z "$(ls -A "$5")"; fi'
    )
    proc, start_err = _start_sandboxed_ready(
        box,
        [
            "sh", "-ec", script, "check",
            str(ready), str(proceed), str(workspace), str(git_dir), str(custody),
        ],
        ready,
    )
    try:
        assert proc.poll() is None, start_err
        assert ready.exists(), "sandboxed process did not signal ready"
        assert git_dir.is_dir()
        assert custody.is_dir() and custody.stat().st_mode & 0o777 == 0o700
        seed_model_key("openai", "late-absent-git-secret")
        assert CustodyStore().get_secret("model:openai") == {"api_key": "late-absent-git-secret"}
        assert (custody / "auth.local.json").is_file()
        proceed.touch()
        out, err = proc.communicate(timeout=5)
        assert proc.returncode == 0, f"stdout={out!r} stderr={err!r}"
        assert (workspace / "hello.txt").read_text() == "hello\n"
        assert (git_dir / "writable.txt").is_file()
        assert not (custody / "blocked.txt").exists()
        assert git_dir.is_dir()
        assert (custody / "auth.local.json").is_file()
        assert CustodyStore().get_secret("model:openai") == {"api_key": "late-absent-git-secret"}
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_interactive_workspace_explicit_writable_paths_enforced_on_outside_and_sandbox(tmp_path):
    """In workspace mode with explicit writable_paths, outside must be a pinned Sandbox
    bounded by writable_paths, and unasked sandbox writes stay clipped to workspace."""
    import json

    import assembly
    from paths import Paths

    home = tmp_path / "home"
    ws = tmp_path / "ws"
    ws_sub = ws / "sub"
    allowed = tmp_path / "allowed"
    forbidden = tmp_path / "forbidden"
    for folder in (home, ws_sub, allowed, forbidden):
        folder.mkdir(parents=True)

    session = assembly.server_session(
        Paths(home),
        "interactive-narrowed",
        {
            "model": "scripted",
            "mode": "workspace",
            "network": "off",
            "workspace": str(ws),
            "pins": json.dumps({"writable_paths": [str(ws_sub), str(allowed)]}),
        },
        client=object(),
        instructions=None,
    )
    box = session.tool_context["sandbox"]
    outside = session.tool_context["outside"]
    assert isinstance(outside, sandbox.Sandbox)
    assert box.writable_paths == (ws_sub.resolve(),)
    assert outside.writable_paths == (ws_sub.resolve(), allowed.resolve())

    # Unasked sandbox: can write ws_sub, CANNOT write ws top, allowed, or forbidden.
    res_in = subprocess.run(
        linux.command(box.prepare([
            "sh", "-ec",
            'touch "$1/ok.txt"; '
            '! touch "$2/nope.txt" 2>/dev/null; '
            '! touch "$3/nope.txt" 2>/dev/null; '
            '! touch "$4/nope.txt" 2>/dev/null',
            "check", str(ws_sub), str(ws), str(allowed), str(forbidden),
        ])),
        env=box.env(), capture_output=True, text=True, timeout=5,
    )
    assert res_in.returncode == 0, res_in.stderr
    assert (ws_sub / "ok.txt").is_file()
    assert not (allowed / "nope.txt").exists()

    # Approved outside: can write allowed & ws_sub, CANNOT write forbidden or ws top!
    res_out = subprocess.run(
        linux.command(outside.prepare([
            "sh", "-ec",
            'touch "$1/ok.txt"; '
            'touch "$2/ok2.txt"; '
            '! touch "$3/nope.txt" 2>/dev/null; '
            '! touch "$4/nope.txt" 2>/dev/null',
            "check", str(allowed), str(ws_sub), str(ws), str(forbidden),
        ])),
        env=outside.env(), capture_output=True, text=True, timeout=5,
    )
    assert res_out.returncode == 0, res_out.stderr
    assert (allowed / "ok.txt").is_file()
    assert (ws_sub / "ok2.txt").is_file()
    assert not (forbidden / "nope.txt").exists()


def test_explicit_ancestor_grant_includes_git_and_project_instructions(tmp_path):
    parent = tmp_path / "ancestor"
    ws = parent / "sub"
    ws.mkdir(parents=True)
    (parent / "ZERO.md").write_text("parent rules")
    (ws / "ZERO.md").write_text("workspace rules")
    (parent / ".git").mkdir()
    (ws / ".git").mkdir()

    box = sandbox.Sandbox(
        ws,
        read_only=False,

        writable_paths=[parent],
    )
    res = subprocess.run(
        linux.command(box.prepare([
            "sh", "-ec",
            'touch "$1/ok_p.txt"; touch "$2/ok_w.txt"; '
            'echo parent > "$1/ZERO.md"; echo child > "$2/ZERO.md"; '
            'touch "$1/.git/config" "$2/.git/config"; '
            '! touch "$1/../outside" 2>/dev/null',
            "check", str(parent), str(ws),
        ])),
        env=box.env(), capture_output=True, text=True, timeout=5,
    )
    assert res.returncode == 0, res.stderr
    assert (parent / "ZERO.md").read_text() == "parent\n"
    assert (ws / "ZERO.md").read_text() == "child\n"
    for folder in (parent, ws):
        assert (folder / ".git/config").exists()
    assert not (tmp_path / "outside").exists()


def test_workspace_mode_and_workspace_only_confinement_clip_writable_paths(tmp_path):
    """Both `mode='workspace'` and `confinement='workspace-only'` must clip
    explicit `writable_paths` to `admitted.path` and drop to read-only on empty
    intersection (blocking `full -> workspace` and workspace-switch escapes)."""
    import json

    import assembly
    from paths import Paths

    home = tmp_path / "home"
    ws = tmp_path / "ws"
    ws_sub = ws / "sub"
    sibling = tmp_path / "sibling"
    for folder in (home, ws_sub, sibling):
        folder.mkdir(parents=True)

    # 1. `mode='workspace'` with `[ws_sub, sibling]` clips to `(ws_sub,)` only.
    ws_session = assembly.server_session(
        Paths(home),
        "ws-clipped",
        {
            "started_by": "zero",
            "model": "scripted",
            "mode": "workspace",
            "network": "off",
            "workspace": str(ws),
            "pins": json.dumps({"writable_paths": [str(ws_sub), str(sibling)]}),
        },
        client=object(),
        instructions=None,
    )
    ws_box = ws_session.tool_context["sandbox"]
    assert ws_session.tool_context["outside"] is None
    assert ws_box.read_only is False
    assert ws_box.writable_paths == (ws_sub.resolve(),)
    res = subprocess.run(
        linux.command(ws_box.prepare([
            "sh", "-ec",
            'touch "$1/ok.txt"; ! touch "$2/nope.txt" 2>/dev/null; ! touch "$3/nope.txt" 2>/dev/null',
            "check", str(ws_sub), str(ws), str(sibling),
        ])),
        env=ws_box.env(), capture_output=True, text=True, timeout=5,
    )
    assert res.returncode == 0, res.stderr
    assert (ws_sub / "ok.txt").is_file()
    assert not (sibling / "nope.txt").exists()

    # 2. `mode='workspace'` with disjoint `[sibling]` yields read-only `()`.
    disjoint_session = assembly.server_session(
        Paths(home),
        "ws-disjoint",
        {
            "model": "scripted",
            "mode": "workspace",
            "network": "off",
            "workspace": str(ws),
            "pins": json.dumps({"writable_paths": [str(sibling)]}),
        },
        client=object(),
        instructions=None,
    )
    disjoint_box = disjoint_session.tool_context["sandbox"]
    assert disjoint_box.read_only is True
    assert disjoint_box.writable_paths == ()
    res_ro = subprocess.run(
        linux.command(disjoint_box.prepare([
            "sh", "-ec",
            '! touch "$1/nope.txt" 2>/dev/null; ! touch "$2/nope.txt" 2>/dev/null',
            "check", str(ws), str(sibling),
        ])),
        env=disjoint_box.env(), capture_output=True, text=True, timeout=5,
    )
    assert res_ro.returncode == 0, res_ro.stderr
    assert not (sibling / "nope.txt").exists()

    # 3. `confinement='workspace-only'` clips both `sandbox` and `write_sandbox`.
    confined_session = assembly.server_session(
        Paths(home),
        "confined-clipped",
        {
            "model": "scripted",
            "mode": "workspace",
            "network": "off",
            "workspace": str(ws),
            "confinement": "workspace-only",
            "pins": json.dumps({"writable_paths": [str(ws_sub), str(sibling)]}),
        },
        client=object(),
        instructions=None,
    )
    confined_box = confined_session.tool_context["sandbox"]
    confined_write = confined_session.tool_context["write_sandbox"]
    assert confined_box.writable_paths == (ws_sub.resolve(),)
    assert confined_box.file_tools_can_write is True
    assert confined_write.writable_paths == (ws_sub.resolve(),)
    assert confined_write.read_only is False

    confined_disjoint = assembly.server_session(
        Paths(home),
        "confined-disjoint",
        {
            "model": "scripted",
            "mode": "workspace",
            "network": "off",
            "workspace": str(ws),
            "confinement": "workspace-only",
            "pins": json.dumps({"writable_paths": [str(sibling)]}),
        },
        client=object(),
        instructions=None,
    )
    assert confined_disjoint.tool_context["sandbox"].writable_paths == ()
    assert confined_disjoint.tool_context["sandbox"].file_tools_can_write is False
    assert confined_disjoint.tool_context["write_sandbox"].writable_paths == ()
    assert confined_disjoint.tool_context["write_sandbox"].read_only is True


@pytest.mark.parametrize("relative", ["", "sub"])
def test_dedicated_workspace_host_grant_survives_mount_order(paths, relative):
    root = paths.home / "workspaces" / "scratch"
    granted = root / relative
    granted.mkdir(parents=True)
    box = sandbox.Sandbox(
        root, host_access=True, control_paths=paths.control,
        workspace_identity=sandbox.admit_workspace(root).identity, writable_paths=[str(granted)],
    )
    box.agent_workspace = str(root)
    result = run(box, f"touch {shlex.quote(str(granted / 'granted'))}")
    assert (granted / "granted").exists(), result
    assert "Exit code: 0" in run(box, f"echo x > {shlex.quote(str(granted / 'ZERO.md'))}")
    assert (granted / "ZERO.md").read_text() == "x\n"
    if relative:
        assert "Read-only" in run(box, "echo x > ZERO.md")
        assert "Read-only" in run(box, "touch outside")
