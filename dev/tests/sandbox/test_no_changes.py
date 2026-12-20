"""The strict sandbox used by internal tools and confined servers."""

import os
import shlex
import socket
import sys

import pytest

from components.sandbox.sandbox import Sandbox
from helpers import run_bash
from scratch_folders import TMP_TESTS, remove_tree, scratch_folder


@pytest.fixture
def box(tmp_path):
    workspace = scratch_folder(TMP_TESTS, "workspace")
    try:
        sandbox = Sandbox(workspace, no_changes=True)
        assert run_bash("printf ready", sandbox=sandbox).output == "ready"
        yield sandbox
    finally:
        remove_tree(workspace)


@pytest.mark.parametrize("target", ["note", "$TMPDIR/note", "/dev/shm/note"])
def test_the_strict_sandbox_refuses_writes(box, target):
    result = run_bash(f'printf changed > "{target}"', sandbox=box)
    assert result.failed
    assert not (box.workspace / "note").exists()


def run_python(box, code):
    command = f"{shlex.quote(sys.executable)} -c {shlex.quote(code)}"
    return run_bash(command, sandbox=box)


def test_the_strict_sandbox_blocks_unlisted_unix_sockets(box):
    path = box.workspace / "server"
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(path))
        listener.listen()
        code = ("import socket; connection = socket.socket(socket.AF_UNIX); "
                f"connection.connect({str(path)!r})")
        assert run_python(box, code).failed
        listener.settimeout(0.05)
        with pytest.raises(TimeoutError):
            listener.accept()


def test_a_named_pipe_cannot_receive_a_write(box):
    path = box.workspace / "pipe"
    os.mkfifo(path)
    descriptor = os.open(path, os.O_RDWR | os.O_NONBLOCK)
    try:
        assert run_bash("printf changed > pipe", sandbox=box).failed
        with pytest.raises(BlockingIOError):
            os.read(descriptor, 100)
    finally:
        os.close(descriptor)


@pytest.mark.parametrize("method", ["sendto", "sendmsg"])
def test_a_socket_pair_cannot_send_to_an_external_datagram_socket(box, method):
    path = box.workspace / "server"
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as listener:
        listener.bind(str(path))
        send = (f"sock.sendto(b'changed', {str(path)!r})" if method == "sendto"
                else f"sock.sendmsg([b'changed'], [], 0, {str(path)!r})")
        code = "import socket; sock, other = socket.socketpair(type=socket.SOCK_DGRAM); "
        assert run_python(box, code + send).failed
        listener.settimeout(0.05)
        with pytest.raises(TimeoutError):
            listener.recv(100)


def test_custom_execution_cannot_claim_the_standard_confinement(tmp_path):
    class OtherBox(Sandbox):
        def spawn(self, spec):
            raise AssertionError("Custom spawner reached")

    assert OtherBox(tmp_path).without_changes() is None


def test_a_private_child_stays_covered(box):
    private = box.workspace / "private"
    private.mkdir()
    (private / "secret").write_text("hidden value")
    box.private.append(private)
    result = run_bash("cat private/secret", sandbox=box)
    assert result.failed and "hidden value" not in result.output
