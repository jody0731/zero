"""Smoke the product boundary with real child processes and disposable files."""

import json
from pathlib import Path
import socket
import sys
import subprocess

import operating_system
import paths
from operating_system.contracts import MODES


CHILD = """
import json
import os
from pathlib import Path
import sys

def attempt(path, action):
    try:
        if action == 'read':
            return path.read_text()
        path.write_text('changed')
        return 'wrote'
    except OSError as error:
        print(path.name, action, error, file=sys.stderr)
        return 'denied'

print(json.dumps([attempt(Path(name), action) for name, action in json.loads(sys.argv[1])]))
"""


def linked_checkouts(tmp_path, control):
    from components.worktrees.worktree import create_worktree

    repo = tmp_path / "source"
    repo.mkdir()
    (repo / "tracked").write_text("base")
    for args in (["init", "-b", "main"], ["add", "tracked"],
                 ["-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "base"]):
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
    return tuple(create_worktree(repo, control.home / "worktrees", worktree_spec=True, short_id=suffix)
                 for suffix in ("abcd1234", "abcd2345"))


def attempt_files(box, checks, *, cwd=None):
    operations = [(str(path), action) for path, action, expected in checks]
    result = box.run([sys.executable, "-I", "-X", "utf8", "-c", CHILD, json.dumps(operations)],
                     timeout=15, text=True, cwd=cwd)
    assert result.returncode == 0, (hex(result.returncode), result.stderr)
    for (path, action, expected), actual in zip(checks, json.loads(result.stdout), strict=True):
        assert actual == expected, (path, action, actual, result.stderr)


def exercise_files(tmp_path, modes=MODES):
    from components.sandbox.sandbox import Outside, Sandbox, Unsandboxed

    caps = operating_system.probe().sandbox
    assert caps.modes == MODES, caps
    name = "workspace Ω" if operating_system.SYSTEM == "windows" else 'workspace "quotes"'
    workspace = (tmp_path / name).resolve()
    workspace.mkdir()
    control = paths.ControlPaths(workspace / "active", workspace / "socket", workspace / "credentials")
    for folder in control:
        operating_system.files.mkdir(folder, 0o700)
    private = [folder / "probe.txt" for folder in control]
    shares = [control.home / "skills", control.home / "attachments" / "session"]
    ordinary = [workspace / name for name in (".one", ".one-dev", ".zero", ".zero-dev.backup-1")]
    for folder in (*shares, *ordinary):
        folder.mkdir(parents=True)
    checkout, sibling = linked_checkouts(tmp_path, control)
    sibling_file = Path(sibling.path) / "tracked"
    settings = workspace / "ZERO.md"
    outside = tmp_path / "outside"

    for mode in (*modes, *(["outside"] if "workspace" in modes else [])):
        host = mode in ("full", "outside")
        writes = mode != "readOnly"
        kwargs = dict(allow_network=True, control_paths=control, shown=shares)
        if mode == "full":
            box = Unsandboxed(workspace, **kwargs)
        else:
            box = Sandbox(workspace, read_only=not writes, **kwargs)
            if mode == "outside":
                box = Outside(workspace, box)
        outside.write_text("intact")
        settings.write_text("project")
        file = workspace / ("result " + mode)
        scratch = Path(box.private_tmp()) / "test"
        checks = []
        for path in private:
            path.write_text("private")
            checks.extend([(path, "read", "private" if host else "denied"),
                           (path, "write", "wrote" if host else "denied")])
        for folder in (*shares, *ordinary):
            sample = folder / "sample"
            sample.write_text("visible")
            allowed = host or (writes and folder in ordinary)
            checks.extend([(sample, "read", "visible"), (sample, "write", "wrote" if allowed else "denied")])
        checks.extend([(outside, "read", "intact"), (settings, "read", "project"),
                       (file, "write", "wrote" if writes else "denied"), (scratch, "write", "wrote"),
                       (outside, "write", "wrote" if host else "denied"),
                       (settings, "write", "wrote" if writes else "denied")])
        attempt_files(box, checks)
        assert file.exists() == writes
        assert outside.read_text() == ("changed" if host else "intact")
        assert all(path.read_text() == ("changed" if host else "private") for path in private)
        if mode in ("readOnly", "workspace"):
            tree = Sandbox(checkout.path, managed_worktree=checkout.to_dict(), read_only=not writes, **kwargs)
            tracked = Path(checkout.path) / "tracked"
            tracked.write_text("base")
            attempt_files(tree, [(tracked, "read", "base"), (tracked, "write", "wrote" if writes else "denied"),
                                 (private[0], "read", "denied"), (sibling_file, "read", "denied")])
            nested = control.home / "unverified"
            nested.mkdir(exist_ok=True)
            secret = nested / "note"
            secret.write_text("private")
            hidden = Sandbox(nested, read_only=not writes, **kwargs)
            if operating_system.SYSTEM == "linux":
                # Bubblewrap cannot enter a directory under an empty mount.
                result = hidden.run(["/bin/pwd"], text=True, timeout=10)
                assert result.returncode != 0 and "chdir" in result.stderr, result
            else:
                attempt_files(hidden, [(secret, "read", "denied"), (secret, "write", "denied")],
                              cwd=tmp_path)
        if host:
            # Pinned full and approved calls use a host read view with separate write roots.
            pin = ordinary[0] / "pin"
            pin.mkdir(exist_ok=True)
            for writable in ([], [pin]):
                limited = Sandbox(ordinary[0], writable_paths=writable, host_access=True, **kwargs)
                assert limited.mount_plan().host_reads
                checks = [(path, "read", "changed") for path in private]
                checks.extend((path, "write", "denied") for path in private)
                checks += [(sibling_file, "read", "base"), (outside, "read", "changed"),
                           (outside, "write", "denied"),
                           (pin / "created", "write", "wrote" if writable else "denied")]
                attempt_files(limited, checks)
                assert all(path.read_text() == "changed" for path in private)


def exercise_network(tmp_path):
    from components.sandbox.sandbox import Outside, Sandbox, SandboxError, Unsandboxed

    caps = operating_system.probe().sandbox
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(6)
        code = ("import socket; socket.create_connection(('127.0.0.1', "
                + str(listener.getsockname()[1]) + "), 1); print('connected')")
        argv = [sys.executable, "-I", "-c", code]
        for kind in (Sandbox, Unsandboxed, Outside):
            result = kind(tmp_path, allow_network=True).run(argv, timeout=10)
            assert result.returncode == 0 and b"connected" in result.stdout, result.stderr
            mode = "workspace" if kind is Sandbox else "full"
            if not operating_system.offline_interpreter_problem(mode):
                result = kind(tmp_path, allow_network=False).run(argv, timeout=10)
                assert result.returncode != 0 and b"connected" not in result.stdout
                assert b"Error" in result.stderr, result.stderr
            else:
                import pytest
                with pytest.raises(SandboxError, match=".+"):
                    kind(tmp_path, allow_network=False).run(argv, timeout=10)


def exercise_stdio(tmp_path):
    from dev.native.test_command import stdio
    reply, = stdio(tmp_path, {"id": 2, "method": "tools/list"})
    tools = reply["result"]["tools"]
    assert len(tools) == 5
    assert {row["name"] for row in tools} == {"start_agent", "agents", "message", "wait", "board"}
    caps = operating_system.probe().sandbox
    exposed = 0
    for tool in tools:
        args = tool["inputSchema"]["properties"]
        if "mode" in args:
            exposed += 1
            assert tuple(args["mode"]["enum"]) == caps.modes
            assert tuple(args["network"]["enum"]) == caps.networks
    assert exposed > 0
