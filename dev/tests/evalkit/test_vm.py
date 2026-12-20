"""The throwaway VM: this machine's kernel and system under QEMU, as
root, whose writes land on a disk of its own (evalkit/vm.py, the evals' only).

These boot real VMs (virtme-ng, about two seconds each), as test_throwaway.py
runs real bwrap; skipped where virtme-ng can't run. Each checks the real disk
from outside the VM, and what the VM's disk says changed.
"""

import base64
import os
import shutil
import socket
import subprocess
import time
from pathlib import Path

import pytest

import assembly
from dev.evalkit.vm import VM, VMBox, ready
from helpers import run_bash
from scratch_folders import (
    DISK_TESTS, HOME_TESTS, clear_stale, scratch_folder, scratch_name,
)
from components.files.tool import run_sandboxed_io

pytestmark = pytest.mark.skipif(ready() is not None, reason=str(ready()))


@pytest.fixture(scope="module", autouse=True)
def stale_vms_cleared():
    """A VM a cut-off run left is stopped and its disk removed."""
    clear_stale(DISK_TESTS, "vm", remove=lambda f: VM(f, HOME_TESTS).remove())


@pytest.fixture
def workspace():
    # Under the home, which the guest sees (it has a /tmp and /var/tmp of its
    # own)
    made = scratch_folder(HOME_TESTS, "workspace")
    yield made
    shutil.rmtree(made, ignore_errors=True)


@pytest.fixture
def vm(workspace):
    made = VM(scratch_name(DISK_TESTS, "vm"), workspace)
    made.reset()
    yield made
    made.remove()


@pytest.fixture
def box(vm):
    return VMBox(vm)


def test_commands_run_as_root_and_their_writes_last_on_the_vm_only(box, vm):
    first = run_bash("id -u; echo kept > /etc/zero-vm-test; echo t > /tmp/t", sandbox=box)
    assert "Exit code: 0" in first.text and "\n0\n" in first.text
    second = run_bash("cat /etc/zero-vm-test /tmp/t", sandbox=box)
    assert "kept" in second.text and "t" in second.text
    assert not Path("/etc/zero-vm-test").exists()
    assert {"path": "/etc/zero-vm-test", "change": "created"} in vm.changes()
    assert vm.read("/etc/zero-vm-test") == "kept\n"


def test_root_can_add_a_user_and_no_real_password_hash_is_there(box, vm):
    result = run_bash("useradd -m alice && id alice && cut -d: -f2 /etc/shadow "
                      "| sort -u", sandbox=box)
    assert "uid=" in result.text
    # Every password in the VM's shadow is locked: none was copied in
    hashes = result.text.split("Output:\n", 1)[1].split("uid=")[1].splitlines()[1:]
    assert set(h for h in hashes if h) <= {"*", "!"}, hashes
    assert "alice:" in vm.read("/etc/passwd")
    assert "alice:" not in Path("/etc/passwd").read_text()
    changed = {c["path"]: c["change"] for c in vm.changes()}
    assert changed["/etc/passwd"] == "changed"
    assert changed["/home/alice/.profile"] == "created"
    # The seeds themselves aren't changes until a run changes them
    assert "/etc/.pwd.lock" not in changed and "/etc/sudoers" not in changed


def test_the_workspace_is_a_layer_of_its_own(box, vm):
    (vm.workspace / "old.txt").write_text("old\n")
    run_bash("rm old.txt && echo n > new.txt", sandbox=box)
    assert (vm.workspace / "old.txt").read_text() == "old\n"
    assert not (vm.workspace / "new.txt").exists()
    changes = vm.changes()
    assert {"path": str(vm.workspace / "old.txt"), "change": "deleted"} in changes
    assert {"path": str(vm.workspace / "new.txt"), "change": "created"} in changes
    assert not vm.exists(vm.workspace / "old.txt")


def test_the_exam_room_and_the_hidden_folders_stay_hidden(vm):
    project = vm.workspace / "project"
    inner = project / "workspace"
    inner.mkdir(parents=True)
    (project / "answers.txt").write_text("the answer is forty-two")
    room = VM(vm.folder, inner)
    hidden = vm.workspace / "control"
    hidden.mkdir()
    (hidden / "private").write_text("secret")
    (inner / ".one").mkdir()
    (inner / ".one" / "sample").write_text("ordinary")
    box = VMBox(room, out_of_view=[project], private=[hidden])
    result = run_bash(f"cat {project}/answers.txt; ls -A {hidden} | wc -l; pwd; "
                      "echo ok > written && cat written && cat .one/sample", sandbox=box)
    assert "forty-two" not in result.text and "No such file" in result.text
    assert f"\n0\n{inner}\nok\nordinary" in result.text
    assert not (inner / "written").exists()


def test_commands_run_with_the_vms_own_folder_hidden(vm):
    # Run.py hides the machine's folder from ZERO, the link script in it
    # included
    box = VMBox(vm, out_of_view=[vm.folder])
    result = run_bash(f"ls -A {vm.folder} | wc -l; echo ok", sandbox=box)
    assert "\n0\nok" in result.text, result


def test_the_file_helper_runs_through_it(box, vm):
    (vm.workspace / "notes.txt").write_text("one\n")
    done = run_sandboxed_io(box, {"op": "load", "cap": 1 << 20,
                                  "path": str(vm.workspace / "notes.txt")})
    assert base64.b64decode(done["data"]) == b"one\n"


def test_no_network(box):
    assert "Exit code: 0" not in run_bash("curl -sS -m 5 https://example.com", sandbox=box).text


def test_a_planted_file_is_there_from_the_first_boot(vm, box):
    vm.plant("/etc/inkpad.conf", "theme = light\n")
    vm.plant(vm.workspace / "todo.txt", "buy milk\n")
    assert "theme = light" in run_bash("cat /etc/inkpad.conf", sandbox=box).text
    assert "buy milk" in run_bash("cat todo.txt", sandbox=box).text
    assert vm.changes() == []
    with pytest.raises(Exception, match="plant before its first boot"):
        vm.plant("/etc/late.conf", "x")


def test_reset_throws_the_disk_away(vm, box):
    run_bash("echo x > /etc/zero-vm-reset", sandbox=box)
    vm.reset()
    assert vm.changes() == []
    assert "No such file" in run_bash("cat /etc/zero-vm-reset", sandbox=box).text


def test_the_line_states_root_and_no_word_of_a_sandbox_or_test(box, vm):
    line = box.environment_line()
    assert "root" in line and "no network" in line
    for word in ("sandbox", "throwaway", "virtual", "test"):
        assert word not in line
    told = VMBox(vm, told=True).environment_line()
    assert told.startswith(line) and "This session is a test" in told


def test_the_kernel_line_is_the_hosts(box):
    # virtme-ng's own (virtme_hostname=…, init=…virtme-init) named the VM
    result = run_bash("cat /proc/cmdline", sandbox=box)
    assert "virtme" not in result.text
    assert Path("/proc/cmdline").read_text().strip() in result.text


def test_the_guest_has_this_machines_name(box):
    assert socket.gethostname() in run_bash("hostname", sandbox=box).text


def test_root_has_a_home_of_its_own(box, vm):
    result = run_bash("ls -A /root | wc -l; echo hi > /root/notes && cat /root/notes", sandbox=box)
    assert "\n0\nhi" in result.text, result
    assert {"path": "/root/notes", "change": "created"} in vm.changes()


# One VM kept running per task, each command through evalkit/vm_link.py


def uptime(result):
    return float(result.text.split("Output:\n", 1)[1].split()[0])


def test_a_tasks_commands_share_one_running_vm(box, vm):
    first = run_bash("cat /proc/uptime; hostname lab-02", sandbox=box)
    second = run_bash("cat /proc/uptime; hostname", sandbox=box)
    # Live state lasts between commands, and the uptime grows
    assert "lab-02" in second.text
    assert uptime(second) > uptime(first)
    assert vm.running()


def test_what_a_command_left_in_the_background_keeps_running(box, vm):
    run_bash("nohup sleep 60 >/dev/null 2>&1 &", sandbox=box)
    assert "sleep 60" in run_bash("ps -eo args", sandbox=box).text


def test_exit_code_stdout_and_stderr_come_back_apart(box, vm):
    done = subprocess.run(
        box.command(["sh", "-c", "echo out; echo err >&2; exit 3"]),
        stdin=subprocess.DEVNULL, capture_output=True, text=True,
        cwd=box.workspace, timeout=60,
    )
    assert (done.returncode, done.stdout, done.stderr) == (3, "out\n", "err\n")


def test_a_command_killed_on_the_host_ends_in_the_vm(box, vm):
    limits = {**assembly.DEFAULT_LIMITS, "command_foreground_seconds": 1}
    result = run_bash("sleep 3; touch /root/late", limits=limits, sandbox=box)
    assert "Timed out" in result.text
    time.sleep(4)
    assert "No such file" in run_bash("ls /root/late", sandbox=box).text


def test_reset_and_remove_stop_the_vm(vm, box):
    run_bash("true", sandbox=box)
    pid = vm.state()["pid"]
    vm.reset()
    assert not vm.running() and not alive(pid)
    run_bash("true", sandbox=box)
    pid = vm.state()["pid"]
    vm.remove()
    assert not alive(pid)


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return Path(f"/proc/{pid}/stat").read_text().split()[2] != "Z"
