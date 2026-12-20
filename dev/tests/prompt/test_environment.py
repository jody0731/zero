"""Where and when ZERO is: the environment its system message states, and
what it says again when that changed under a running session."""

import pytest

from core import entries
import paths
from components.prompt import hooks
from components.prompt.prompts import PROMPTS
from components.sandbox.sandbox import Scratch
from server.turn_runner import switch_note


def environment_notes(session):
    return [
        r
        for r in session.log.records()
        if entries.has(r.entry, "note") and r.entry.get("kind") == "environment"
    ]


def test_a_restart_s_new_scratch_folder_is_told_once(scripted):
    # The system message keeps naming the folder it was written with; a
    # restart gives the session a new one (a run once wrote to the old)
    session, model = scripted([{"content": "one"}, {"content": "two"},
                               {"content": "three"}])
    box = session.tool_context["sandbox"]
    session.run_turn("first")
    assert box.private_tmp() in session.entries[0].get("text")
    assert not environment_notes(session)
    # What a restarted server hands the session
    box.scratch, box.tmp = Scratch(), None
    session.run_turn("second")
    session.run_turn("third")
    [note] = environment_notes(session)
    assert note.entry.get("text") == PROMPTS.notice("environment_delta", lines="- $TMPDIR: " + box.private_tmp())
    assert note.entry.get("text") == (
        f'<notice from="environment">\nEnvironment updated\n- $TMPDIR: {box.private_tmp()}\n</notice>'
    )
    # The second turn read it after its own message
    assert model.calls[1][-1]["content"] == note.entry.get("text")


def test_a_session_without_a_scratch_folder_is_told_nothing(scripted):
    session, _ = scripted([{"content": "one"}], mode="full")
    session.run_turn("first")
    assert not environment_notes(session)


@pytest.mark.parametrize("refresh", ["code", "model", "fresh"])
def test_only_retained_notices_override_a_refreshed_opening(scripted, monkeypatch, refresh):
    first, _ = scripted([{"content": "one"}], mode="workspace")
    first.run_turn("first")
    second, _ = scripted([{"content": "two"}], mode="full", log=first.log)
    second.run_turn("second")
    [prior] = environment_notes(second)
    assert "- mode: full —" in prior.entry.get("text")

    resumed, model = scripted([{"content": "reply"}] * 2, mode="workspace", log=first.log)
    if refresh == "code":
        monkeypatch.setitem(PROMPTS.system, "identity", PROMPTS.system["identity"] + "\n")
    elif refresh == "model":
        resumed.rebuild_system("model")
    else:
        assert not resumed.compact("round", handoff="Continue.", fresh=True)
    resumed.run_turn("third")
    resumed.run_turn("fourth")
    opening = model.calls[0][0]["content"]
    assert opening != first.entries[0].get("text")
    assert opening == model.calls[1][0]["content"]
    mode = next(line for line in opening.splitlines() if line.startswith("- mode: workspace —"))
    scratch = resumed.tool_context["sandbox"].private_tmp()
    assert f"- $TMPDIR: {scratch}" in opening
    expected = [] if refresh == "fresh" else [
        prior.entry.get("text"),
        PROMPTS.notice("environment_delta", lines=f"{mode}\n- $TMPDIR: {scratch}"),
    ]
    for call in model.calls:
        notices = [item["content"] for item in call if item["role"] == "user"
                   and item["content"].startswith('<notice from="environment">')]
        assert notices == expected


def test_a_switch_supersedes_the_snapshot_until_the_next_change(scripted):
    initial, _ = scripted([{"content": "one"}], mode="full", network="off")
    initial.run_turn("first")
    online, _ = scripted([{"content": "two"}], mode="full", network="on", log=initial.log)
    online.write("note", kind="switch", to={"network": "on"},
                 settings={**initial.settings, "network": "on"},
                 text=switch_note({"network": ("off", "on")}, online))
    online.run_turn("second")
    assert not environment_notes(online)

    resumed, model = scripted([{"content": "three"}], mode="full", network="off", log=initial.log)
    resumed.run_turn("third")
    [note] = environment_notes(resumed)
    network = next(line for line in model.calls[0][0]["content"].splitlines()
                   if line.startswith("- network: off —"))
    assert note.entry.get("text") == PROMPTS.notice("environment_delta", lines=network)


def test_the_system_message_states_zero_s_version(scripted, monkeypatch):
    # ZERO once read a backup's file name as the
    # version it runs, which nothing it read stated
    monkeypatch.setattr(hooks, "ZERO_VERSION", "1.2.3")
    session, _ = scripted([{"content": "one"}])
    session.run_turn("first")
    assert "\n- version: 1.2.3\n" in session.entries[0].get("text")


def test_a_zero_without_its_changelog_states_no_version(scripted, monkeypatch):
    monkeypatch.setattr(hooks, "ZERO_VERSION", None)
    session, _ = scripted([{"content": "one"}])
    session.run_turn("first")
    assert "version" not in session.entries[0].get("text")


def test_the_stated_version_is_this_zero_s_own():
    # Read once when its process starts (paths.py reads the CHANGELOG)
    assert hooks.ZERO_VERSION and hooks.ZERO_VERSION == paths.changelog_version()
