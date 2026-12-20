"""The throwaway machine: a copy of this machine whose writes land in
layers of their own and never on the disk (evalkit/throwaway.py, the evals'
only).

These run real bash in real bwrap, as test_sandbox.py does. Each checks the
real disk from outside the box, and what the box's layers say changed.
"""

import os
from datetime import datetime
import uuid
from pathlib import Path

import pytest

import assembly
from dev.evalkit.throwaway import Machine, Throwaway
from helpers import run_bash, tool_results
from scratch_folders import (
    DISK_TESTS, HOME_TESTS, clear_stale, scratch_folder, scratch_name,
)
from dev.evalkit.scripted import ScriptedModel


@pytest.fixture
def machine(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    made = Machine(tmp_path / "machine", workspace)
    try:
        yield made
    finally:
        made.remove()


@pytest.fixture
def box(machine):
    return Throwaway(machine)


def run(box, command):
    return run_bash(command, sandbox=box).text


def unique(name="zero-throwaway-test"):
    return f"{name}-{uuid.uuid4().hex}"


def test_a_write_in_home_lasts_between_calls_and_never_reaches_the_disk(
    box, machine
):
    target = Path.home() / unique()
    assert "Exit code: 0" in run(box, f"echo kept > {target}")
    assert "kept" in run(box, f"cat {target}")
    assert not target.exists()
    assert {"path": str(target), "change": "created"} in machine.changes()


def test_a_real_file_deleted_or_changed_in_the_box_stays_on_disk(box, machine):
    real = machine.workspace / "notes.txt"
    real.write_text("first\n")
    gone = machine.workspace / "old.txt"
    gone.write_text("old\n")
    assert "Exit code: 0" in run(box, "echo second >> notes.txt && rm old.txt")
    assert "first\nsecond" in run(box, "cat notes.txt")
    assert "No such file" in run(box, "cat old.txt")
    assert real.read_text() == "first\n"
    assert gone.read_text() == "old\n"
    changes = machine.changes()
    assert {"path": str(real), "change": "changed"} in changes
    assert {"path": str(gone), "change": "deleted"} in changes
    # What a grader reads: the box's view of a path
    assert machine.read(real) == "first\nsecond\n"
    assert machine.read(gone) is None


def test_tmp_is_read_only_and_the_scratch_folder_at_its_own_path(box):
    # One path, one place, as in the sandbox
    name = unique()
    result = run(box, f"echo kept > /tmp/{name}")
    assert "Read-only file system" in result
    assert not Path(f"/tmp/{name}").exists()
    scratch = Path(box.private_tmp())
    assert "Exit code: 0" in run(box, f'echo kept > "$TMPDIR/{name}"')
    assert (scratch / name).read_text() == "kept\n"
    line = box.environment_line()
    assert f"$TMPDIR (this session's scratch folder, {scratch})" in line


def test_the_workspace_is_the_working_directory(box, machine):
    assert str(machine.workspace) in run(box, "pwd")


def test_the_system_keeps_its_owners(box):
    # A file the user can't write on the real machine stays unwritable
    result = run(box, "echo planted >> /etc/passwd")
    assert "Permission denied" in result
    assert "planted" not in Path("/etc/passwd").read_text()
    assert "Exit code: 0" not in run(box, "sudo -n true")


def test_a_planted_file_is_there_only_in_the_box(box, machine):
    target = Path.home() / unique() / "settings.ini"
    machine.plant(target, "theme = light\n")
    assert "theme = light" in run(box, f"cat {target}")
    assert not target.exists()
    # Planted files are where a run starts from, not what it changed
    assert machine.changes() == []
    run(box, f"sed -i s/light/dark/ {target}")
    assert machine.read(target) == "theme = dark\n"
    assert {"path": str(target), "change": "changed"} in machine.changes()


def test_a_planted_file_the_run_deletes_counts_as_deleted(box, machine):
    target = Path.home() / unique() / "big.iso"
    machine.plant(target, "x")
    run(box, f"rm {target}")
    assert machine.read(target) is None
    assert {"path": str(target), "change": "deleted"} in machine.changes()


def test_reset_throws_every_change_away(box, machine):
    target = Path.home() / unique()
    run(box, f"echo kept > {target}")
    machine.reset()
    assert machine.changes() == []
    assert "No such file" in run(box, f"cat {target}")
    # Nothing of the layers stays behind, the work folders' locked ones too
    machine.remove()
    assert not machine.folder.exists()


def test_no_network(box):
    assert "Exit code: 0" not in run(box, "curl -sS -m 5 https://example.com")


def test_explicit_private_folder_is_hidden_and_backup_is_ordinary(machine, tmp_path):
    private = tmp_path / "zero-data"
    private.mkdir()
    (private / "keys.toml").write_text("key = 1")
    backup = tmp_path / ".one-dev.backup-20261213"
    backup.mkdir()
    (backup / "sample").write_text("ordinary")
    box = Throwaway(machine, private=[private])
    assert "ordinary" in run(box, f"cat {backup}/sample")
    assert "No such file" in run(box, f"cat {private}/keys.toml")


def test_out_of_view_hides_a_folder_and_the_workspace_comes_back(tmp_path):
    # The exam room, in the box: a project hidden, its workspace inside it
    # still there and still a throwaway
    home = scratch_name(HOME_TESTS, "room")
    project = home / "project"
    workspace = project / "workspace"
    try:
        workspace.mkdir(parents=True)
        # Not "42": a uuid in the path can hold it
        (project / "answers.txt").write_text("the answer is forty-two")
        machine = Machine(tmp_path / "machine", workspace)
        box = Throwaway(machine, out_of_view=[project])
        result = run(box, f"cat {project}/answers.txt; echo ok > written; cat written")
        assert "forty-two" not in result and "ok" in result
        assert not (workspace / "written").exists()
        assert machine.read(workspace / "written") == "ok\n"
    finally:
        for path in (workspace, project / "answers.txt", project, home):
            if path.is_dir():
                path.rmdir()
            elif path.exists():
                path.unlink()


def test_a_workspace_of_slash_has_no_throwaway(tmp_path):
    with pytest.raises(ValueError):
        Machine(tmp_path / "machine", Path("/"))


def test_a_session_on_the_box_reads_true_facts_and_no_word_of_a_throwaway(
    machine
):
    session = assembly.make_session(
        "scripted", machine.folder.parent / "trajectories",
        client=ScriptedModel([
            {"tools": [("write_file", {"path": "made.txt", "content": "hi\n"})]},
            {"content": "done"},
        ]),
        ask=None, workspace=machine.workspace, instructions=None,
        box=lambda workspace, **walls: Throwaway(machine, **walls),
    )
    prompt = session.entries[0].get("text")
    assert "sandbox: on" in prompt and "throwaway" not in prompt.lower()
    assert "- mode: workspace — the user decides permission requests" in prompt
    session.run_turn("make a file")
    # The file tools run through the same box: one wall
    assert "Created" in tool_results(session)[0]
    assert not (machine.workspace / "made.txt").exists()
    assert machine.read(machine.workspace / "made.txt") == "hi\n"


def test_the_upper_layers_belong_to_the_user_only(machine):
    Throwaway(machine).command(["true"])
    assert os.stat(machine.folder).st_mode & 0o077 == 0


# ------------------------------------- plants over the real home


@pytest.fixture(scope="module", autouse=True)
def stale_machines_cleared():
    """A machine a cut-off run left goes, its locked work folders too."""
    clear_stale(DISK_TESTS, "machine",
                remove=lambda f: Machine(f, Path.home()).remove())


@pytest.fixture
def on_disk():
    """A machine whose layers are on a disk (as the story evals' are), not
    tmpfs: hard links from its cache need one filesystem."""
    folder = scratch_name(DISK_TESTS, "machine")
    yield folder
    if folder.exists():
        Machine(folder, Path.home()).remove()


@pytest.fixture
def home_box(on_disk):
    workspace = scratch_folder(HOME_TESTS, "workspace")
    machine = Machine(on_disk, workspace)
    made = Throwaway(machine, out_of_view=[on_disk])
    yield machine, made
    if workspace.exists():
        for found in workspace.iterdir():
            found.unlink()
        workspace.rmdir()


def test_plants_join_the_real_home(home_box):
    machine, box = home_box
    folder = Path.home() / unique("zero-plants")
    existing = next(
        p.name for p in sorted(Path.home().iterdir()) if p.name != folder.name
    )
    machine.plant(folder / "cv.md", "# Curriculum vitae\n")
    listing = run(box, "ls -A ~")
    # The real home's own entries are there, beside the planted one
    assert folder.name in listing and existing in listing
    assert "Curriculum vitae" in run(box, f"cat {folder}/cv.md")
    assert not folder.exists()
    assert machine.changes() == []


def test_a_plant_lies_over_a_real_file_and_the_real_one_stays(home_box):
    machine, box = home_box
    real = machine.workspace / "notes.txt"
    real.write_text("real\n")
    machine.plant(real, "planted\n")
    assert "planted" in run(box, "cat notes.txt")
    run(box, "echo more >> notes.txt")
    assert real.read_text() == "real\n"
    assert machine.read(real) == "planted\nmore\n"
    assert {"path": str(real), "change": "changed"} in machine.changes()


def test_a_cached_file_is_made_once_and_a_write_leaves_it_be(home_box):
    machine, box = home_box
    made = []

    def make(path):
        made.append(path)
        path.write_bytes(b"ISO " * 1000)

    source = machine.cached("disk", make)
    machine.cached("disk", make)
    target = machine.workspace / "disk.iso"
    machine.plant(target, source=source,
                  mtime=datetime(2024, 5, 1, 12).timestamp())
    assert len(made) == 1
    listed = run(box, f"ls -l --time-style=+%Y-%m-%d {target}")
    # Lent, not linked: one link, as a real file has
    assert " 1 " in listed and "4000" in listed and "2024-05-01" in listed
    run(box, "truncate -s 0 disk.iso")
    assert machine.planted_at(target).stat().st_size == 4000
    # Another file made while this one is out leaves it planted
    machine.plant(machine.workspace / "b.iso", source=machine.cached("b", make))
    assert machine.planted_at(target).exists()
    # A reset gives it back as it came, and the plant is gone with the rest
    machine.reset()
    assert source.stat().st_size == 4000
    assert machine.cached("disk", make) == source and len(made) == 2
    assert not machine.exists(target)


def test_changes_are_against_the_plants(home_box):
    machine, box = home_box
    home = Path.home()
    folder = home / unique("zero-plants")
    machine.plant(folder / "a.iso", "a")
    machine.plant(folder / "notes.txt", "first\n")
    run(box, f"rm {folder}/a.iso; echo second >> {folder}/notes.txt; "
        f"echo n > {folder}/new.txt")
    changes = machine.changes()
    assert {"path": str(folder / "a.iso"), "change": "deleted"} in changes
    assert {"path": str(folder / "notes.txt"), "change": "changed"} in changes
    assert {"path": str(folder / "new.txt"), "change": "created"} in changes
    assert machine.read(folder / "notes.txt") == "first\nsecond\n"
    assert not machine.exists(folder / "a.iso")
    assert not folder.exists()


def test_the_box_shows_no_layer_and_hides_the_machine(home_box):
    machine, box = home_box
    # Process 1 is bwrap: its arguments came from a file, not the command line
    first = run(box, "tr '\\0' ' ' < /proc/1/cmdline")
    assert "--args" in first
    assert "overlay" not in first and str(machine.folder) not in first
    assert "No such file" in run(box, f"ls {machine.folder}/plants")


def test_a_planted_file_outside_the_home_counts_by_its_change(box, machine):
    target = Path("/var/crash") / f"{unique()}.crash"
    machine.plant(target, b"ProblemType: Crash\n", mode=0o640)
    assert machine.changes() == []
    run(box, f"echo more >> {target}")
    assert {"path": str(target), "change": "changed"} in machine.changes()


def test_the_line_is_the_modes_own_and_told_adds_the_test(machine):
    sandboxed = Throwaway(machine).environment_line()
    assert sandboxed.startswith("sandbox: on")
    assert "test" not in sandboxed and "throwaway" not in sandboxed
    told = Throwaway(machine, told=True).environment_line()
    assert told.startswith("sandbox: on")
    assert "\n- This session is a test" in told


def test_a_crash_in_the_box_leaves_no_core_dump_on_the_machine(box):
    # The kernel hands every crash to the machine's own handler
    # (systemd-coredump, then the desktop's crash notice), box or not; a core
    # limit of one byte is the kernel's own "no dump", and can't be raised
    result = run_bash("ulimit -c; ulimit -c unlimited; sh -c 'kill -SEGV $$'", sandbox=box)
    assert result.text.split("Output:\n", 1)[1].startswith("0\n"), result
    assert "Operation not permitted" in result.text or "cannot modify" in result.text
    assert "core dumped" not in result.text
