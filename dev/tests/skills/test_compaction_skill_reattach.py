"""Skill carry across context boundaries and model request formats."""

import json

import pytest

import settings
from components.context import compaction, room
from components.model.apis import chat_completions, google_interactions, responses
from components.skills import entries as skill_entries
from components.skills.hooks import Skills
from core.prompts import load_prompts
from core import entries, replay, tools
from test_skills import make_skill, places

ACTIVE = "Use the ongoing release instructions."
FINISHED = "Use the completed review instructions."
ACTIVE_SECTION = "## Active skills to keep"


def read_skills(*names):
    return {"tools": [("skills", {"action": "read", "name": name}) for name in names]}


def selection(*names, summary="## Next\n- Continue the release."):
    lines = "\n".join(f"- {name}" for name in names) or "- (none)"
    return "\n\n".join(filter(None, (summary, f"{ACTIVE_SECTION}\n{lines}")))


def start_skills(places):
    active = make_skill(places["own"], "active-skill", body=ACTIVE)
    finished = make_skill(places["own"], "finished-skill", body=FINISHED)
    make_skill(places["own"], "unloaded", body="Never authorized.")
    return active, finished


def boundary(session):
    return replay.latest_context_boundary(session.log.branch()).entry


def carried(entry):
    return tuple(child for child in entry.entries if child.type == "skills/reattached")


@pytest.mark.parametrize("fresh", (False, True))
def test_the_model_keeps_only_the_selected_loaded_skill(scripted, places, fresh):
    active, _ = start_skills(places)
    session, model = scripted([
        read_skills("active-skill", "finished-skill"), {"content": "Review finished."},
        {"content": "Release started."}, {"content": selection("active-skill", "unloaded")},
    ], skills=places["door"])
    session.run_turn("Load the two skills.")
    session.run_turn("Continue the release.")
    (active / "SKILL.md").write_text("---\nname: active-skill\ndescription: Release.\n---\nUpdated release steps.")
    errors = session.compact("user" if fresh else "user", fresh=fresh)
    assert not errors
    ask = model.calls[-1][-1]["content"]
    assert ACTIVE_SECTION in ask and "- active-skill: " in ask and "- finished-skill: " in ask
    assert "- unloaded:" not in ask
    handoff = boundary(session)
    assert replay.boundary_summary(handoff) == "## Next\n- Continue the release."
    child, = carried(handoff)
    assert child.origin == "system"
    kept, = child.get("skills")
    assert dict(kept) == {"name": "active-skill", "folder": str(active), "found_in": "zero", "source": "tool"}
    assert "Updated release steps." in child.get("text")
    assert ACTIVE not in child.get("text") and FINISHED not in child.get("text")
    assert child.get("unavailable") == ()
    assert sum(item is handoff for item in session.entries) == 1


def test_the_selections_use_exact_names_in_candidate_order_and_strip_the_section():
    summary = ("## Done\nReview.\n\n## active SKILLS to keep\n"
               "1. `second`: use for deploy\n* FIRST\n- first — relevant\n"
               "- unloaded\n- first - duplicate\n- (none)\n\n## Next\nDeploy.")
    clean, names = compaction.extract_selected_carry(summary, ("first", "second", "third", "first"))
    assert clean == "## Done\nReview.\n\n## Next\nDeploy."
    assert names == ("first", "second")
    assert compaction.extract_selected_carry("## Next\nDeploy.", ("first",)) == ("## Next\nDeploy.", ())


@pytest.mark.parametrize("names", (None, [], ["active-skill", "unloaded"]))
def test_direct_handoff_carries_only_explicit_loaded_names(scripted, places, names):
    start_skills(places)
    session, model = scripted([
        read_skills("active-skill", "finished-skill"), {"content": "Loaded."},
    ], skills=places["door"])
    session.run_turn("Load two skills.")
    assert not session.compact("user", "Deploy from here.", fresh=True, selected_carry=names)
    assert len(model.calls) == 2
    children = carried(boundary(session))
    if names:
        child, = children
        assert [item["name"] for item in child.get("skills")] == ["active-skill"]
        assert FINISHED not in child.get("text")
    else:
        assert not children


@pytest.mark.parametrize("has_summary", (False, True))
def test_clearing_alone_keeps_the_saved_child_and_counts_it_before_the_room_check(
        scripted, places, monkeypatch, tmp_path, has_summary):
    start_skills(places)

    @tools.tool(load_prompts(__file__))
    def long_result():
        return "long output " * 150

    monkeypatch.setitem(tools.TOOLS, long_result.__name__, long_result.declared)
    handoff = selection("active-skill", summary="Continue." if has_summary else "")
    session, model = scripted([
        {"content": "Loaded."}, {"content": handoff},
        {"tools": [("long_result", {})]}, {"content": "Result recorded."}, {"content": "Latest turn."},
    ], skills=places["door"])
    session.run_turn("/active-skill")
    assert not session.compact("user", fresh=True)
    old = boundary(session)
    child, = carried(old)
    session.run_turn("Record a long output.")
    session.run_turn("Latest turn.")

    def no_reread(*args, **kwargs):
        raise AssertionError("The clearing pass reread a carried instruction body.")

    monkeypatch.setattr(skill_entries, "instructions_of", no_reread)
    cost = 93_481
    count = room.entry_tokens

    def size(entry, *args, **kwargs):
        return cost if entry == child else count(entry, *args, **kwargs)

    checked = []

    def enough(records, at, after, limits, **caps):
        checked.append(after)
        assert after >= cost
        return True

    monkeypatch.setattr(room, "entry_tokens", size)
    monkeypatch.setattr(compaction, "leaves_room_for_steps", enough)
    record = compaction.compact(session, "line", 1_000, tmp_path, limits=settings.LiveSettings())
    assert record.entry.get("cleared_only")
    assert checked == [record.entry.get("tokens_after")]
    assert carried(record.entry) == (child,)
    saved, = tmp_path.glob("*-long_result.txt")
    expected = f"Continue.\n\n## Saved outputs\n- {saved}" if has_summary else ""
    assert replay.boundary_summary(record.entry) == expected
    assert record.entry in session.entries
    assert len(model.calls) == 5
    assert_wire_carry(session, ACTIVE)


def assert_wire_carry(session, phrase):
    for api, messages, role_key, user in (
        (responses, "input", "role", "user"),
        (google_interactions, "input", "type", "user_input"),
        (chat_completions, "messages", "role", "user"),
    ):
        body = api.request("scripted", session.entries)
        matching = [item for item in body[messages] if phrase in json.dumps(item)]
        item, = matching
        assert item[role_key] == user, (api.NAME, item)
        assert phrase not in (body.get("instructions") or body.get("system_instruction") or "")


@pytest.mark.parametrize("source", ("cli", "mcp"))
def test_user_only_authorization_survives_multiple_compactions_and_session_reload(scripted, places, source):
    make_skill(places["own"], "active-skill", body=ACTIVE, extra="disable-model-invocation: true\n")
    session, _ = scripted([{"content": "Loaded."}], skills=places["door"])
    session.run(session.open_turn("/active-skill", source=source))
    assert not session.compact("user", "First handoff.", fresh=True, selected_carry=["active-skill"])

    resumed, model = scripted([{"content": "Continued."}], log=session.log, skills=places["door"])
    assert_wire_carry(resumed, ACTIVE)
    resumed.run_turn("Continue.")
    assert ACTIVE in str(model.calls[0])
    assert not resumed.compact("user", "Second handoff.", fresh=True, selected_carry=["active-skill"])
    child, = carried(boundary(resumed))
    assert child.get("skills")[0]["source"] == "user"
    assert ACTIVE in child.get("text")
    assert_wire_carry(resumed, ACTIVE)


@pytest.mark.parametrize("change", ("deleted", "unreadable", "user-only", "shadowed"))
def test_a_model_loaded_skill_cannot_gain_authority_on_reread(scripted, places, change):
    active, _ = start_skills(places)
    session, _ = scripted([read_skills("active-skill"), {"content": "Loaded."}], skills=places["door"])
    session.run_turn("Load the skill.")
    file = active / "SKILL.md"
    if change == "deleted":
        file.unlink()
    elif change == "unreadable":
        file.write_bytes(b"\xff")
    elif change == "user-only":
        file.write_text("---\nname: active-skill\ndescription: New.\ndisable-model-invocation: true\n---\nPrivate.")
    else:
        make_skill(places["workspace"] / ".agents" / "skills", "active-skill", body="Private.",
                   extra="disable-model-invocation: true\n")
    assert not session.compact("user", "Continue.", fresh=True, selected_carry=["active-skill"])
    child, = carried(boundary(session))
    assert child.get("skills") == ()
    assert child.get("unavailable") == ("active-skill",)
    assert child.get("text") == "Selected skills no longer available on disk: active-skill."


def test_a_cleared_tail_result_is_eligible_and_an_uncleared_result_is_not(scripted, places):
    start_skills(places)
    session, _ = scripted([read_skills("active-skill"), {"content": "Loaded."}], skills=places["door"])
    session.run_turn("Load the skill.")
    records = session.log.branch()
    result, = [record for record in records if entries.has(record.entry, "tool_result")]
    hook = Skills(places["door"])
    assert hook.compaction_carry_candidates(session, None, (), records, {}) == ()
    cleared = {str(result.seq): "Saved in an earlier clearing."}
    candidates = hook.compaction_carry_candidates(session, None, (), records, cleared)
    assert [item.name for item in candidates] == ["active-skill"]
    child, = hook.compaction_carry(session, None, (), records, cleared, ("active-skill",))
    assert ACTIVE in child.get("text")


def test_clearing_carries_saved_text_for_skills_without_a_verbatim_tail_copy(scripted, places):
    active, _ = start_skills(places)
    session, _ = scripted([
        {"content": "Active loaded."}, {"content": "Finished loaded."}, {"content": "Loaded again."},
    ], skills=places["door"])
    session.run_turn("/active-skill")
    session.run_turn("/finished-skill")
    assert not session.compact(
        "user", "Continue.", fresh=True, selected_carry=["active-skill", "finished-skill"],
    )
    previous = boundary(session)
    session.run_turn("/finished-skill")
    (active / "SKILL.md").unlink()
    hook = Skills(places["door"])
    tail = replay.in_context(session.log.branch())
    child, = hook.compaction_carry(session, previous, (), tail, {}, None)
    assert [item["name"] for item in child.get("skills")] == ["active-skill"]
    assert ACTIVE in child.get("text") and FINISHED not in child.get("text")
    assert not child.get("unavailable")


def test_saved_orchestration_skill_survives_a_source_label_change(scripted, places, monkeypatch):
    folders = places["door"]
    session, _ = scripted([{"content": "Loaded."}] * 3, skills=folders)
    session.run_turn("/council")
    session.run_turn("/investigate")
    assert not session.compact(
        "user", "Continue.", fresh=True, selected_carry=["council", "investigate"],
    )
    previous = boundary(session)
    original = skill_entries.skill_text(folders.found().named("council"))
    monkeypatch.setitem(skill_entries.FROM, "builtin", "Updated source label")
    make_skill(places["own"], "council", body="A newer local version.")
    session.run_turn("/investigate")
    tail = replay.in_context(session.log.branch())
    child, = Skills(folders).compaction_carry(session, previous, (), tail, {}, None)
    assert [item["name"] for item in child.get("skills")] == ["council"]
    assert child.get("text") == original
    assert not child.get("unavailable")


def test_saved_skill_identity_requires_a_unique_name_and_folder_in_order():
    first = {"name": "council", "folder": "a & b", "found_in": "builtin"}
    second = {"name": "investigate", "folder": "c", "found_in": "builtin"}
    a = skill_entries.heading(**first) + "\nOriginal"
    b = skill_entries.heading(**second) + "\nOther"
    entry = {"skills": [first, second], "text": a + "\n\n" + b}
    assert skill_entries.saved_snippets(entry) == {"council": a, "investigate": b}
    for text in (a + "\n" + a + "\n" + b, b + "\n" + a, entry["text"].replace("a &amp; b", "c")):
        assert skill_entries.saved_snippets({**entry, "text": text}) is None


@pytest.mark.parametrize(("window", "kept_count"), ((180_000, 5), (24_000, 0)))
def test_carry_is_bounded_by_the_verified_input_window_alone(scripted, places, window, kept_count):
    names = [f"skill-{index}" for index in range(5)]
    for name in names:
        make_skill(places["own"], name, body=f"Use {name}. " + "Instructions. " * 600)
    session, model = scripted([{"content": "Loaded."}] * len(names), skills=places["door"],
                              compact_at_tokens=180_000)
    session.model.server.context_window = 180_000
    session.model.server.request_context_window = 180_000
    for name in names:
        session.run_turn(f"/{name}")
    session.model.server.request_context_window = window
    assert not session.compact("user", "Continue.", fresh=True, selected_carry=names)
    children = carried(boundary(session))
    assert sum(len(child.get("skills")) for child in children) == kept_count
    assert len(model.calls) == len(names)
