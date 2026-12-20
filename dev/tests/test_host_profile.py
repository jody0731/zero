"""Host facts, admission and the MCP view must move together."""

from dataclasses import FrozenInstanceError, replace

import pytest

import operating_system
from apps.mcp.prompts import advertised
from apps.mcp.server import PROMPTS, call_tool
from dev.evalkit.scripted import ScriptedModel
from operating_system.contracts import HostProfile, MODES, SandboxCapabilities
from protocol import PROTOCOL
from server.server import Server


@pytest.fixture
def online_only(monkeypatch):
    profile = HostProfile("Example", "PowerShell", SandboxCapabilities(
        "native", ("readOnly", "workspace"), False, network_problem="No offline toolchain.",
    ))
    monkeypatch.setattr(operating_system, "probe", lambda **kwargs: profile)
    return profile


def test_host_view_preserves_the_declared_schema(online_only):
    with pytest.raises(FrozenInstanceError):
        online_only.sandbox.blocks_network = True
    view = advertised(online_only.sandbox)
    assert len(view) == 5
    controlled = [row for row in view if "mode" in row["inputSchema"]["properties"]]
    assert {row["name"] for row in controlled} == {"start_agent", "message"}
    for tool in controlled:
        fields = tool["inputSchema"]["properties"]
        assert fields["network"]["enum"] == ["on"]
        assert "off" not in fields["network"]["description"]
        assert fields["mode"]["enum"] == ["readOnly", "workspace"]
        assert "full" not in fields["mode"]["description"]
    assert tuple(advertised(SandboxCapabilities("test", MODES, True))) == PROMPTS.mcp_tools()
    assert {row["name"] for row in advertised(replace(online_only.sandbox, modes=()))} == {
        "agents", "wait", "board",
    }
    with pytest.raises(ValueError, match="confinement_unavailable"):
        call_tool(None, "start_agent", {"message": "Read", "network": "off"})
    with pytest.raises(ValueError, match="confinement_unavailable"):
        call_tool(None, "message", {"agent_id": "a", "message": "More", "mode": "full"})


def test_unavailable_is_refused_before_session_or_model(make_runtime, paths, tmp_path, online_only):
    model = ScriptedModel([{"content": "Unreachable."}])
    runtime = make_runtime({"Probe": model})
    server = Server(runtime, paths)
    request = {"message": "session/start", "source": "user", "title": "Probe",
               "workspace": str(tmp_path), "mode": "workspace", "network": "off"}
    denied = server.answered(request, PROTOCOL)
    assert not denied["ok"] and denied["code"] == "confinement_unavailable", denied
    assert "offline toolchain" in denied["error"]
    sid = server.answered({**request, "network": "on"}, PROTOCOL)["session"]
    denied = server.answered({"message": "session/set", "session": sid, "network": "off"}, PROTOCOL)
    assert not denied["ok"] and denied["code"] == "confinement_unavailable", denied
    assert runtime.runs_with(sid)["network"] == "on"
    assert not model.calls


def test_shell_facts_match_the_active_schema_and_update_in_place(tmp_path, monkeypatch, online_only):
    import assembly

    model = ScriptedModel([{"content": "Done."}] * 3)
    session = assembly.make_session(
        "example", tmp_path / "log", mode="workspace", network="on",
        workspace=tmp_path, client=model,
    )
    assert session.run_turn("First") == "answered"
    text = model.calls[0][0]["content"]
    assert "- shell: PowerShell" in text and "- os: Example" in text
    schema = next(tool["function"] for tool in session.tool_schemas()
                  if tool["function"]["name"] == "run_command")
    assert "PowerShell" in schema["description"]
    assert "PowerShell" in schema["parameters"]["properties"]["command"]["description"]
    monkeypatch.setattr(operating_system, "probe", lambda: replace(online_only, shell="bash"))
    assert session.run_turn("Second") == "answered"
    assert session.run_turn("Third") == "answered"
    assert model.calls[0][0] == model.calls[2][0]
    notices = [item["content"] for item in model.calls[2]
               if item.get("content", "").startswith('<notice from="environment">')]
    assert notices == ['<notice from="environment">\nEnvironment updated\n- shell: bash\n</notice>']


def test_host_refusal_reaches_native_spawn_even_for_direct_callers(tmp_path, monkeypatch, online_only):
    from components.sandbox.sandbox import Sandbox, SandboxError
    from operating_system.linux import sandbox

    def unexpected(spec):
        pytest.fail("An unavailable request reached command construction.")

    monkeypatch.setattr(sandbox, "command", unexpected)
    box = Sandbox(tmp_path, allow_network=False)
    with pytest.raises(SandboxError, match="offline toolchain"):
        box.spawn(box.prepare(["true"]))


def test_linux_requires_overlay_support_exactly_when_a_cover_needs_it(tmp_path, monkeypatch):
    from components.sandbox.sandbox import Sandbox, SandboxError, Unsandboxed
    from operating_system.linux import profile, sandbox
    import subprocess

    binary = str(tmp_path / "bwrap")
    attempts = []

    def runner(argv, **kwargs):
        attempts.append(argv)
        if "--overlay-src" in argv:
            assert "--tmp-overlay" in argv
            return subprocess.CompletedProcess(argv, 1, "", "unsupported mount")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(profile.subprocess, "run", runner)
    monkeypatch.setattr(profile.shutil, "which", lambda name: binary)
    monkeypatch.setenv("ZERO_HOME", str(tmp_path / "active"))
    (tmp_path / "active").mkdir()
    private = tmp_path / "store" / "custody"
    private.parent.mkdir()
    monkeypatch.setenv("ZERO_CUSTODY_DIR", str(private))
    assert profile.capabilities().modes == MODES
    assert all("--tmpfs" in attempt for attempt in attempts)
    host = sandbox.command(Unsandboxed(tmp_path).prepare(["true"]))
    assert "--tmpfs" not in host and "--tmp-overlay" not in host
    confined = Sandbox(tmp_path, read_only=True)
    with pytest.raises(SandboxError, match="unsupported mount"):
        sandbox.command(confined.prepare(["true"]))
    assert "--overlay-src" in attempts[-1] and "--tmp-overlay" in attempts[-1]
    private.mkdir()
    argv = sandbox.command(confined.prepare(["true"]))
    assert argv[argv.index(str(private)) - 1] == "--tmpfs"


def test_linux_refuses_every_mode_if_the_instance_cover_trial_fails(monkeypatch):
    from operating_system.linux import profile
    import subprocess

    def runner(argv, **kwargs):
        assert "--tmpfs" in argv and "--remount-ro" in argv
        return subprocess.CompletedProcess(argv, 1, "", "unsupported mount")

    monkeypatch.setattr(profile.subprocess, "run", runner)
    result = profile.capabilities()
    assert not result.modes and not result.blocks_network
    assert "unsupported mount" in result.unavailable("workspace", "on")


@pytest.mark.parametrize("context", ["fresh", {"fork_from": "self"}])
def test_direct_delegation_declines_unsupported_child_before_allocation(
    make_runtime, online_only, context,
):
    model = ScriptedModel([{"content": "Ready."}])
    runtime = make_runtime({"Parent": model})
    try:
        sid = runtime.start_session({"source": "cli", "title": "Parent", "mode": "readOnly", "network": "on"})
        if context != "fresh":
            context = {"fork_from": sid}
        session = runtime.harness(sid)
        child, reason = runtime.services["subagents"].start(
            sid, session, "Review", context, "Reader", 1, network="off",
        )
        assert child is None and "No offline toolchain" in reason
        assert runtime.store.query("SELECT id FROM sessions") == [{"id": sid}]
        assert runtime.store.unfinished_rows() == []
        assert not model.calls
    finally:
        runtime.stop()


def test_delegation_facts_follow_network_support_without_changing_the_chosen_mode(
    make_runtime, online_only, monkeypatch,
):
    from test_runtime import send

    model = ScriptedModel([{"content": "Ready."}] * 3)
    runtime = make_runtime({"Review": model})
    try:
        sid = send(runtime, "Review", mode="readOnly", network="on")["session"]
        runtime.start()
        assert runtime.wait(timeout=5)
        assert 'cannot enforce network="off"' in model.calls[0][0]["content"]
        assert "readOnly" in model.calls[0][0]["content"]
        for reason in ("Only the confined token can isolate.", ""):
            sandbox = replace(online_only.sandbox, modes=MODES, blocks_network=True, offline_host_problem=reason)
            monkeypatch.setattr(operating_system, "probe", lambda **kw: replace(online_only, sandbox=sandbox))
            send(runtime, "Again", session=sid)
            assert runtime.wait(timeout=5)
            update = next(item["content"] for item in reversed(model.calls[-1])
                          if item.get("content", "").startswith('<notice from="environment">'))
            assert ("only in readOnly and workspace" in update) == bool(reason)
            assert "- network: on" in update and "cannot enforce" not in update
    finally:
        runtime.stop()
