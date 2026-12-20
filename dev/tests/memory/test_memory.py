"""Instruction edits, one-step approvals and file confinement."""

from dataclasses import replace
from datetime import date

import pytest

from client import render
from core import attribution, entries, timeline, tools
from core.asking import PARK
from helpers import init_git_worktree, tool_results
from components.memory import tool as memory
from components.prompt.instructions import Instructions
from sessions.entries import build_record


def stamp():
    return f"(zero, {date.today().isoformat()})"


def remember(**args):
    return {"tools": [("memory", args)]}


def answer_permission(session, choice="yes", source="cli"):
    ask = timeline.parked_ask(session.log.branch())
    assert ask and ask.entry.get("kind") is None and ask.entry.get("tool") == "memory"
    turn = session.reply({"ask": ask.entry.id, "yes": choice == "yes",
                          "choice": choice, "text": choice, "source": source,
                          "consent": None, "inbox": "approval-test"})
    return session.run(turn)


@pytest.fixture
def own(tmp_path):
    """The user's own files, as the server hands them to a session, and a
    workspace inside a git repository."""
    config = tmp_path / "config" / "zero"
    config.mkdir(parents=True)
    soul = config / "SOUL.md"
    soul.write_text("# Who you are\n\nYou are ZERO.\n")
    user = config / "ZERO.md"
    user.write_text("# The user\n\nAda.\n\n# Memory\n\n- Likes tea.\n")
    init_git_worktree(tmp_path)
    return Instructions(soul=soul, user=user, project=True, memory=True)


# ------------------------------------------------------- the change itself


def test_add_goes_at_the_end_of_its_headings_section():
    text = "# The user\n\nAda.\n\n# Memory\n\n- Likes tea.\n\n# Later\n\nx\n"
    done = memory.changed(text, "add", "- Backups go to /mnt/vault.", None, "Memory")
    assert done == (
        "# The user\n\nAda.\n\n# Memory\n\n- Likes tea.\n- Backups go to "
        f"/mnt/vault. {stamp()}\n\n# Later\n\nx\n"
    )


def test_add_under_a_missing_heading_makes_it_at_the_end():
    done = memory.changed("# The user\n\nAda.\n", "add", "- DT-1 is a laptop.",
                          None, "Machines")
    assert done == f"# The user\n\nAda.\n\n# Machines\n\n- DT-1 is a laptop. {stamp()}\n"


def test_add_without_a_heading_goes_at_the_end_of_the_file():
    assert memory.changed("Ada.\n", "add", "- Tea.", None, None) == f"Ada.\n\n- Tea. {stamp()}\n"
    assert memory.changed("", "add", "- Tea.", None, None) == f"- Tea. {stamp()}\n"


def test_replace_and_remove_take_text_that_occurs_once():
    text = "- Likes tea.\n- Likes cake.\n"
    assert memory.changed(text, "replace", "- Likes coffee.", "- Likes tea.",
                          None) == f"- Likes coffee. {stamp()}\n- Likes cake.\n"
    # A whole line removed leaves no empty line behind
    assert memory.changed(text, "remove", None, "- Likes tea.", None) == (
        "- Likes cake.\n"
    )
    assert memory.changed(text, "remove", None, "Likes", None) == (
        "Not changed: old_text occurs 2 times in {name}; it names one place."
    )
    assert memory.changed(text, "replace", "x", "- Likes pie.", None) == (
        "Not changed: old_text isn't in {name}."
    )


def test_what_each_action_needs_is_checked():
    assert memory.changed("", "add", None, None, None).startswith(
        "Not changed: add needs text")
    assert memory.changed("a", "replace", None, "a", None).startswith(
        "Not changed: replace needs text")
    assert memory.changed("a", "remove", None, None, None).startswith(
        "Not changed: remove needs old_text")
    assert memory.changed("a", "forget", None, None, None).startswith(
        "Not changed: action is add")


# ------------------------------------------------------- through a session


@pytest.mark.parametrize("mode", ["readOnly", "workspace", "full"])
@pytest.mark.parametrize("target", ["user", "soul", "project"])
def test_memory_mode_matrix(scripted, own, tmp_path, mode, target):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    path = workspace / "ZERO.md" if target == "project" else getattr(own, target)
    before = path.read_text() if path.exists() else ""
    session, model = scripted(
        [remember(action="add", target=target, text="- New."), {"content": "done"}],
        instructions=own, mode=mode, ask=PARK,
    )
    outcome = session.run_turn("Remember this.")
    approval = mode == "workspace" and target != "project"
    if approval:
        assert outcome == "waiting"
        parked = timeline.parked_ask(session.log.branch()).entry
        assert parked.get("tool") == "memory"
        assert parked.get("notes")["requires_user"]
        assert f"--- {path}\n+++ {path}\n@@" in parked.get("about")
        assert "+- New." in parked.get("about")
        assert (path.read_text() if path.exists() else "") == before
        outcome = answer_permission(session)
    assert outcome == "answered" and model.done
    changed = mode in ("full", "workspace")
    assert (path.read_text() if path.exists() else "") == (
        memory.changed(before, "add", "- New.", None, None) if changed else before)
    assert len(tool_results(session)) == 1
    assert sum(entries.has(r.entry, "ask") for r in session.log.branch()) == int(approval)
    assert "- New." not in session.entries[0].get("text")
    assert not (tmp_path / "ZERO.md").exists()


def test_exact_approval_uses_native_entry_ids_and_links(scripted, own, monkeypatch):
    args = {"target": "user", "action": "add", "text": "- Approved instruction."}
    session, _ = scripted(
        [remember(**args), {"content": "noted"}], ask=PARK,
        instructions=own,
    )
    append = session.log.append

    def append_native(kind, /, **fields):
        if kind not in ("ask", "answer"):
            return append(kind, **fields)
        entry = build_record(1, kind, fields=fields).entry
        native = replace(entry, fields={
            key: value for key, value in entry.fields.items()
            if key not in ("ask", "call")
        })
        return append(native)

    monkeypatch.setattr(session.log, "append", append_native)
    assert session.run_turn("Remember this.") == "waiting"
    parked = timeline.parked_ask(session.log.unfinished_turn(), current_turn=True)
    ask = parked.entry
    assert not {"ask", "call", "interaction"} & ask.fields.keys()
    assert attribution.interaction(parked)["target"]["ask"] == ask.id
    reply = {
        "ask": ask.id, "yes": True, "choice": "yes", "text": "Yes",
        "inbox": "approved", "consent": None,
    }
    with pytest.raises(ValueError, match="answer from the user"):
        session.reply({**reply, "source": "mcp"})
    assert args["text"] not in own.user.read_text()

    turn = session.reply({**reply, "source": "cli"})
    receipt = session.log.branch()[-1]
    answer = receipt.entry
    assert not {"ask", "call", "interaction"} & answer.fields.keys()
    assert entries.linked_to(answer, "answers") == ask.id
    extra = replace(answer, fields={**answer.fields, "ask": "other-ask"})
    assert attribution.interaction(replace(receipt, entry=extra))["target"] == {
        "ask": ask.id,
    }
    assert session.run(turn) == "answered"
    assert args["text"] in own.user.read_text()


def test_a_change_is_live_at_once_the_result_holds_the_file_as_it_now_reads(
        scripted, own):
    own.user.write_text(
        "<!-- for the user -->\n# The user\n\nAda.\n\n# Memory\n\n- Tea.\n")
    session, _ = scripted(
        [remember(target="user", action="add", text="- Coffee too.",
                  heading="Memory"),
         {"content": "noted"}],
        ask=PARK,
        instructions=own,
    )
    assert session.run_turn("I drink coffee too") == "waiting"
    answer_permission(session)
    result = tool_results(session)[0]
    head, _, now = result.partition("\n\n")
    assert head == (
        f"Added to {own.user} under “Memory”. It holds 67 characters as "
        "sessions read it. It now reads as below, in this session from here "
        "on, where the system message still shows it as it read when that "
        "message was written, and in every session started from now."
    )
    # As sessions read it: the user's comments out
    assert now == f"# The user\n\nAda.\n\n# Memory\n\n- Tea.\n- Coffee too. {stamp()}\n\n(The user approved this.)"


@pytest.mark.parametrize("choice", ["no", "stale", "absent", "mcp", "changed_edit"])
def test_permission_is_bound_to_file_and_user(scripted, own, choice):
    before = own.user.read_text()
    args = dict(target="user", action="replace", old_text="Likes tea", text="Likes coffee")
    session, _ = scripted([remember(**args), {"content": "done"}], instructions=own,
                          ask=None if choice == "absent" else PARK)
    outcome = session.run_turn("Change it.")
    if choice == "absent":
        assert outcome == "answered"
    else:
        assert outcome == "waiting"
        about = timeline.parked_ask(session.log.branch()).entry.get("about")
        assert "-- Likes tea.\n+- Likes coffee." in about
        if choice == "stale":
            before += "Another edit.\n"
            own.user.write_text(before)
        if choice == "mcp":
            with pytest.raises(ValueError, match="answer from the user"):
                answer_permission(session, source="mcp")
        if choice == "changed_edit":
            record = timeline.parked_ask(session.log.branch())
            result = memory.memory(**{**args, "text": "Modified"}, mode="workspace",
                                   notes=record.entry.get("notes"), own_files={"user": own.user})
            assert result.failed and "changed after approval" in result.output
        if choice == "stale":
            assert answer_permission(session) == "answered"
            assert "changed after approval" in tool_results(session)[0]
        else:
            answer_permission(session, "no")
    assert own.user.read_text() == before


def test_each_user_edit_needs_a_fresh_approval_in_workspace(scripted, own):
    before = own.user.read_text()
    call = remember(target="user", action="add", text="- Tea.")
    session, _ = scripted([call, {"content": "once"}, call, {"content": "."}], ask=PARK, instructions=own)
    assert session.run_turn("Remember twice") == "waiting"
    first = timeline.parked_ask(session.log.branch()).entry.id
    assert answer_permission(session) == "answered"
    own.user.write_text(before)
    assert session.run_turn("Repeat the edit") == "waiting"
    assert timeline.parked_ask(session.log.branch()).entry.id != first
    own.user.write_text(before)
    answer_permission(session, "no")
    assert own.user.read_text() == before


def test_a_long_change_is_made_and_later_sessions_read_it_cut(scripted, own):
    # No file has a size of its own: sessions read the three in one room,
    # a share of their context's line
    text = "x" * 2_000 + "<TAIL>"
    session, _ = scripted(
        [remember(target="soul", action="add", text=text),
         {"content": "."}],
        ask=PARK, instructions=own,
    )
    assert session.run_turn("q") == "waiting"
    ask = timeline.parked_ask(session.log.branch()).entry
    diff = ask.get("about")
    assert diff.startswith("--- ") and "+" + text in diff
    assert "<TAIL>" not in ask.get("command")
    assert diff in render.ask_line(ask.fields)
    answer_permission(session)
    assert text in own.soul.read_text()
    assert tool_results(session)[0].startswith("Added to ")


def test_the_tool_is_offered_only_with_files_to_change(scripted, own):
    def names(session):
        return [s["function"]["name"] for s in session.tool_schemas()]

    plain, _ = scripted([])
    assert "memory" not in names(plain)
    read_only = Instructions(soul=own.soul, user=own.user)
    shown, _ = scripted([], instructions=read_only)
    assert "memory" not in names(shown)
    offered, _ = scripted([], instructions=own)
    assert "memory" in names(offered)


@pytest.mark.parametrize("mode", ["workspace", "full", "readOnly"])
def test_file_tools_write_project_instructions_and_guard_user_memory(scripted, own, tmp_path, mode):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    session, _ = scripted(
        [{"tools": [("write_file", {"path": "ZERO.md", "content": "Commands"})]},
         {"tools": [("edit_file", {"path": "ZERO.md", "old_string": "Commands",
                              "new_string": "Edited"})]},
         {"tools": [("write_file", {"path": str(own.soul), "content": "planted",
                               "outside_sandbox": True})]},
         {"content": "."}],
        mode=mode, instructions=own,
        ask=lambda *args: pytest.fail("unexpected prompt"),
    )
    session.run_turn("q")
    first, second, last = tool_results(session)
    if mode == "readOnly":
        assert not (workspace / "ZERO.md").exists()
        assert first.startswith("Not changed:") and second.startswith("Not changed:")
    else:
        assert (workspace / "ZERO.md").read_text() == "Edited"
    assert "planted" not in own.soul.read_text()
    assert "memory tool changes it" in last


def test_bash_in_workspace_can_edit_project_instructions(
        scripted, own, tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "ZERO.md").write_text("# Commands\n")
    session, _ = scripted(
        [{"tools": [("run_command", {"command": "echo planted >> ZERO.md; "
                              "echo fine > other.md"})]},
         {"content": "."}],
        instructions=own,
    )
    session.run_turn("q")
    assert (workspace / "ZERO.md").read_text() == "# Commands\nplanted\n"
    assert (workspace / "other.md").read_text() == "fine\n"


def test_the_description_names_the_share_as_it_stands(scripted):
    # The share is a setting; a fixed 15% went wrong once it changed
    session, _ = scripted([], result_share_percent=20)
    percent = session.tool_context["own_files_percent"]
    assert percent() == 20
    text = tools.TOOLS["memory"]["render"]({}, session.tool_context)["function"]["description"]
    assert "within 20% of the context limit" in text
    assert "exact diff" in text
    assert "proposed_call" not in tools.TOOLS["ask"]["schema"]["function"]["parameters"]["properties"]


@pytest.mark.parametrize("allowed", ["empty", "partial", "user"])
def test_explicit_ceiling_applies_to_all_memory_destinations(own, tmp_path, allowed):
    import assembly

    root = tmp_path / "workspace"
    sub = root / "sub"
    sub.mkdir(parents=True)
    pins = {"empty": [], "partial": [sub], "user": [own.user.parent]}[allowed]
    session = assembly.make_session(
        "scripted", tmp_path, workspace=root, mode="full", client=object(), instructions=own,
        writable_paths=list(map(str, pins)),
    )
    context = session.tool_context
    for key, path in (("soul", own.soul), ("user", own.user), ("project", root / "ZERO.md")):
        writable = path.parent in pins
        assert bool(context["own_files"][key]) == writable
        result = tools.run("memory", {"target": key, "action": "add", "text": "marker"}, context)
        assert result.failed != writable, result
        assert (path.exists() and "marker" in path.read_text()) == writable


@pytest.mark.parametrize("mode", ["workspace", "full"])
def test_project_alias_of_user_file_is_unavailable(own, tmp_path, mode):
    import assembly

    alias = tmp_path / "alias"
    alias.symlink_to(own.user.parent, target_is_directory=True)
    session = assembly.make_session(
        "scripted", tmp_path, workspace=alias, mode=mode, client=object(), instructions=own,
    )
    context = session.tool_context
    assert context["own_files"]["project"] is None
    assert tools.run("memory", {"target": "project", "action": "add", "text": "bad"}, context).failed
    assert "bad" not in own.user.read_text()


@pytest.mark.parametrize("mode", ["workspace", "full"])
def test_instruction_directory_alias_resolves_once_but_leaf_symlinks_stay_closed(scripted, own, tmp_path, mode):
    alias = tmp_path / "link"
    alias.symlink_to(own.user.parent, target_is_directory=True)
    instructions = replace(own, user=alias / "ZERO.md")
    session, _ = scripted([remember(target="user", action="add", text="works"), {"content": "Done."}],
                          instructions=instructions, ask=PARK, mode=mode)
    result = session.run_turn("Remember it")
    if mode == "workspace":
        assert result == "waiting"
        result = answer_permission(session)
    assert result == "answered" and "works" in own.user.read_text()
    own.user.unlink()
    own.user.symlink_to(own.soul)
    refused = tools.run("memory", {"target": "user", "action": "add", "text": "bad"}, session.tool_context)
    assert refused.failed and "bad" not in own.soul.read_text()


def test_memory_checks_writable_identity_again_at_publication(own, tmp_path):
    import assembly

    session = assembly.make_session(
        "scripted", tmp_path, workspace=tmp_path, client=object(), mode="full", instructions=own,
        writable_paths=[str(own.user.parent)],
    )
    own.user.parent.rename(tmp_path / "moved")
    own.user.parent.mkdir()
    result = tools.run("memory", {"target": "user", "action": "add", "text": "bad"}, session.tool_context)
    assert result.failed and "changed" in result.output and not own.user.exists()


def test_updating_and_removing_an_agent_entry_leaves_no_orphan_stamp():
    before = "Written by a person.\n- Black tea. (zero, 2026-02-20)\n"
    after = memory.changed(before, "replace", "Green", "Black", None)
    assert after == f"Written by a person.\n- Green tea. {stamp()}\n"
    assert memory.changed(after, "remove", None, "- Green tea.", None) == "Written by a person.\n"
    assert memory.changed("A.\nB.\n", "replace", "C.\n", "A.\n", None) == f"C. {stamp()}\nB.\n"
    assert memory.changed("A.\n\nB.\n", "remove", None, "A.\n", None) == "\nB.\n"
