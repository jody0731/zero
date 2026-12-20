"""Exercise the same create-suspended process path used by tools."""

import os
from pathlib import Path
import subprocess
import sys

import pytest

import operating_system
from operating_system import process_identity
from operating_system.contracts import MODES
from operating_system.windows import shell
from dev.native.sandbox_cases import exercise_files, exercise_network, exercise_stdio


def test_restricted_child_before_profile_selection(tmp_path):
    from operating_system.contracts import MountPlan, SpawnSpec
    from operating_system.windows.sandbox import Process

    plan = MountPlan(tmp_path, tmp_path, (tmp_path,), (), (), (), "on")
    spec = SpawnSpec((sys.executable, "-I", "-c", "print(42)"), plan, tuple(os.environ.items()),
                     subprocess.DEVNULL, subprocess.PIPE, subprocess.PIPE)
    child = Process(spec)
    output, error = child.communicate(timeout=10)
    assert child.returncode == 0, (hex(child.returncode), error)
    assert output.strip() == b"42"


def test_windows_profile_and_stdio(tmp_path):
    profile = operating_system.probe()
    assert profile.shell == "PowerShell"
    print(profile)
    assert profile.sandbox.modes == MODES, profile.sandbox
    assert profile.sandbox.blocks_network or all(
        term in profile.sandbox.network_problem for term in ("AppContainer", "trial")
    )
    exercise_stdio(tmp_path)


@pytest.mark.parametrize("mode", MODES)
def test_files(tmp_path, mode):
    from operating_system import files
    folder = tmp_path / "owner"
    files.mkdir(folder, 0o700)
    exercise_files(folder, (mode,))


def test_owner_only_workspace(tmp_path):
    from components.sandbox.sandbox import Sandbox
    from operating_system import files

    workspace = tmp_path / "private"
    files.mkdir(workspace, 0o700)
    (workspace / "input").write_text("visible")
    result = Sandbox(workspace, allow_network=True).run(
        [sys.executable, "-I", "-c",
         "from pathlib import Path; Path('copy').write_text(Path('input').read_text())"],
        timeout=10, text=True,
    )
    assert result.returncode == 0, result.stderr
    assert (workspace / "copy").read_text() == "visible"


def test_temp_file_access(tmp_path):
    from components.sandbox.sandbox import Sandbox

    from operating_system import files
    workspace = tmp_path / "user"
    files.mkdir(workspace, 0o700)
    box = Sandbox(workspace, allow_network=True)
    temp = Path(box.private_tmp())
    existing = temp / "input"
    existing.write_text("input")

    argv = [sys.executable, "-I", "-c", """
from pathlib import Path
import sys
for folder in map(Path, sys.argv[1:]):
    print(folder, file=sys.stderr)
    for action in [lambda: print(folder.is_dir()), lambda: print((folder/'input').read_text()),
                   lambda: (folder/'output').write_text('created')]:
        try:
            action()
        except OSError as error:
            print(error, file=sys.stderr)
""", temp, temp.resolve(), workspace]
    (workspace / "input").write_text("input")
    result = box.run(argv, timeout=10, text=True)
    assert result.returncode == 0 and not any(word in result.stderr for word in ("Error", "Errno")), result.stderr
    assert result.stdout.splitlines() == ["True", "input"] * 3, result.stderr
    assert (temp / "output").read_text() == (workspace / "output").read_text() == "created"


def test_network(tmp_path):
    exercise_network(tmp_path)


def test_atomic_membership_and_cleanup(tmp_path):
    from components.sandbox.sandbox import Sandbox
    box = Sandbox(tmp_path, allow_network=True)
    code = """
import subprocess, sys, time
child = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(20)"])
print(child.pid, flush=True)
time.sleep(20)
"""
    process = box.spawn(box.prepare([sys.executable, "-I", "-c", code], stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE))
    try:
        assert process_identity.in_command_tree(process.pid, os.getpid())
        with pytest.raises(process_identity.CommandRefused):
            process_identity.verify_peer_outside_server(process.pid)
        line = process.stdout.readline()
        assert line, process.stderr.read()
        pid = int(line)
        assert process_identity.in_command_tree(pid, os.getpid())
    finally:
        process.kill()
        process.communicate(timeout=10)
    with pytest.raises(OSError):
        process_identity.identity(pid)


def test_bom_powershell_and_both_output_streams(tmp_path):
    from components.sandbox.sandbox import Sandbox
    from operating_system import files

    workspace = tmp_path / "project [1] 'Ω'"
    files.mkdir(workspace, 0o700)
    box = Sandbox(workspace, allow_network=True)
    argv = shell.command(
        "[Console]::Error.Write('z' * 180000); Write-Output ('Ω ' + ('a' * 180000))",
        box.private_tmp, background=False,
    )
    process = box.spawn(box.prepare(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE))
    script = Path(process.args[-2])
    try:
        assert script.suffix == ".ps1" and script.read_bytes().startswith(b"\xef\xbb\xbf")
        assert process.args[1:-2] == ("-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File")
        assert Path(process.args[-1]) == workspace
        output, error = process.communicate(timeout=20)
        assert process.returncode == 0, error[:400]
        # Keep the complete byte comparison and limit pytest's diff in CI logs.
        line = output.decode().strip()
        assert len(line) == 180002 and line.startswith("Ω "), (len(output), output[:500])
        assert line.count("a") == 180000
        assert len(error) == 180000, error[:750]
        assert error.count(b"z") == 180000, error[:750]
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate(timeout=5)
    assert not script.exists()
    executable = sys.executable.replace("'", "''")
    verify = shell.command(
        "(Get-Location).ProviderPath; Convert-Path -LiteralPath (Get-Location).Path; "
        f"[Environment]::CurrentDirectory; & '{executable}' -I -X utf8 -c 'import os; print(os.getcwd())'",
        box.private_tmp, background=False,
    )
    result = box.run(verify, timeout=20, text=True)
    assert result.returncode == 0 and not result.stderr, result
    assert list(map(Path, result.stdout.splitlines())) == [workspace] * 4, result
    missing = shell.command("Get-Item absent", box.private_tmp, background=False)
    failed = box.run(missing, timeout=20, text=True)
    assert failed.returncode == 1 and "absent" in failed.stderr, failed
    assert not list(Path(box.private_tmp()).glob("*.ps1"))


def test_explicitly_private_subtrees_and_concurrent_acl_cleanup(tmp_path):
    import ctypes as c
    from contextlib import ExitStack
    from operating_system import files
    from operating_system.contracts import MountPlan
    from operating_system.windows import access, api

    def rules(path):
        with access.permissions(path) as (_, acl):
            return sorted((kind, flags, c.c_uint32.from_address(entry + 4).value, api.sid_text(entry + 8))
                          for _, kind, flags, entry in access.entries(acl))

    folder = tmp_path / "folder"
    files.mkdir(folder, 0o700)
    hidden = folder / "private"
    nested = hidden / "nested"
    for directory in (hidden, nested):
        files.mkdir(directory, 0o700)
    leaf = nested / "leaf"
    leaf.touch()
    paths = (folder, hidden, nested, leaf)
    before = [rules(p) for p in paths]
    plan = MountPlan(folder, folder, (folder,), (hidden,), (), (), "on")
    with ExitStack() as outer, ExitStack() as inner:
        _, a = access.restrict(outer)
        _, b = access.restrict(inner)
        access.apply(outer, a, plan, container=False)
        access.apply(inner, b, plan, container=False)
        for name in (api.sid_text(a), api.sid_text(b)):
            assert any(kind == 1 and sid == name for kind, _, _, sid in rules(leaf))
        outer.close()
        assert any(kind == 1 and sid == api.sid_text(b) for kind, _, _, sid in rules(leaf))
    assert [rules(p) for p in paths] == before


def test_real_job_cannot_enter_its_servers_pipe(tmp_path):
    from components.sandbox.sandbox import Unsandboxed
    from operating_system import door, files
    import time

    folder = tmp_path / "box"
    files.mkdir(folder, 0o700)
    box = Unsandboxed(folder, allow_network=True)
    address = tmp_path / "local"
    server = door.listen(address)
    code = """
from pathlib import Path
import sys
sys.path.insert(0, sys.argv[1])
from operating_system import door
try:
    peer = door.connect(Path(sys.argv[2]), 2)
except OSError:
    print("refused")
else:
    peer.close()
    raise SystemExit("unexpected self-connection")
"""
    process = None
    try:
        argv = [sys.executable, "-I", "-B", "-c", code, str(Path(operating_system.__file__).parents[1]), str(address)]
        process = box.spawn(box.prepare(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE))
        deadline = time.monotonic() + 8
        refused = False
        while time.monotonic() < deadline and process.poll() is None:
            try:
                stream, _ = server.accept()
            except TimeoutError as error:
                if isinstance(error.__cause__, PermissionError):
                    assert str(error.__cause__) == process_identity.COMMAND_REFUSED
                    refused = True
                    break
            else:
                stream.close()
                pytest.fail("The command connected to its own server.")
        output, error = process.communicate(timeout=4)
        assert refused and process.returncode == 0 and output.strip() == b"refused", (output, error)
    finally:
        if process and process.poll() is None:
            process.kill()
            process.communicate(timeout=5)
        server.close()


def test_failed_spawn_retires_powershell_script(tmp_path, monkeypatch):
    from components.sandbox.sandbox import Sandbox
    from operating_system.windows import job

    box = Sandbox(tmp_path, allow_network=True)
    folder = Path(box.private_tmp())

    def fail(*args, **kwargs):
        assert len(list(folder.glob("*.ps1"))) == 1
        raise OSError("creation failed")

    monkeypatch.setattr(job, "launch", fail)
    with pytest.raises(OSError, match="creation failed"):
        box.run(shell.command("exit 1", box.private_tmp, background=False))
    assert not list(folder.glob("*.ps1"))


def test_interrupted_output_retires_reader(tmp_path):
    from components.sandbox.sandbox import Sandbox
    from components.jobs.process import stop_and_close
    from operating_system import process_tree
    import time

    box = Sandbox(tmp_path, allow_network=True)
    proc = box.spawn(box.prepare([sys.executable, "-I", "-c",
                                 "import sys; sys.stdout.buffer.write(b'a' * 8000000)"],
                                stdout=subprocess.PIPE))
    try:
        assert next(process_tree.read_chunks(proc, lambda: 1))
        end = time.monotonic() + 5
        while not proc.output_pump.data.full() and time.monotonic() < end:
            time.sleep(0.01)
        assert proc.output_pump.data.full()
    finally:
        stop_and_close(proc)
    proc.output_pump.thread.join(2)
    assert not proc.output_pump.thread.is_alive()


@pytest.mark.parametrize("private", [False, True])
def test_restricted_file_staging_with_private_parents(tmp_path, private):
    from components.files import sandboxed_io
    from components.sandbox.sandbox import Sandbox
    import ctypes as c
    from operating_system import files
    from operating_system.windows import access, api

    workspace = tmp_path
    if private:
        parent = tmp_path / "owner"
        files.mkdir(parent, 0o700)
        workspace = parent / "workspace"
        files.mkdir(workspace, 0o700)
    owner, data = api.POINTER(), api.POINTER()
    access.check_result(access.get_security(str(workspace), 1, 1, c.byref(owner), None, None,
                                             None, c.byref(data)))
    try:
        owner_sid = api.sid_text(owner)
        if private:
            assert owner_sid == api.user_sid()
    finally:
        api.local_free(data)
    with access.permissions(workspace) as (_, acl):
        allowed = {api.sid_text(ace + 8) for _, kind, flags, ace in access.entries(acl) if kind == 0}
    admin_only = owner_sid == "S-1-5-32-544" and allowed <= {
        "S-1-3-4", "S-1-5-32-544", "S-1-5-18",
    }
    box = Sandbox(workspace, allow_network=True)
    code = """
import runpy, sys
from pathlib import Path
worker = runpy.run_path(sys.argv[1])
for path in ('task Ω.txt', 'sub/tree/b.txt'):
    location = worker['write_target'](path)
    result = worker['store'](dict(path=location, data="aGk=", expect=None))
    assert Path(location).read_bytes() == b'hi', result
"""
    result = box.run([sys.executable, "-I", "-X", "utf8", "-c", code, sandboxed_io.__file__],
                     timeout=10, text=True)
    if admin_only:
        # The Job grant is a secondary restriction. It cannot give a standard
        # user the administrator rights that the primary access check requires.
        assert not private
        assert result.returncode and "PermissionError" in result.stderr, result.stderr
        assert not list(workspace.iterdir())
    else:
        assert result.returncode == 0, result.stdout + result.stderr
        assert (workspace / "task Ω.txt").read_bytes() == b"hi"
        assert (workspace / "sub/tree/b.txt").read_bytes() == b"hi"


def test_offline_trial_preserves_confined_modes_without_claiming_full_access(monkeypatch):
    from operating_system.windows import profile

    trials = []
    def trial(*args, plan=None, container=False, **kwargs):
        if plan:
            trials.append((container, plan.writable is None))
        return ""

    monkeypatch.setattr(profile, "trial", trial)
    caps = profile.capabilities()
    assert trials == [(False, False), (False, True), (True, False)]
    assert caps.blocks_network and caps.unavailable("workspace", "off") is None
    assert "AppContainer" in caps.unavailable("full", "off")
    assert caps.unavailable("full", "on") is None


@pytest.fixture
def user_tree(monkeypatch):
    """A disposable, traversable profile for real Git ancestor and config lookups."""
    import secrets
    import tempfile

    # Elevated Python's 0700 pytest ancestors only allow Administrators.
    # The LUA token must not gain administrator rights to stat them.
    root = Path(tempfile.gettempdir()).resolve() / ("zero-user-" + secrets.token_hex(12))
    operating_system.files.mkdir(root, 0o700)
    try:
        profile = root / "profile"
        operating_system.files.mkdir(profile, 0o700)
        for key in ("HOME", "USERPROFILE"):
            monkeypatch.setenv(key, str(profile))
        yield root
    finally:
        operating_system.files.remove_directory(root, dir_fd=None)


def test_workspace_git_and_instruction_files_allow_writes_without_reservations(tmp_path, user_tree):
    from components.sandbox.sandbox import Sandbox
    from dev.native.sandbox_cases import attempt_files

    # The hosted runner's default temp ACL may grant write via Administrators
    # only. Use a user-owned workspace and an unrelated protected parent.
    work = tmp_path / "new folder"
    operating_system.files.mkdir(work, 0o700)
    box = Sandbox(work, allow_network=True)
    (work / ".git").mkdir()
    attempt_files(box, [(work / "ZERO.md", "write", "wrote"),
                        (work / ".git" / "config", "write", "wrote"),
                        (work / "plain", "write", "wrote"),
                        (tmp_path / "outside", "write", "denied")])
    assert (work / "ZERO.md").read_text() == (work / ".git/config").read_text() == "changed"
    assert (work / "plain").read_text() == "changed"
    repo = user_tree / "release"
    operating_system.files.mkdir(repo, 0o700)
    box = Sandbox(repo, allow_network=True)
    script = r"""
$ErrorActionPreference = "Stop"
git init -q
if ($LASTEXITCODE) { exit $LASTEXITCODE }
if (Test-Path -LiteralPath ZERO.md) { exit 21 }
Set-Content -LiteralPath ZERO.md -Value normal
git add ZERO.md
if ($LASTEXITCODE) { exit $LASTEXITCODE }
git -c user.name=Test -c user.email=test@example.invalid commit -qm initial
if ($LASTEXITCODE) { exit $LASTEXITCODE }
git status --porcelain
"""
    done = box.run(shell.command(script, box.private_tmp, background=False), text=True, timeout=30)
    assert done.returncode == 0 and not done.stdout, (done.returncode, done.stderr[:500], done.stdout[:500])
    assert (repo / ".git/index").exists()
    assert (repo / "ZERO.md").read_text().strip() == "normal"


def test_volume_root_is_a_working_directory_without_a_volume_acl(tmp_path, monkeypatch):
    from components.sandbox.sandbox import Sandbox
    from operating_system.windows import access

    root = Path(tmp_path.anchor)
    changes = []
    change = access.change

    def record(path, *args):
        assert path.parent != path
        changes.append(path)
        return change(path, *args)

    monkeypatch.setattr(access, "change", record)
    box = Sandbox(root, allow_network=True, read_only=True)
    done = box.run([sys.executable, "-I", "-c", "import os; print(os.getcwd())"], text=True, timeout=12)
    assert done.returncode == 0 and Path(done.stdout.strip()) == root, done.stderr
    assert changes and root not in changes


def test_install_publishes_both_readers_in_one_pass_per_runtime_folder(tmp_path, monkeypatch):
    from operating_system import files, installation
    from operating_system.windows import access, api

    engine = tmp_path / "generation"
    files.mkdir(engine, 0o700)
    targets = (engine / "python", engine / "zero")
    for folder in targets:
        folder.mkdir()
    readers = {api.user_sid(), access.RESTRICTED_CODE, access.engine_reader()}
    published = []
    publish = access.publish

    def record(path, acl):
        grants = {api.sid_text(entry + 8) for _, kind, flags, entry in access.entries(acl)
                  if kind == 0 and flags & 3 == 3 and not flags & access.INHERITED_ACE}
        assert readers <= grants
        published.append(path)
        publish(path, acl)

    monkeypatch.setattr(access, "publish", record)
    installation.prepare_engine(engine)
    assert published == list(targets)


def test_private_installation_preserves_host_reads_and_denies_writes(tmp_path):
    from components.sandbox.sandbox import Sandbox
    from operating_system import files, installation
    from dev.native.sandbox_cases import attempt_files

    store = tmp_path / "private store"
    files.mkdir(store, 0o700)
    engine = store / "generation"
    modules = [engine / "python/Lib/test.py", engine / "zero/worker.py", engine / "python/python.exe"]
    private = [store / "current.json", engine / "release.json"]
    for path in (*modules, *private):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("original")
    installation.prepare_engine(engine)
    workspace = tmp_path / "project"
    workspace.mkdir()
    box = Sandbox(workspace, allow_network=True)
    checks = [(path, "read", "original") for path in modules]
    checks.extend((path, "read", "original") for path in private)
    checks.extend((path, "write", "denied") for path in (*modules, *private))
    attempt_files(box, checks)


def test_offline_workers_read_installed_code_without_changing_the_runtime_acl(tmp_path, monkeypatch):
    import time
    from installation.install_folder import InstallFolder
    from operating_system.contracts import MountPlan
    from operating_system.windows import access, files, profile

    store = InstallFolder(tmp_path / "store")
    source = tmp_path / "source"
    for name in ("python/Lib/module.py", "zero/app.py"):
        path = source / name
        path.parent.mkdir(parents=True)
        path.write_text("engine")
    with store.locked():
        generation = store.copy_in(source)
    private = generation / "private"
    private.write_text("sealed")
    modules = (generation / "python/Lib", generation / "zero")
    assert all(map(access.readable_engine_code, modules))
    assert not access.readable_engine_code(private)
    workspace = tmp_path / "workspace"
    files.mkdir(workspace, 0o700)
    plan = MountPlan(workspace, workspace, (workspace,), (), (), (), "off", runtime=modules)
    change = access.change

    def track(path, *args):
        assert not path.is_relative_to(generation)
        return change(path, *args)

    monkeypatch.setattr(access, "change", track)
    source_file = modules[0] / "module.py"
    problem = profile.trial(workspace, (
        sys.executable, "-I", "-B", "-c",
        "import sys\n"
        "assert open(sys.argv[1]).read() == open(sys.argv[2]).read() == 'engine'\n"
        "for name, mode in [(1, 'a'), (2, 'a'), (3, 'r')]:\n"
        "    try: open(sys.argv[name], mode).close()\n"
        "    except PermissionError: continue\n"
        "    raise SystemExit('permission escaped')\n"
        "print('ok')", str(source_file), str(modules[1] / "app.py"), str(private),
    ), container=True, deadline=time.monotonic() + 30, plan=plan)
    assert not problem, problem


def test_authentication_volume_and_private_profile_reads(tmp_path):
    import ctypes as c
    from contextlib import ExitStack
    from components.sandbox.sandbox import Sandbox, Unsandboxed
    from dev.native.sandbox_cases import attempt_files
    from operating_system.windows import access, api
    from paths import ControlPaths

    # Same Modify grant as the root of a secondary NTFS data volume.
    with ExitStack() as stack:
        descriptor = access.descriptor(stack, "(A;OICI;0x1301bf;;;S-1-5-11)")
        present, default, acl = access.w.BOOL(), access.w.BOOL(), api.POINTER()
        api.checked(access.get_dacl(descriptor, c.byref(present), c.byref(acl), c.byref(default)))
        for path in (tmp_path / "project", tmp_path / "ordinary"):
            operating_system.files.mkdir(path, 0o700)
            access.publish(path, acl)
    project = tmp_path / "project"
    outside = tmp_path / "ordinary" / "test"
    outside.write_text("original")
    control = ControlPaths(*(tmp_path / name for name in ("instance", "runtime", "credentials")))
    profile = [tmp_path / ".ssh", tmp_path / "Local Programs"]
    for folder in (*control, *profile):
        operating_system.files.mkdir(folder, 0o700)
        (folder / "probe").write_text("original")
    for kind in (Sandbox, Unsandboxed):
        box = kind(project, allow_network=True, control_paths=control)
        host = kind is Unsandboxed
        checks = [(project / "out", "write", "wrote"),
                  (outside, "read", "original"), (outside, "write", "wrote" if host else "denied")]
        checks.extend((path / "probe", "read", "original") for path in profile)
        checks.extend((path / "probe", "read", "original" if host else "denied") for path in control)
        attempt_files(box, checks)


@pytest.mark.parametrize("outside", [True, False])
def test_host_token_and_desktop_with_https(tmp_path, monkeypatch, outside):
    from components.sandbox.sandbox import Outside, Sandbox, Unsandboxed
    from operating_system.windows import access

    def unexpected(*args, **kwargs):
        pytest.fail("A host command uses the interactive user token and desktop")

    for operation in ("restrict", "isolated_desktop", "apply"):
        monkeypatch.setattr(access, operation, unexpected)
    box = Outside(tmp_path, Sandbox(tmp_path)) if outside else Unsandboxed(tmp_path)
    # Use an actual Schannel handshake from both HTTP stacks on the hosted runner.
    script = (
        "$ErrorActionPreference = 'Stop'; "
        "$url = 'https://github.com/robots.txt'; "
        "if ((Invoke-WebRequest $url -UseBasicParsing -TimeoutSec 12).StatusCode -ne 200) {exit 1}; "
        r"& $env:SystemRoot\System32\curl.exe --fail --silent --show-error --max-time 12 -o NUL $url"
    )
    done = box.run(shell.command(script, box.private_tmp, background=False), text=True, timeout=35)
    assert done.returncode == 0, done.stderr


def test_running_server_picks_up_registry_path_updates(tmp_path, monkeypatch):
    from components.sandbox.sandbox import Unsandboxed

    installed = tmp_path / "new programs"
    installed.mkdir()
    (installed / "probe.cmd").write_text("@echo ready", encoding="ascii")
    box = Unsandboxed(tmp_path)
    original = shell.winreg.QueryValueEx

    def registry(key, name):
        if name == "Path":
            return str(installed), shell.winreg.REG_SZ
        return original(key, name)

    assert str(installed) not in os.environ["PATH"]
    monkeypatch.setattr(shell.winreg, "QueryValueEx", registry)
    done = box.run(shell.command("probe.cmd", box.private_tmp, background=False), text=True, timeout=15)
    assert done.returncode == 0 and done.stdout.strip() == "ready", done.stderr
    assert str(installed) not in os.environ["PATH"]


@pytest.mark.parametrize("existing", [True, False])
def test_installed_python_starts_beneath_a_private_engine_store(tmp_path, existing):
    import shutil
    from components.sandbox.sandbox import Sandbox
    from installation.install_folder import InstallFolder
    from operating_system import installation

    # The checkout interpreter normally lives in a system-readable directory.
    # Reproduce a signed installation's copy, publication and restricted launch.
    source = tmp_path / "source"
    app = source / "python"
    app.mkdir(parents=True)
    (source / "zero").mkdir()
    base = Path(sys.base_prefix)
    for path in (base / "python.exe", *base.glob("*.dll")):
        shutil.copy2(path, app)
    (app / "python._pth").write_text(f"{base / 'Lib'}\n{base / 'DLLs'}\n", encoding="utf-8")
    from dev.engine_fixture import describe
    describe(source, "0.8.0")
    store = InstallFolder(tmp_path / "cli profile/local/Zero")
    if existing:
        store.path.mkdir(parents=True, mode=0o700)
    with store.locked():
        generation = store.place(source, "0.8.0", copy=True)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    box = Sandbox(workspace, allow_network=True)
    environment = dict(box.env(), PATH=str(Path(os.environ["SystemRoot"]) / "System32"))
    result = box.run(
        [generation / installation.interpreter, "-I", "-B", "-c", "from pathlib import Path; print(42)"],
        timeout=10, text=True, env=environment,
    )
    assert not result.returncode and result.stdout.strip() == "42", (hex(result.returncode), result.stderr)


def test_missing_offline_executable_avoids_an_unrelated_toolchain_trial(tmp_path, monkeypatch):
    from operating_system.windows import profile

    monkeypatch.setattr(profile.shutil, "which", lambda command, **kw: None)
    monkeypatch.setattr(profile, "Process", lambda *a, **kw: pytest.fail("unexpected process"))
    assert profile.trial(tmp_path, ("git.exe",), container=True, deadline=float("inf")) == (
        "git.exe is unavailable on PATH."
    )


def test_private_files_created_during_a_command_stay_private(tmp_path):
    from components.sandbox.sandbox import Sandbox
    from operating_system import files
    from paths import ControlPaths

    control = ControlPaths(*(tmp_path / part for part in ("home", "run", "custody")))
    work = tmp_path / "workspace"
    for root in (*control, work):
        files.mkdir(root, 0o700)
    ordinary = tmp_path / "ordinary"
    files.mkdir(ordinary, 0o700)
    (ordinary / "visible").write_text("ordinary")
    command = """
import sys
from pathlib import Path
print("started", flush=True)
sys.stdin.readline()
print(Path(sys.argv[1], "visible").read_text())
for folder in sys.argv[2:]:
    for name in ("inherited", "sealed/new"):
        try:
            Path(folder, name).read_bytes()
        except PermissionError:
            continue
        raise RuntimeError("A new instance file was accessible")
"""
    box = Sandbox(work, allow_network=True, control_paths=control)
    argv = [sys.executable, "-I", "-B", "-c", command, ordinary, *control]
    proc = box.spawn(box.prepare(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE))
    try:
        assert proc.stdout.readline().strip() == b"started"
        for root in control:
            (root / "inherited").write_text("existing grant")
            files.mkdir(root / "sealed", 0o700)
            fd = files.open(root / "sealed/new", os.O_CREAT | os.O_WRONLY, 0o600)
            try:
                os.write(fd, b"protected")
            finally:
                files.close(fd)
        out, err = proc.communicate(input=b"continue\n", timeout=10)
        assert proc.returncode == 0 and out.strip() == b"ordinary", err
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(5)
    for root in control:
        assert (root / "sealed/new").read_bytes() == b"protected"



def test_workspace_navigation_exposes_drive_letters_without_opening_other_volumes(tmp_path):
    from components.files.service import FilesService

    reply = FilesService().list_message({"path": str(tmp_path)})
    assert reply["drives"] == os.listdrives()
    assert tmp_path.anchor.upper() in (drive.upper() for drive in reply["drives"])
    assert reply["breadcrumbs"][0]["path"] == tmp_path.anchor


@pytest.mark.parametrize("first_out", [0, 1])
def test_overlapping_worktree_read_views(tmp_path, first_out):
    from components.sandbox.sandbox import Sandbox
    from dev.native.sandbox_cases import linked_checkouts
    from operating_system import files
    from operating_system.windows import access
    from paths import ControlPaths

    control = ControlPaths(*(tmp_path / part for part in ("home", "run", "custody")))
    for folder in control:
        files.mkdir(folder, 0o700)
    trees = linked_checkouts(tmp_path, control)
    command = """
import sys
from pathlib import Path
def check():
    assert Path("tracked").read_text() == "base"
    try:
        Path(sys.argv[1], "tracked").read_bytes()
    except PermissionError:
        return
    raise AssertionError("Sibling checkout was readable")
check()
print("ready", flush=True)
sys.stdin.readline()
check()
Path("created").write_text("ok")
"""
    children = []
    try:
        for number, tree in enumerate(trees):
            box = Sandbox(tree.path, allow_network=True, control_paths=control,
                          managed_worktree=tree.to_dict())
            argv = [sys.executable, "-I", "-c", command, trees[1 - number].path]
            child = box.spawn(box.prepare(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         stderr=subprocess.PIPE))
            children.append(child)
            assert child.stdout.readline().strip() == b"ready", child.stderr.read()
        for index in (first_out, 1 - first_out):
            _, errors = children[index].communicate(input=b"go\n", timeout=15)
            assert children[index].returncode == 0, errors
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.wait(5)
    assert not access._read_fences and not access._views
    for tree in trees:
        assert Path(tree.path, "created").read_text() == "ok"


@pytest.mark.parametrize("read_only", [False, True])
@pytest.mark.parametrize("allow_network", [True, False])
def test_python_private_directories_respect_write_roots(tmp_path, read_only, allow_network):
    from components.sandbox.sandbox import Sandbox
    from operating_system import files
    from dev.native.sandbox_cases import attempt_files

    workspace = tmp_path / "workspace"
    files.mkdir(workspace, 0o700)
    outside = tmp_path / "private"
    outside.mkdir(mode=0o700)
    box = Sandbox(workspace, read_only=read_only, allow_network=allow_network)
    roots = [box.private_tmp()] if read_only else [box.private_tmp(), workspace]
    denied = [outside / "blocked", tmp_path / "blocked"]
    if read_only:
        denied.append(workspace / "blocked")
    attempt_files(box, [(name, "write", "denied") for name in denied])
    script = """
import os, sys, tempfile
from pathlib import Path
temp = Path(sys.argv[1])
assert all(Path(os.environ[name]) == temp for name in ("TEMP", "TMP", "TMPDIR"))
assert Path(tempfile.gettempdir()) == temp
for root in map(Path, sys.argv[1:]):
    first = Path(tempfile.mkdtemp(dir=root))
    (first / "example").write_text("content")
    assert list(first.iterdir()) == [first / "example"]
    (first / "example").unlink()
    first.rmdir()
    with tempfile.TemporaryDirectory(dir=root) as second:
        (Path(second) / "another").write_text("content")
    assert not Path(second).exists()
"""
    # Standard child Python loads the directory policy via site. The earlier
    # negative control runs isolated (-I), with no child customization at all.
    result = box.run([sys.executable, "-c", script, *roots], text=True, timeout=15)
    assert result.returncode == 0, result.stderr
    assert not any(path.exists() for path in denied)


@pytest.mark.parametrize("shares", [False, True])
@pytest.mark.parametrize("transport", ["git", "curl"])
def test_confined_schannel_and_git_with_host_reads(user_tree, shares, transport):
    from components.sandbox.sandbox import Sandbox
    from paths import ControlPaths

    control = ControlPaths(*(user_tree / folder for folder in ("instance", "socket", "keys")))
    for directory in (*control, user_tree / "work"):
        operating_system.files.mkdir(directory, 0o700)
    skills = control.home / "skills"
    skills.mkdir()
    outside = user_tree / "ordinary"
    operating_system.files.mkdir(outside, 0o700)
    (outside / "file").write_text("untouched")
    (control.home / "state").write_text("private")
    box = Sandbox(user_tree / "work", read_only=not shares, allow_network=True,
                  control_paths=control, shown=[skills] if shares else [])

    def command(text):
        result = box.run(shell.command(text, box.private_tmp, background=False), timeout=45, text=True)
        assert result.returncode == 0, (result.returncode, result.stderr[:500], result.stdout[:500])
        return result.stdout

    # No credentials. The requests read a public resource and advertised Git HEAD.
    if transport == "git":
        git = command(r"""
$env:GIT_TERMINAL_PROMPT = 0
git -c credential.helper= ls-remote https://github.com/actions/checkout.git HEAD
if ($LASTEXITCODE) {exit $LASTEXITCODE}
gh version
""")
        assert "HEAD" in git and "gh version" in git
        return
    response = command(r"""
$ErrorActionPreference = "Stop"
& $env:SystemRoot\System32\curl.exe --fail --silent --show-error --max-time 20 -o "$env:TEMP\robots" -w "%{http_code}" https://github.com/robots.txt
if ($LASTEXITCODE) {exit $LASTEXITCODE}
if (!(Test-Path -LiteralPath "$env:TEMP\robots")) {exit 32}
if (Test-Path ..\instance\state -ErrorAction Ignore) {exit 33}
try {[IO.File]::WriteAllText((Join-Path ([Environment]::CurrentDirectory) '..\ordinary\file'), 'changed'); exit 34} catch {}
Write-Output OK
""")
    assert "200" in response and "OK" in response, response
    assert (outside / "file").read_text() == "untouched"


def test_file_workers_remain_readable_under_parallel_acl_changes(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    import threading
    from components.sandbox.sandbox import Sandbox
    from components.files.tool import read_file
    from operating_system.windows import access
    from paths import ControlPaths

    root = tmp_path / "repo"
    profile = tmp_path / "ordinary"
    for path in (root, profile):
        operating_system.files.mkdir(path, 0o700)
    (root / "file").write_text("inside")
    ordinary = profile / "outside"
    ordinary.write_text("outside")
    control = ControlPaths(*(tmp_path / part for part in ("home", "run", "custody")))
    for directory in control:
        operating_system.files.mkdir(directory, 0o700)
        (directory / "sealed").write_text("private")
    skills = control.home / "skills"
    skills.mkdir()
    (skills / "guide").write_text("share")
    start = threading.Barrier(4, timeout=20)

    def read(index):
        shared = bool(index % 2)
        box = Sandbox(root, read_only=index < 2, control_paths=control, allow_network=True,
                      shown=[skills] if shared else [])
        start.wait()
        for path, value in ((root / "file", "inside"), (ordinary, "outside"),
                            (skills / "guide", "share" if shared else None),
                            (control.home / "sealed", None), (root / "file", "inside")):
            result = read_file(str(path), sandbox=box)
            if value:
                assert result == "1→" + value, result
            else:
                assert "1→" not in result, result
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(read, range(4)))
    assert not access._read_fences and not access._views


@pytest.mark.parametrize("private", [False, True])
def test_restart_recovers_abandoned_instance_and_shared_read_fences(tmp_path, private):
    from contextlib import ExitStack
    from operating_system.windows import access

    home = tmp_path / "instance"
    if private:
        operating_system.files.mkdir(home, 0o700)
    else:
        home.mkdir()
    shared = home / "skills"
    shared.mkdir()
    code = """
import sys, os
from pathlib import Path
from contextlib import ExitStack
sys.path.insert(0, sys.argv[1])
from operating_system.windows import access
held = ExitStack()
with access.acl_writer():
    first, second = access.view_groups()[:2]
    access.read_fence(held, Path(sys.argv[3]), (first,))
    access.read_fence(held, Path(sys.argv[3]), (second,))
    access.read_fence(held, Path(sys.argv[2]))
os._exit(42)
"""

    def shape(path):
        with access.permissions(path) as (descriptor, acl):
            return access.protected_acl(descriptor), sorted(
                (kind, flags, access.api.sid_text(entry + 8))
                for _, kind, flags, entry in access.entries(acl)
            )

    original = [shape(p) for p in (home, shared)]
    assert original[0][0] == private and not original[1][0]
    result = subprocess.run([sys.executable, "-I", "-c", code, Path(access.__file__).parents[2], home, shared])
    assert result.returncode == 42 and not access._read_fences
    for path in home, shared:
        protected, rules = shape(path)
        assert protected and any(kind == access.ALLOW_CALLBACK for kind, *_ in rules)
    for _ in range(2):
        with ExitStack() as again:
            with access.acl_writer():
                access.read_fence(again, shared, access.view_groups()[:2])
                access.read_fence(again, home)
        assert [shape(p) for p in (home, shared)] == original
        assert not access._read_fences


def test_abandoned_read_view_recognition_refuses_unrelated_conditions():
    from operating_system.windows import access, api

    first, second = access.view_groups()[:2]
    for views in ((), ((first,),), ((first, second),), ((first,), (second,))):
        assert access.fence_pattern().fullmatch(access.local_condition(views).rstrip(b"\0"))
    assert not access.fence_pattern().fullmatch(access.local_condition(((api.user_sid(),),)).rstrip(b"\0"))


@pytest.mark.parametrize("mode", MODES)
def test_offline_readers_open_a_private_sibling_document_and_keep_control_paths_sealed(tmp_path, mode):
    from components.files.tool import read_file
    from components.sandbox.sandbox import Sandbox, Unsandboxed
    from paths import ControlPaths

    control = ControlPaths(*(tmp_path / part for part in ("home", "run", "custody")))
    project, ordinary = tmp_path / "project", tmp_path / "documents"
    for directory in (*control, ordinary, project):
        operating_system.files.mkdir(directory, 0o700)
        (directory / "report.csv").write_bytes(b"name,total\norders,120\n")
    box = (Unsandboxed(project, control_paths=control) if mode == "full"
           else Sandbox(project, read_only=mode == "readOnly", allow_network=True, control_paths=control))
    report = ordinary / "report.csv"
    result = read_file(mode="inspect", path=str(report), sandbox=box)
    assert not result.failed and result.fields["media_type"] == "text/csv", result
    part = read_file(mode="text", path=str(Path("..") / "documents" / report.name), sandbox=box)
    assert not part.failed and "orders,120" in part.text, part
    for directory in control:
        sealed = str(directory / report.name)
        assert read_file(mode="inspect", path=sealed, sandbox=box).failed
        assert read_file(mode="text", path=sealed, sandbox=box).failed
    assert report.read_bytes() == b"name,total\norders,120\n"


@pytest.mark.parametrize("expression", [
    "$r = curl.exe --fail --silent --show-error --max-time 20 $uri",
    "$r = Invoke-RestMethod $uri",
    "if ($true) { $r = (curl.exe --fail --silent --max-time 20 $uri | Out-String) }",
])
def test_confined_assignment_and_compound_schannel_requests(user_tree, expression):
    from components.sandbox.sandbox import Sandbox

    box = Sandbox(user_tree, allow_network=True)
    text = ("$ErrorActionPreference = 'Stop'; $uri = 'https://github.com/robots.txt'; " +
            expression + "; if (-not $r) {exit 1}; Write-Output 'downloaded'")
    command = shell.command(text, box.private_tmp, background=False)
    assert command.script.system_tls
    result = box.run(command, timeout=45, text=True)
    assert result.returncode == 0 and "downloaded" in result.stdout, (result.stderr, result.stdout[:240])


def test_schannel_profile_is_selected_by_invocation_not_quoted_data():
    assert shell.system_tls("$r = curl.exe $uri")
    assert shell.system_tls("$body = Invoke-RestMethod $uri")
    assert shell.system_tls("""$body = & "C:\\Program Files\\curl.exe" $uri""")
    assert shell.system_tls("Get-Date; $r=$(iwr $uri)")
    for script in ("$literal = 'curl.exe'", "echo 'a; irm $uri'", "# try curl.exe\nGet-Date",
                   "git status | Write-Output", "Write-Output curl.exe", "Get-Content ordinary"):
        assert not shell.system_tls(script)


def test_offline_commands_do_not_depend_on_git_and_still_require_isolation(monkeypatch):
    from operating_system.contracts import HostProfile
    from operating_system.windows import profile

    programs = []

    def trial(folder, argv, *, container, plan=None, **kwargs):
        if container:
            programs.append(argv[0])
            if argv[0] == "git.exe":
                return "NUL unavailable"
        return ""

    monkeypatch.setattr(profile, "trial", trial)
    try:
        caps = profile.capabilities()
        assert caps.networks == ("off", "on")
        assert programs == [sys.executable, shell.executable()]
        assert "NUL unavailable" in profile.offline_git_problem()
        monkeypatch.setattr(operating_system, "probe", lambda: HostProfile("Windows", "PowerShell", caps))
        assert operating_system.offline_interpreter_problem("workspace") is None
        assert operating_system.offline_interpreter_problem("full")
        monkeypatch.setattr(profile, "trial", lambda *a, container, plan=None, **kw:
                            "shell unavailable" if container and not plan else "")
        caps = profile.capabilities()
        assert caps.networks == ("on",)
        assert "shell unavailable" in caps.network_problem
        assert operating_system.offline_interpreter_problem("workspace") is None
        monkeypatch.setattr(profile, "check_access", lambda folder, container=False: "unsafe" if container else "")
        caps = profile.capabilities()
        assert caps.networks == ("on",)
        assert "unsafe" in operating_system.offline_interpreter_problem("readOnly")
    finally:
        profile.offline_interpreter_problem.cache_clear()


@pytest.mark.parametrize("prefix", ["mingw64", "ucrt64", "clangarm64"])
def test_git_runtime_uses_the_private_installation_layout(tmp_path, prefix):
    from operating_system.windows import profile

    launcher = tmp_path / "cmd/git.exe"
    worker = tmp_path / prefix / "bin/git.exe"
    for binary in (launcher, worker):
        binary.parent.mkdir(parents=True)
        binary.touch()
    assert set(profile.git_runtime(launcher)) == {launcher.parent, worker.parent}


def test_offline_user_git_gets_its_runtime_but_no_sibling_programs(user_tree, monkeypatch):
    import shutil
    from operating_system.windows import access, api, profile
    from components.sandbox.sandbox import Sandbox

    git = Path(shutil.which("git.exe"))
    original = git.parent.parent
    helpers = subprocess.check_output([git, "--exec-path"], text=True, timeout=10).strip()
    distribution = Path(helpers).resolve().parents[1] / "bin"
    assert distribution.joinpath("git.exe").is_file(), git
    install = user_tree / "Programs/Git"
    cmd = install / "cmd"
    binary = install / distribution.relative_to(original)
    cmd.mkdir(parents=True)
    binary.mkdir(parents=True)
    shutil.copyfile(original / "cmd/git.exe", cmd / "git.exe")
    for program in [distribution / "git.exe", *distribution.glob("*.dll")]:
        shutil.copyfile(program, binary / program.name)
    sibling = install.parent / "secret"
    sibling.write_text("private")

    def trustees(path):
        with access.permissions(path) as (_, acl):
            return sorted(api.sid_text(entry + 8) for _, _, _, entry in access.entries(acl))

    paths = (cmd, cmd / "git.exe", binary, binary / "git.exe", sibling)
    original_acl = [trustees(path) for path in paths]
    assert not any("S-1-15-2-1" in row for row in original_acl)
    # A system Git that cannot open the Windows NUL device is a tool-specific
    # limitation. The identical private copy must still reach that same binary.
    baseline = profile.offline_git_problem()
    assert baseline is None or "/dev/null" in baseline, baseline
    print("Git for Windows inside AppContainer:", "NUL unavailable" if baseline else "version confirmed")
    monkeypatch.setenv("PATH", str(cmd) + os.pathsep + os.environ["PATH"])
    assert shutil.which("git.exe") == str(cmd / "git.exe")
    assert profile.offline_git_problem() == baseline
    assert [trustees(path) for path in paths] == original_acl
    repo = user_tree / "project"
    operating_system.files.mkdir(repo, 0o700)
    assert operating_system.probe().sandbox.blocks_network
    box = Sandbox(repo, allow_network=False, read_only=True)
    command = shell.command(
        f"if (Test-Path -LiteralPath '{sibling}' -ErrorAction SilentlyContinue) {{exit 2}}\n"
        "Write-Output (Get-Command git.exe).Source\ngit.exe --version",
        box.private_tmp, background=False,
    )
    result = box.run(command, timeout=30, text=True)
    assert str(cmd / "git.exe").lower() in result.stdout.lower(), result
    if baseline:
        assert "/dev/null" in result.stderr, result
    else:
        assert result.returncode == 0 and "git version" in result.stdout, result
    assert [trustees(path) for path in paths] == original_acl


def test_ungrantable_git_on_path_does_not_disable_an_offline_shell(user_tree, monkeypatch):
    from operating_system.windows import access
    from components.sandbox.sandbox import Sandbox

    git = user_tree / "readonly/git.exe"
    git.parent.mkdir()
    git.touch()
    project = user_tree / "project"
    project.mkdir()
    monkeypatch.setenv("PATH", str(git.parent) + os.pathsep + os.environ["PATH"])
    denied = []
    change = access.change

    def refuse_git(path, identities, mode, rights):
        if path == git:
            denied.append((mode, rights))
            raise PermissionError("Only the installer can grant access")
        return change(path, identities, mode, rights)

    monkeypatch.setattr(access, "change", refuse_git)
    box = Sandbox(project, allow_network=False, read_only=True)
    command = shell.command("Write-Output ready", box.private_tmp, background=False)
    result = box.run(command, timeout=30, text=True)
    assert denied == [(access.GRANT_ACCESS, access.READ_EXECUTE)]
    assert result.returncode == 0 and "ready" in result.stdout, result


def test_native_trial_errors_prefer_utf8_then_the_active_windows_code_page():
    from operating_system.windows import profile

    assert profile.trial_error("Échec".encode("utf-8")) == "Échec"
    assert profile.trial_error("Échec".encode("mbcs", errors="replace")) == (
        "Échec".encode("mbcs", errors="replace").decode("mbcs")
    )
