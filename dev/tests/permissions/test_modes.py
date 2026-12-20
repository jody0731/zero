"""ReadOnly, and a call that asks to leave the sandbox.

Real bash in real bwrap where the sandbox is the point; each checks the world
from outside, not what the command printed. The mode table itself is tested in
test_asks.py.
"""


from operating_system.linux import sandbox as linux
import pytest
from helpers import tool_results

import assembly
from core import tools
from dev.evalkit.exam import exam_box
from dev.evalkit.scripted import ScriptedModel
from components.sandbox.sandbox import Outside, Sandbox


def bash(command, **leave):
    return {"tools": [("run_command", {"command": command, **leave})]}


def leave(command, reason="the task needs it"):
    return bash(command, outside_sandbox=True, reason=reason)


# The sentence at an ask to leave the sandbox.
LEAVES = "it runs outside the sandbox, with the user's permissions and the network"


# -------------------------------------------------------------- readOnly


def test_read_only_can_read_but_not_write_the_workspace(scripted, tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "notes").write_text("kept\n")
    session, _ = scripted(
        [bash("cat notes"), bash("echo x > new"), bash('echo y > "$TMPDIR/s"'),
         {"content": "."}],
        mode="readOnly",
    )
    session.run_turn("q")
    results = tool_results(session)
    assert "kept" in results[0]
    assert "Read-only file system" in results[1]
    assert not (workspace / "new").exists()
    # The session's scratch folder stays writable
    assert results[2].startswith("Exit code: 0")


def test_read_only_refuses_every_ask_even_with_a_user(scripted, visible_dir):
    asked = []
    session, _ = scripted(
        [leave(f"touch {visible_dir}/left"), bash("touch here"), {"content": "."}],
        mode="readOnly",
        ask_when=lambda call: call.args.get("command") == "touch here",
        ask=lambda call, why: asked.append(why) or True,
    )
    session.run_turn("q")
    results = tool_results(session)
    assert all(r.startswith("Not run: a rule says to ask first") for r in results)
    assert all("this session's mode, readOnly, asks nothing" in r for r in results)
    assert asked == []
    assert not (visible_dir / "left").exists()


# ---------------------------------------------------- leaving the sandbox


def test_the_schema_offers_leaving_as_optional():
    schema = next(
        s for s in tools.schemas() if s["function"]["name"] == "run_command"
    )["function"]["parameters"]
    assert schema["required"] == ["command"]
    assert schema["properties"]["outside_sandbox"]["type"] == "boolean"
    assert "reason" in schema["properties"]
    assert "no_changes" not in schema["properties"]


def test_default_asks_the_user_and_a_yes_runs_it_outside(scripted, visible_dir):
    asked = []

    def user(call, why):
        asked.append(why)
        return True

    session, _ = scripted(
        [bash(f"touch {visible_dir}/inside"),
         leave(f"touch {visible_dir}/left", reason="to mark the folder"),
         {"content": "."}],
        ask=user,
    )
    session.run_turn("q")
    results = tool_results(session)
    # Inside, the folder is read-only; the call that asked got out
    assert "Read-only file system" in results[0]
    assert not (visible_dir / "inside").exists()
    assert (visible_dir / "left").exists()
    assert asked == [f"rule: {LEAVES}: to mark the folder"]


def test_a_no_keeps_it_from_running_anywhere(scripted, visible_dir):
    session, _ = scripted(
        [leave(f"touch {visible_dir}/left"), {"content": "."}],
        ask=lambda call, why: False,
    )
    session.run_turn("q")
    assert tool_results(session)[0].startswith("Declined")
    assert not (visible_dir / "left").exists()


def test_with_nobody_there_leaving_is_refused(scripted, visible_dir):
    session, _ = scripted([leave(f"touch {visible_dir}/left"), {"content": "."}])
    session.run_turn("q")
    result = tool_results(session)[0]
    assert "nobody is here to answer" in result
    assert "outside the sandbox" in result
    assert not (visible_dir / "left").exists()


def test_a_reason_left_out_still_asks(scripted):
    asked = []
    session, _ = scripted(
        [bash("true", outside_sandbox=True), {"content": "."}],
        ask=lambda call, why: asked.append(why) or False,
    )
    session.run_turn("q")
    assert asked == [f"rule: {LEAVES}: no reason given"]


def test_only_true_asks_to_leave(scripted, visible_dir):
    # A boolean sent as text fails validation before execution or approval.
    asked = []
    session, _ = scripted(
        [bash(f"touch {visible_dir}/left", outside_sandbox="true"),
         {"content": "."}],
        ask=lambda call, why: asked.append(why) or True,
    )
    session.run_turn("q")
    assert asked == []
    assert "outside_sandbox must be boolean" in tool_results(session)[0]
    assert not (visible_dir / "left").exists()


def test_outside_keeps_host_writes_without_instance_covers(tmp_path, monkeypatch):
    monkeypatch.setattr(linux, "check_full_wrapper", lambda *args: None)
    monkeypatch.setattr(linux, "require_bwrap", lambda: "bwrap")
    monkeypatch.setenv("ZERO_HOME", str(tmp_path))
    argv = linux.command(Outside(tmp_path / "work").prepare(["true"]))
    assert argv[argv.index("/") - 1:argv.index("/") + 2] == ["--dev-bind", "/", "/"]
    assert "--unshare-net" not in argv
    assert "--tmpfs" not in argv and str(tmp_path) not in argv


def test_an_eval_can_never_leave_its_sandbox(tmp_path, visible_dir):
    # An eval's sandbox also hides the answer key, so it has no way out
    session = assembly.make_session(
        "scripted", tmp_path / "t",
        client=ScriptedModel([leave(f"touch {visible_dir}/left"), {"content": "."}]),
        mode="workspace",
        ask=lambda call, why: True,
        workspace=tmp_path / "workspace",
        box=exam_box([tmp_path / "answers"]),
        instructions=None,
    )
    session.run_turn("q")
    result = tool_results(session)[0]
    assert session.settings["can_leave_sandbox"] is False
    assert "isn't available in this session, so it ran in the sandbox" in result
    assert not (visible_dir / "left").exists()


@pytest.mark.parametrize("mode, can_leave", [
    ("readOnly", False), ("workspace", True), ("full", False),
])
def test_who_can_leave_and_what_the_model_is_told(scripted, mode, can_leave):
    session, _ = scripted([], mode=mode)
    assert session.settings["can_leave_sandbox"] is can_leave
    # The prompt says where it is; how to leave is the tool's own description
    prompt = session.entries[0].get("text")
    assert "outside_sandbox" not in prompt
    assert ("Commands can access this instance's home" in prompt) is (mode == "full")
    assert ("The sandbox hides this instance's home" in prompt) is (mode != "full")
    assert ("sandbox: on, read-only" in prompt) is (mode == "readOnly")


@pytest.mark.parametrize("empty", [True, False])
def test_full_with_write_limits_reports_host_reads_and_actual_writes(tmp_path, empty):
    root = tmp_path / "workspace"
    root.mkdir()
    session = assembly.make_session(
        "scripted", tmp_path / "logs", client=ScriptedModel([]), mode="full",
        workspace=root, writable_paths=[] if empty else [str(root)], instructions=None,
    )
    text = session.entries[0].get("text")
    assert "Commands can read this instance's home, runtime files and credentials" in text
    assert "The sandbox hides this instance" not in text
    assert "sandbox: off" not in text
    assert ("read-only. Commands can write to $TMPDIR" if empty else f"Writable paths: {root}") in text


def descriptions(value):
    """Every description in a tool's schema, its parameters' too."""
    if isinstance(value, dict):
        found = [value["description"]] if isinstance(
            value.get("description"), str) else []
        for item in value.values():
            found += descriptions(item)
        return found
    if isinstance(value, list):
        return [text for item in value for text in descriptions(item)]
    return []


# Who a call that needs an approver goes to, as every tool says it: the
# mode line names them (the memory tool first; "it is asked about first"
# read as the user being asked, in readOnly too)
TO_APPROVER = (
    "It goes first to the session's approver, whom the environment's mode "
    "line names"
)


@pytest.mark.parametrize("mode", [
    "readOnly", "workspace", "full",
])
def test_no_tool_says_who_answers_only_the_mode_line_does(scripted, mode):
    session, _ = scripted([], mode=mode)
    schemas = session.tool_schemas()
    texts = " ".join(descriptions(schemas))
    assert "asked about" not in texts
    params = {
        (s["function"]["name"], name): spec.get("description", "")
        for s in schemas
        for name, spec in s["function"]["parameters"]["properties"].items()
    }
    for call in (("run_command", "outside_sandbox"), ("write_file", "outside_sandbox"),
                 ("edit_file", "outside_sandbox")):
        if call in params:
            if mode == "workspace":
                assert TO_APPROVER in params[call], call
            else:
                assert params[call] == "This session has no separate outside-sandbox execution path.", call


def test_read_only_says_what_happens_to_a_call_that_goes_to_the_approver(
    scripted,
):
    session, _ = scripted([], mode="readOnly")
    prompt = session.entries[0].get("text")
    assert "permission requests for tool calls are refused" in prompt


@pytest.mark.parametrize("mode, line", [
    ("readOnly", "- mode: readOnly — permission requests for tool calls are refused"),
    ("workspace", "- mode: workspace — the user decides permission requests"),
    ("full", "- mode: full — full filesystem access, subject to configured path limits"),
])
def test_the_prompt_names_the_mode_and_who_answers_its_asks(scripted, mode, line):
    session, _ = scripted([], mode=mode)
    assert line in session.entries[0].get("text")


# ------------------------------------------------------------- the wall


def test_hitting_the_wall_says_what_stopped_it(scripted):
    session, _ = scripted([bash("touch /usr/agent-wall-test"), {"content": "."}], network="off")
    session.run_turn("q")
    result = tool_results(session)[0]
    assert result.endswith(
        "(This ran in the sandbox: nothing outside the workspace and $TMPDIR "
        "is writable, and there is no network.)"
    )


def test_read_only_names_its_walls_without_offering_a_way_out(scripted):
    session, _ = scripted([bash("echo x > here"), {"content": "."}], mode="readOnly", network="off")
    session.run_turn("q")
    assert tool_results(session)[0].endswith(
        "(This ran in the sandbox: nothing is writable but $TMPDIR, and there is "
        "no network.)"
    )


def test_a_command_that_stays_inside_the_walls_gets_no_remark(scripted):
    session, _ = scripted([bash("echo fine"), {"content": "."}])
    session.run_turn("q")
    assert "This ran in the sandbox" not in tool_results(session)[0]


def test_the_sandbox_mounts_a_read_only_workspace_only_when_asked(tmp_path):
    ws = str((tmp_path / "w").resolve())
    writable = linux.command(Sandbox(tmp_path / "w").prepare(["true"]))
    read_only = linux.command(Sandbox(tmp_path / "w", read_only=True).prepare(["true"]))
    assert ["--bind", ws, ws] == writable[writable.index(ws) - 1:][:3]
    assert ["--ro-bind", ws, ws] == read_only[read_only.index(ws) - 1:][:3]


@pytest.mark.parametrize("allow_network", [True, False])
def test_leaving_the_sandbox_says_what_it_means(scripted, allow_network):
    from core.asking import PARK

    session, _ = scripted(
        [bash("git push", outside_sandbox=True, reason="publish the branch"),
         {"content": "."}],
        ask=PARK,
    )
    workspace = session.tool_context["sandbox"].workspace
    session.tool_context["outside"] = Outside(workspace, allow_network=allow_network)
    assert session.run_turn("q") == "waiting"
    ask = session.log.records()[-1].entry.fields
    assert ask["about"] == (
        "It runs outside the sandbox, with the user's permissions and the network."
        if allow_network else
        "It runs with the user's filesystem permissions. Commands run in bwrap "
        "with no network and no sudo or setuid privileges."
    )
    assert ask["why"].endswith("publish the branch")
    assert ask["reason"] == "publish the branch"


@pytest.mark.parametrize("call", [
    ("run_command", {"command": "git push", "outside_sandbox": True, "reason": "push"}),
    ("write_file", {"path": "/etc/x", "content": "x", "outside_sandbox": True,
               "reason": "a config"}),
])
def test_every_reader_gets_a_crossings_one_sentence(scripted, call):
    # The user's box, the consent check and a refusal use the same crossing fact.
    from core.asking import PARK
    from components.permissions import approval
    from components.permissions.approval import REFUSED
    from components.permissions.consent import question

    name, args = call
    network = "on"
    session, _ = scripted([{"tools": [call]}, {"content": "."}], ask=PARK, network=network)
    crossing = approval.crossing_of(name, args, session.tool_context)
    assert set(crossing) == {"rule", "fact", "why"}
    fact = crossing["fact"]
    inside = fact[0].lower() + fact[1:].rstrip(".")
    assert session.run_turn("q") == "waiting"
    ask = session.log.records()[-1].entry.fields
    assert ask["about"] == fact
    assert question(ask)["why"] == f"rule: {inside}: {args['reason']}"

    refused = REFUSED.format(reason=f"{inside}: {args['reason']}")
    session, _ = scripted([{"tools": [call]}, {"content": "."}], network=network)
    session.run_turn("q")
    assert tool_results(session)[0] == refused
