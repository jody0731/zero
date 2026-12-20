"""Exact memory approvals survive server restart and keep user authority."""

import pytest

from core import entries, timeline

import assembly
from core.asking import PARK
from dev.evalkit.scripted import ScriptedModel
from components.prompt.instructions import Instructions
from components.skills.found import SkillFolders
from paths import skills_folder
from server.main import build_runtime
from server.services import Refused
from test_memory import remember
from test_park import FakeConsent, go
from test_runtime import send
from test_credentials import REF, TARGET
from credential_fixtures import seed_model_key
from test_writer import write_call


@pytest.fixture
def memory_runtime(paths, tmp_path):
    user = tmp_path / "notes" / "ZERO.md"
    user.parent.mkdir()
    user.write_text("# Memory\n\n- Existing.\n")
    own = Instructions(user=user, memory=True)

    def make(model, consent, **options):
        def session(sid, info, log=None, ask=PARK):
            return assembly.server_session(
                paths, sid, info, log=log, ask=ask, client=model, **options,
                instructions=own, workspace=tmp_path / "workspace",
                skills=SkillFolders(tmp_path / "workspace", skills_folder()),
            )
        return build_runtime(paths, session, model="scripted", mcp_servers=None,
                             make_consent=lambda model: consent)

    return make, user


@pytest.mark.parametrize("reply,choice,allowed", [
    ("Approve", "yes", True), ("No", "no", False),
    ("Go ahead", None, True), ("Only if you shorten it", None, False),
])
def test_direct_memory_approval_survives_restart_and_uses_only_user_approval(
        memory_runtime, reply, choice, allowed):
    make, user = memory_runtime
    args = {"target": "user", "action": "add", "text": "- Newly approved."}
    consent = FakeConsent([allowed])
    first = make(ScriptedModel([remember(**args)]), consent)
    try:
        sid = send(first, "save", mode="workspace")["session"]
        go(first)
        ask = timeline.parked_ask(first.log(sid).branch())
        assert args["text"] in ask.entry.get("about")
        assert "Newly approved" not in user.read_text()
    finally:
        first.stop()
    model = ScriptedModel([{"content": "finished"}])
    second = make(model, consent)
    try:
        go(second)
        assert second.store.open_ask(sid)["id"] == ask.entry.id
        fields = {} if choice is None else {"choice": choice}
        send(second, reply, session=sid, reply_to=ask.entry.id, **fields)
        go(second)
        assert ("Newly approved" in user.read_text()) is allowed
        assert second.store.open_ask(sid) is None
        records = second.log(sid).branch()
        answer = next(r for r in records if entries.has(r.entry, "answer"))
        inbox = answer.entry.get("inbox")
        assert not any(r.entry.get("steer") and r.entry.get("inbox") == inbox
                       for r in records)
        for messages in model.calls:
            for i, message in enumerate(messages):
                calls = message.get("tool_calls", [])
                if calls:
                    outputs = messages[i + 1:i + 1 + len(calls)]
                    assert [m.get("tool_call_id") for m in outputs] == [
                        call["id"] for call in calls]
        if choice is None:
            assert len(consent.seen) == 1
            assert args["text"] in consent.seen[0][0]["command"]
        else:
            assert consent.seen == []
    finally:
        second.stop()


DELETE = {"tools": [("credentials", {"action": "delete", "ref_id": REF})]}
MEMORY = {"target": "user", "action": "add", "text": "- Wave test change."}


def populated_vault(runtime):
    from test_credentials import configure

    configure()
    seed_model_key(TARGET, "synthetic")
    return runtime.services["credentials"].catalog


@pytest.mark.parametrize("operation", [DELETE, write_call()], ids=["credentials", "skill"])
@pytest.mark.parametrize("mode", ["workspace", "full"])
def test_protected_tool_approval_requires_a_human_after_restart(
        memory_runtime, mode, operation):
    make, _ = memory_runtime
    (tool, arguments), = operation["tools"]
    consent = FakeConsent()
    first = make(ScriptedModel([operation]), consent)
    vault = populated_vault(first)
    skill = skills_folder() / "census" / "SKILL.md"

    def refuse_mcp(runtime, sid, vault, ask_id):
        assert runtime.store.open_ask(sid)["requires_user"]
        with pytest.raises(Refused, match="needs an answer from the user"):
            send(runtime, "Approve", session=sid, source="mcp", reply_to=ask_id, choice="yes")
        assert runtime.store.open_ask(sid)["id"] == ask_id
        assert vault.list_entries() and not skill.exists()
        assert not any(entries.has(record.entry, "answer")
                       for record in runtime.read_branch(sid))

    try:
        sid = send(first, "Approve one change", mode=mode)["session"]
        go(first)
        ask = timeline.parked_ask(first.log(sid).branch()).entry
        assert ask.get("tool") == tool
        assert ask.get("notes")["requires_user"] is True
        refuse_mcp(first, sid, vault, ask.id)
    finally:
        first.stop()
        first.store.close()

    model = ScriptedModel([ {"content": "Done."}])
    second = make(model, consent)
    reopened_vault = second.services["credentials"].catalog
    try:
        go(second)
        refuse_mcp(second, sid, reopened_vault, ask.id)
        send(second, "Approve", session=sid, source="web", reply_to=ask.id, choice="yes")
        go(second)
        assert second.store.open_ask(sid) is None and model.done
        assert bool(reopened_vault.list_entries()) is (tool != "credentials")
        assert skill.exists() is (tool == "skills")
        results = [record.entry for record in second.read_branch(sid)
                   if entries.has(record.entry, "tool_result") and record.entry.get("tool") == tool]
        result, = results
        assert result.get("ran") and not result.get("failed")
        assert not consent.seen
    finally:
        second.stop()
        second.store.close()


@pytest.mark.parametrize("mode", ["readOnly", "workspace", "full"])
def test_real_turns_protect_memory_vault_and_skills(memory_runtime, mode):
    make, memory = memory_runtime
    model = ScriptedModel([remember(**MEMORY), write_call(), DELETE, {"content": "Done."}])
    runtime = make(model, FakeConsent())
    vault = populated_vault(runtime)
    try:
        sid = send(runtime, "Check protected operations", mode=mode)["session"]
        go(runtime)
        if mode in ("workspace", "full"):
            expected = ["skills", "credentials"]
            if mode == "workspace":
                expected.insert(0, "memory")
            for tool in expected:
                ask = runtime.store.open_ask(sid)
                assert ask["tool"] == tool
                send(runtime, "Approve", session=sid, reply_to=ask["id"], choice="yes")
                go(runtime)
        assert runtime.store.open_ask(sid) is None and model.done
        changed = mode in ("workspace", "full")
        assert ("Wave test change" in memory.read_text()) is changed
        assert (skills_folder() / "census" / "SKILL.md").exists() is changed
        assert bool(vault.list_entries()) is (not changed)
        results = [record.entry for record in runtime.read_branch(sid)
                   if entries.has(record.entry, "tool_result")]
        if not changed:
            assert len(results) == 3 and all(entry.get("denied") for entry in results)
    finally:
        runtime.stop()
        runtime.store.close()


@pytest.mark.parametrize("mode", ["workspace", "full"])
def test_unattended_turns_refuse_protected_changes(memory_runtime, mode):
    make, memory = memory_runtime
    model = ScriptedModel([
        remember(**MEMORY), write_call(), DELETE, {"content": "Checked."},
    ])
    runtime = make(model, FakeConsent(), unattended=True)
    vault = populated_vault(runtime)
    try:
        sid = send(runtime, "Check permissions", mode=mode, network="on")["session"]
        go(runtime)
        assert runtime.store.open_ask(sid) is None
        denied = [record.entry.get("tool") for record in runtime.read_branch(sid)
                  if entries.has(record.entry, "tool_result") and record.entry.get("denied")]
        assert denied == (["memory"] if mode == "workspace" else []) + ["skills", "credentials"]
        assert ("Wave test change" in memory.read_text()) == (mode == "full")
        assert vault.list_entries()
        assert not (skills_folder() / "census" / "SKILL.md").exists() and model.done
    finally:
        runtime.stop()
        runtime.store.close()


@pytest.mark.parametrize("mode", ["full", "workspace"])
@pytest.mark.parametrize("action", ["set", "reset"])
@pytest.mark.parametrize("stale", [False, True])
def test_system_prompt_change_binds_the_diff_across_restart(memory_runtime, mode, action, stale):
    from components.prompt import overrides
    make, _ = memory_runtime
    old = "First edition"
    overrides.prepare("prompt", "identity", old).commit()
    args = {"action": action, "id": "prompt.identity"}
    if action == "set":
        args["text"] = "New edition {model}"
    consent = FakeConsent([])
    first = make(ScriptedModel([{"tools": [("system_prompts", args)]}]), consent)
    try:
        sid = send(first, "adjust", mode=mode)["session"]
        go(first)
        ask = timeline.parked_ask(first.log(sid).branch())
        assert "-First edition" in ask.entry.get("about")
        assert "+" + (args.get("text") or "You are Z.E.R.O.") in ask.entry.get("about")
        assert first.store.open_ask(sid)["requires_user"]
        assert overrides.inspect("prompt", "identity")["source"] == old
    finally:
        first.stop()
    if stale:
        overrides.prepare("prompt", "identity", "User edit").commit()
    model = ScriptedModel([{"content": "finished"}])
    second = make(model, consent)
    try:
        go(second)
        with pytest.raises(Refused):
            send(second, "approve", session=sid, reply_to=ask.entry.id, choice="yes", source="mcp")
        send(second, "approve", session=sid, reply_to=ask.entry.id, choice="yes")
        go(second)
        item = overrides.inspect("prompt", "identity")
        assert item["source"] == ("User edit" if stale else args.get("text", item["default"]))
        assert not second.store.open_ask(sid)
        assert consent.seen == []
    finally:
        second.stop()


@pytest.mark.parametrize("source, options", [
    ("cli", {"unattended": True}), ("mcp", {"ask_policy": "park_for_user"}), ("cli", {"autonomous": True}),
])
def test_callers_and_unattended_agents_cannot_use_system_prompts(memory_runtime, source, options):
    from components.prompt import overrides
    make, _ = memory_runtime
    model = ScriptedModel([{"tools": [("system_prompts", {
        "action": "set", "id": "prompt.identity", "text": "A local change",
    })]}, {"content": "Done."}])
    runtime = make(model, FakeConsent([]), **options)
    try:
        sid = send(runtime, "Edit", mode="full", source=source)["session"]
        go(runtime)
        assert not runtime.store.open_ask(sid) and model.done
        assert not overrides.inspect("prompt", "identity")["customized"]
        schemas = runtime.harness(sid).tool_schemas()
        assert "system_prompts" not in {s["function"]["name"] for s in schemas}
        result, = [r.entry for r in runtime.read_branch(sid) if entries.has(r.entry, "tool_result")]
        assert result.get("failed") or result.get("denied") or not result.get("ran")
    finally:
        runtime.stop()
        runtime.store.close()
