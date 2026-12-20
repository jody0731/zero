"""Exercise the shipping tools from command preparation through process cleanup."""

import subprocess
import threading
from pathlib import Path
import sys

import pytest

import operating_system
from components.files.tool import edit_file, read_file, write_file
from components.sandbox.sandbox import Sandbox, SandboxError
from components.shell.tool import run_command


LIMITS = {"command_output_kept_chars": 500_000, "command_foreground_seconds": 15}


@pytest.mark.parametrize("network", ["on", "off"])
def test_host_views_and_isolated_readers_use_the_bound_instance(tmp_path, monkeypatch, network):
    from components.sandbox.sandbox import Outside, Unsandboxed
    from paths import ControlPaths

    control = ControlPaths(*(tmp_path / name for name in ("state", "socket", "keys")))
    for directory in control:
        directory.mkdir()
    shares = (control.home / "skills", control.home / "attachments" / "session")
    for directory in shares:
        directory.mkdir(parents=True)
    ordinary = tmp_path / ".one"
    ordinary.mkdir()
    monkeypatch.setenv("ZERO_HOME", str(ordinary))
    monkeypatch.setenv("ZERO_CUSTODY_DIR", str(ordinary))
    options = dict(control_paths=control, shown=shares, allow_network=network == "on")
    confined = Sandbox(tmp_path, **options)
    for box in (confined, Sandbox(tmp_path, read_only=True, **options)):
        plan = box.mount_plan()
        assert plan.network == network and set(plan.hidden) == set(control)
        assert set(plan.readable) == set(shares)
    for box in (Unsandboxed(tmp_path, **options),
                Outside(tmp_path, confined, allow_network=network == "on")):
        plan = box.mount_plan()
        assert plan.network == network and plan.write_roots is None
        assert not (plan.hidden or plan.early_covers or plan.protected or plan.shown or plan.custody)
        reader = box.mount_plan(mode="readOnly", network="off", work_dir=tmp_path / "reader")
        assert set(reader.hidden) == set(control)
        assert set(reader.readable) == set(shares)
        assert reader.writable == () and reader.network == "off"


@pytest.mark.parametrize("admitted", [False, True])
def test_project_instructions_follow_pinned_native_directories(tmp_path, admitted):
    from components.prompt import instructions
    from components.sandbox.sandbox import admit_workspace

    repo = tmp_path.resolve() / "project Ω"
    workspace = repo / "sub"
    workspace.mkdir(parents=True)
    (repo / ".git").mkdir()
    (repo / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    (repo / "ZERO.md").write_text("Root instructions")
    (workspace / "ZERO.md").write_text("Nested instructions")
    config = instructions.Instructions(project=True)
    admission = admit_workspace(workspace) if admitted else None
    pin = instructions.pin_workspace(workspace, admitted=admission)
    assert pin.root == repo and pin.root_identity and pin.identity
    assert instructions.project_root(Path(workspace.anchor)) is None
    found = instructions.read(config, workspace, 4000, pinned=pin)
    assert found.project == [repo / "ZERO.md", workspace / "ZERO.md"]
    assert found.text.index("Root instructions") < found.text.index("Nested instructions")
    workspace.rename(repo / "old")
    workspace.mkdir()
    (workspace / "ZERO.md").write_text("Replacement")
    stale = instructions.read(config, workspace, 4000, pinned=pin)
    assert stale.project_file is None and not stale.text


def test_workspace_command_and_file_round_trip(tmp_path):
    # Use an ordinary user-owned workspace on every runner. The Windows runner
    # gives pytest's own 0700 folders to Administrators, tested separately.
    workspace = tmp_path / "workspace"
    operating_system.files.mkdir(workspace, 0o700)
    box = Sandbox(workspace, allow_network=True)
    profile = operating_system.probe()
    path = "task Ω.txt"
    if not profile.sandbox.modes:
        with pytest.raises(SandboxError):
            write_file(path, "content", sandbox=box)
        assert not (workspace / path).exists()
        return
    created = write_file(path, "before\n", sandbox=box)
    assert created.startswith("Created "), created
    assert read_file(path, sandbox=box) == "1→before"
    nested = write_file("sub/tree/item.txt", "item", sandbox=box)
    assert nested.startswith("Created "), nested
    assert (workspace / "sub/tree/item.txt").read_text() == "item"
    changed = edit_file(path, "before", "after Ω", sandbox=box)
    assert changed.startswith("Edited "), changed
    command = ("Get-Content -Encoding UTF8 " if profile.dialect == "powershell" else "cat ")
    result = run_command(f"{command}'{path}'", sandbox=box, limits=LIMITS)
    assert result.fields["exit_code"] == 0 and "after Ω" in result.text, result
    failed = run_command("exit 17", sandbox=box, limits=LIMITS)
    assert failed.failed and failed.fields["exit_code"] == 17
    assert not list(Path(box.private_tmp()).glob("*.ps1"))
    reader = Sandbox(workspace, allow_network=True, read_only=True)
    denied = write_file(path, "other", sandbox=reader)
    assert denied.startswith("Not changed:"), denied
    assert (workspace / path).read_bytes() == "after Ω\n".encode()


def test_duplex_command_channel(tmp_path):
    box = Sandbox(tmp_path, allow_network=True)
    argv = [sys.executable, "-I", "-c", """
import sys
sys.stderr.buffer.write(b'x' * 200000)
sys.stderr.flush()
for line in sys.stdin.buffer:
    sys.stdout.buffer.write(line)
    sys.stdout.flush()
"""]

    # Communicate over the production spawn pipes, with the first frame
    # acknowledged before sending the second, even under stderr pressure.
    spec = box.prepare(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if not operating_system.probe().sandbox.modes:
        with pytest.raises(SandboxError):
            box.spawn(spec)
        return

    proc = box.spawn(spec)
    timer = threading.Timer(20, proc.kill)
    errors = []
    drain = threading.Thread(target=lambda: errors.append(proc.stderr.read()))
    timer.start()
    drain.start()
    try:
        with proc.stdin, proc.stdout:
            for frame in (b"x" * 200000, b"end"):
                data = memoryview(frame + b"\n")
                while data:
                    count = proc.stdin.write(data)
                    assert count
                    data = data[count:]
                proc.stdin.flush()
                assert proc.stdout.readline() == frame + b"\n"
        assert proc.wait(timeout=10) == 0
        assert proc.returncode is not None
    finally:
        timer.cancel()
        timer.join()
        if proc.returncode is None:
            proc.kill()
            proc.wait()
        drain.join(5)
        proc.stderr.close()
    assert errors == [b"x" * 200000]


def test_offline_reader_gets_only_staged_input(tmp_path):
    from components.files.reader_worker import run_worker

    box = Sandbox(tmp_path, allow_network=True)
    source = tmp_path / "input.txt"
    source.write_bytes(b"reader input")
    request = {"path": str(source), "op": "read_part"}
    if operating_system.offline_interpreter_problem("readOnly"):
        with pytest.raises(SandboxError):
            run_worker(box, request, authorized_input=True)
    else:
        result = run_worker(box, request, authorized_input=True)
        assert result["ok"] and result["text"] == "1→reader input", result
    assert source.read_bytes() == b"reader input"


def test_desktop_helper_commands_pass_user_data_separately():
    import subprocess

    from operating_system import audio, clipboard

    content = 'hello Ω "$words"\nnew line'
    seen = []

    def intercept(argv, **options):
        assert content not in " ".join(argv)
        seen.append(options.get("input"))
        return subprocess.CompletedProcess(argv, 0, content.encode())

    env = {"WAYLAND_DISPLAY": "test"}
    assert clipboard.copy(content, None, env, str, intercept)
    assert clipboard.paste(env, str, intercept) == content
    assert seen == [content.encode(), None]
    recorder, path = audio.capture_binary(str)
    assert recorder in audio.CAPTURE_BINARIES
    assert "16000" in audio.capture_command(recorder, path)
    for name in audio.PLAYBACK_BINARIES:
        assert audio.playback_command(name, name, "a clip.wav")[-1] == "a clip.wav"


def test_git_worktree_inventory(tmp_path):
    import subprocess

    from components.worktrees.git_state import collect_git_state

    subprocess.run(["git", "init", "-b", "sample"], check=True, cwd=tmp_path, capture_output=True)
    fresh = collect_git_state(tmp_path)
    assert fresh["branch"] == "sample" and not fresh["dirty"], fresh
    (tmp_path / "change Ω.txt").write_bytes(b"contents")
    assert collect_git_state(tmp_path)["changed_files"] == ["change Ω.txt"]


def test_workspace_picker_retains_the_host_anchor_and_exact_ancestor_paths(tmp_path):
    from components.files.service import FilesService

    folder = tmp_path.resolve() / "review notes" / "Ω"
    folder.mkdir(parents=True)
    reply = FilesService().list_message({"path": str(folder)})
    crumbs = reply["breadcrumbs"]
    assert crumbs[0] == {"name": folder.anchor, "path": folder.anchor}
    assert [Path(item["path"]) for item in crumbs] == [*reversed(folder.parents), folder]
    assert [item["name"] for item in crumbs[-2:]] == ["review notes", "Ω"]
    assert crumbs[-2]["path"] == reply["parent"]
    assert crumbs[-1]["path"] == reply["path"]


def test_workbench_file_and_git_index(tmp_path):
    import subprocess

    from components.worktrees.checkout import Checkout
    from components.worktrees.diff import Changes, Comparison
    from paths import Paths

    workspace = tmp_path.resolve() / "work"
    workspace.mkdir()
    subprocess.run(["git", "init", "-b", "sample"], check=True, cwd=workspace, capture_output=True)
    name = "change Ω.txt"
    target = workspace / name
    target.write_bytes(b"before\r\n")
    editor = Checkout(workspace, Paths())
    assert [row["name"] for row in editor.tree()["entries"]] == [name]
    file = editor.read(name)
    assert file["text"] == "before\r\n"
    editor.save(name, file["revision"], "after Ω\r\n")
    assert target.read_bytes() == "after Ω\r\n".encode()
    with pytest.raises(ValueError, match="changed"):
        editor.save(name, file["revision"], "stale")
    working = Changes(editor, Comparison("unstaged"))
    change = working.preview()
    assert change["files"] == [name] and "+after Ω" in change["hunks"][0]
    working.stage(name, change["revision"], 0)
    staged = Changes(editor, Comparison("staged"))
    current = staged.preview()
    assert current["files"] == [name] and not working.preview()["files"]
    staged.stage(name, current["revision"], 0)
    assert working.preview()["files"] == [name] and not staged.preview()["files"]


def test_environment_facts_follow_the_command_engine(tmp_path):
    import operating_system
    from components.sandbox.sandbox import Sandbox, Unsandboxed

    caps = operating_system.probe().sandbox
    box = Sandbox(tmp_path, allow_network=False)
    line = box.environment_line()
    assert box.private_tmp() in line
    actual = Unsandboxed(tmp_path, allow_network=False).environment_line()
    assert (caps.unavailable("full", "off") or caps.engine) in actual
    if caps.engine != "bwrap":
        assert caps.engine in line and "/tmp included" not in line and "bwrap" not in actual
        assert "loopback of its own" not in line and "ps there" not in line
