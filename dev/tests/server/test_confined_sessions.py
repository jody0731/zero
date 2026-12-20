"""Confined sessions through the protocol before the first turn."""

from operating_system.linux import sandbox as linux
import base64
from pathlib import Path

import pytest

import assembly
from components.files.tool import run_sandboxed_io
from components.sandbox.sandbox import Sandbox, SandboxError
from core import entries
from core.hooks import Hook, ModelAsk
from dev.evalkit.scripted import ScriptedModel
from server.main import build_runtime
from server.server import Server


def test_offline_pins_are_applied_at_admission_and_survive_switching(
    paths, tmp_path, monkeypatch,
):
    model = ScriptedModel([
        {"content": "First."},
        {"tools": [("run_command", {"command": "true", "outside_sandbox": True})]},
        {"content": "Second."},
    ])

    def make_session(sid, info, log=None, ask=None):
        return assembly.server_session(paths, sid, info, log=log, ask=ask, client=model)

    runtime = build_runtime(paths, make_session, model="scripted", mcp_servers=None)
    monkeypatch.setattr(runtime.services["sandbox"], "confinement_error", lambda: None)
    zero = Server(runtime, paths)
    pinned = {"model": "scripted", "thinking_effort": "xhigh", "mode": "readOnly",
              "workspace": str(tmp_path), "confinement": "read-only"}
    sid = zero.answer({"message": "session/start", "source": "council", "title": "Council",
                       **pinned})["session"]
    current = zero.answer({"message": "session/read", "session": sid, "limit": 0})
    assert {name: current["runs_with"][name] for name in pinned} == pinned
    assert not model.calls
    request = {"message": "session/submit", "session": sid, "text": "Read the brief.",
               "source": "council", "id": "first", "require_settings": pinned}
    with_wrong_pins = {**request, "require_settings": {**pinned, "thinking_effort": "low"}}
    assert not zero.answer(with_wrong_pins)["ok"]
    assert not zero.answered({"message": "session/set", "session": sid,
                              "mode": "full"}, 9)["ok"]
    assert zero.answer(request)["handled_as"] == "started"
    runtime.start()
    assert runtime.wait(timeout=2)
    end = runtime.read_branch(sid)[-1].entry
    assert end.get("outcome") == "answered", end.get("error") or end.get("detail")
    session = runtime.live[sid]
    shell = session.tool_context["sandbox"]
    assert isinstance(shell, Sandbox) and shell.no_changes and shell.read_only
    assert session.fallback is None
    assert {schema["function"]["name"] for schema in session.tool_schemas()} == {"read_file", "run_command"}
    assert session.model.effort == "xhigh" and len(model.calls) == 1

    writes = {**pinned, "mode": "workspace", "confinement": "workspace-only"}
    assert zero.answer({"message": "session/set", "session": sid, **writes})["set"] == writes
    assert zero.answer({**request, "id": "second", "require_settings": writes})["ok"]
    assert runtime.wait(timeout=2)
    session = runtime.live[sid]
    assert session.tool_context["sandbox"].no_changes
    assert session.tool_context["write_sandbox"].workspace_only
    assert session.tool_context["outside"] is None
    assert session.tool_context["mode"] == "workspace"
    assert "runs_as" not in session.settings
    assert model.calls[1][0] == model.calls[0][0]
    prompt, = [item["content"] for item in model.calls[1]
               if item.get("content", "").startswith('<notice from="environment">')
               and "- mode:" in item["content"]]
    assert "File tools can write inside the workspace." in prompt
    assert "mode: readOnly → workspace — permission requests for tool calls are refused" in prompt
    [result] = [record.entry for record in runtime.read_branch(sid)
                if entries.has(record.entry, "tool_result")]
    assert result.get("denied")
    assert "This workspace session has no approver." in result.get("result")
    assert {schema["function"]["name"] for schema in session.tool_schemas()} == {
        "run_command", "read_file", "write_file", "edit_file",
    }
    assert zero.answer({
        "message": "session/read", "session": sid, "limit": 0,
    })["runs_with"]["confinement"] == "workspace-only"
    assert session.model.effort == "xhigh" and len(model.calls) == 3
    runtime.stop()
    runtime.store.close()


@pytest.mark.parametrize("confinement", ["", "unrecognized"])
def test_build_refuses_unknown_confinement(tmp_path, confinement):
    with pytest.raises(ValueError, match="Unknown offline confinement"):
        assembly.make_session(
            "scripted", tmp_path / "logs", client=ScriptedModel([]),
            workspace=tmp_path, mode="workspace", network="off", confinement=confinement,
        )


def test_targeted_stop_withdraws_a_pinned_turn_before_start(make_runtime, paths, tmp_path, monkeypatch):
    runtime = make_runtime({})
    monkeypatch.setattr(runtime.services["sandbox"], "confinement_error", lambda: None)
    zero = Server(runtime, paths)
    pins = {"model": "scripted", "thinking_effort": "xhigh", "mode": "readOnly",
            "workspace": str(tmp_path), "confinement": "read-only"}
    sid = zero.answer({"message": "session/start", "source": "council", "title": "Council",
                       **pins})["session"]
    assert zero.answer({"message": "session/submit", "session": sid, "text": "Read.",
                        "source": "council", "id": "turn", "require_settings": pins})["ok"]
    stopped = zero.answer({"message": "session/stop", "session": sid, "source": "council",
                           "id": "stop", "turn": "turn"})
    assert stopped["stopped"]
    assert runtime.store.deliveries(sid, ["turn"]) == {"turn": "withdrawn"}


def test_targeted_stop_declines_a_parked_pinned_turn(paths, tmp_path, monkeypatch):
    class AskBeforeModel(Hook):
        def before_model(self, step):
            return ModelAsk("Review the task", "Unexpected question", {})

    scripted = ScriptedModel([])

    def make_session(sid, info, log=None, ask=None):
        session = assembly.server_session(paths, sid, info, log=log, ask=ask, client=scripted)
        session.hooks.hooks.insert(0, AskBeforeModel())
        return session

    runtime = build_runtime(paths, make_session, model="scripted", mcp_servers=None)
    monkeypatch.setattr(runtime.services["sandbox"], "confinement_error", lambda: None)
    zero = Server(runtime, paths)
    pins = {"model": "scripted", "thinking_effort": "xhigh", "mode": "readOnly",
            "workspace": str(tmp_path), "confinement": "read-only"}
    sid = zero.answer({"message": "session/start", "source": "council", "title": "Council",
                       **pins})["session"]
    assert zero.answer({"message": "session/submit", "session": sid, "text": "Read.",
                        "source": "council", "id": "turn", "require_settings": pins})["ok"]
    runtime.start()
    try:
        assert runtime.wait(timeout=2)
        ask = runtime.store.open_ask(sid)
        assert ask is not None
        stopped = zero.answer({
            "message": "session/stop", "session": sid, "source": "council",
            "id": "stop", "turn": "turn", "decline_ask": ask["id"],
        })
        assert stopped["stopped"]
        assert runtime.store.open_ask(sid) is None
        assert runtime.read_branch(sid)[-1].entry.get("outcome") == "declined"
        assert not scripted.calls
    finally:
        runtime.stop()
        runtime.store.close()


def test_no_changes_can_set_up_an_ordinary_workspace(tmp_path):
    workspace = tmp_path / "workspace"
    box = Sandbox(workspace, no_changes=True)
    linux.command(box.prepare(["true"]))
    assert workspace.is_dir()


def test_pinned_workspace_cannot_be_recreated_or_replaced_by_a_symlink(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    boxes = (
        Sandbox(workspace, no_changes=True, requires_existing_workspace=True),
        Sandbox(workspace, workspace_only=True),
    )
    workspace.rmdir()
    for box in boxes:
        with pytest.raises(SandboxError, match="confined workspace is unavailable"):
            linux.command(box.prepare(["true"]))
        assert not workspace.exists()
    workspace.symlink_to(tmp_path, target_is_directory=True)
    for box in boxes:
        with pytest.raises(SandboxError, match="confined workspace is unavailable"):
            linux.command(box.prepare(["true"]))


def test_real_file_box_writes_the_workspace_but_not_either_temp_directory(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    box = Sandbox(workspace, workspace_only=True)
    request = {"op": "store", "expect": None,
               "data": base64.b64encode(b"Council note").decode()}
    assert run_sandboxed_io(box, {**request, "path": "note.md"})["kind"] == "file"
    assert (workspace / "note.md").read_bytes() == b"Council note"
    for outside in (tmp_path / "outside.md", Path(box.private_tmp()) / "outside.md"):
        assert "error" in run_sandboxed_io(box, {**request, "path": str(outside)})
        assert not outside.exists()


def test_admit_workspace_root_confinement_and_sandbox_identity_check(tmp_path):
    from components.sandbox.sandbox import admit_workspace

    admitted_root = admit_workspace("/", confinement="read-only")
    assert admitted_root.path == Path("/") and admitted_root.identity is not None
    root_box = Sandbox(
        admitted_root.path, no_changes=True, requires_existing_workspace=True,
        workspace_identity=admitted_root.identity,
    )
    assert linux.command(root_box.prepare(["true"]))[-2:] == ["--", "true"]
    with pytest.raises(ValueError, match="confined workspace is unavailable"):
        admit_workspace("/", confinement="workspace-only")

    workspace = tmp_path / "admitted"
    workspace.mkdir()
    admitted = admit_workspace(workspace, confinement="workspace-only")
    box = Sandbox(admitted.path, workspace_only=True, workspace_identity=admitted.identity)
    assert linux.command(box.prepare(["true"]))[-2:] == ["--", "true"]
    moved = tmp_path / "moved"
    workspace.rename(moved)
    workspace.mkdir()
    with pytest.raises(SandboxError, match="workspace directory changed after admission"):
        linux.command(box.prepare(["true"]))
    workspace.rmdir()
    workspace.symlink_to(moved, target_is_directory=True)
    with pytest.raises(SandboxError, match="workspace directory changed after admission"):
        linux.command(box.prepare(["true"]))


@pytest.mark.parametrize("interrupted", [False, True])
def test_managed_config_closes_directory_and_file_on_exit(tmp_path, monkeypatch, interrupted):
    import errno
    import os
    from contextlib import nullcontext

    from operating_system.linux import worktree_config

    admin = tmp_path / "admin"
    admin.mkdir()
    identity = admin.stat()
    retained = []
    original = os.open

    def opened(path, *args, **kwargs):
        descriptor = original(path, *args, **kwargs)
        if path in (admin, worktree_config.CONFIG):
            retained.append(descriptor)
        return descriptor

    monkeypatch.setattr(os, "open", opened)
    with pytest.raises(RuntimeError, match="interrupted") if interrupted else nullcontext():
        with worktree_config.hold(admin, (identity.st_dev, identity.st_ino)):
            directory, config = retained
            assert os.path.samestat(os.fstat(directory), identity)
            assert os.path.samestat(os.fstat(config), (admin / "config.worktree").stat())
            if interrupted:
                raise RuntimeError("interrupted")
    for descriptor in (directory, config):
        with pytest.raises(OSError) as error:
            os.fstat(descriptor)
        assert error.value.errno == errno.EBADF
    assert not (admin / "config.worktree").exists()


def test_managed_config_cleanup_anchors_to_admitted_directory_and_verifies_inode(tmp_path):
    from operating_system.linux.worktree_config import hold

    admin = tmp_path / "admin"
    admin.mkdir()
    info = admin.stat()
    identity = info.st_dev, info.st_ino
    moved = tmp_path / "moved"
    with hold(admin, identity):
        assert (admin / "config.worktree").is_file()
        with hold(admin, identity):
            assert (admin / "config.worktree").is_file()
        assert (admin / "config.worktree").is_file()
        admin.rename(moved)
        admin.mkdir()
        other = admin / "config.worktree"
        other.touch()
    assert other.exists() and not (moved / "config.worktree").exists()

    with hold(moved, identity):
        replacement = moved / "config.worktree"
        replacement.unlink()
        replacement.touch()
    assert replacement.is_file()

    with pytest.raises(OSError, match="directory changed after admission"), hold(admin, identity):
        pytest.fail("The replaced admin directory must not be used")
    assert other.is_file()
