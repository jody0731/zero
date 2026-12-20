"""What the file tools remember (only what they saw), the restart note's
facts, and the agent's effort.

Undo isn't the harness's: ZERO handles destructive steps itself. The tools keep
hashes in the log, for the stale check and the restart note, and no copies.
"""

from pathlib import Path

import pytest

import assembly
import settings
from core import entries, timeline
from core.tools import TOOLS
from server import runtime as rt
from dev.evalkit.scripted import ScriptedModel
from helpers import entry_records
from test_runtime import log_of, send
# Imported for what it registers: write and edit in TOOLS
from components.files import tool as tool
from components.files import seen


def call(name, **args):
    return {"tools": [(name, args)]}


def answer(text="done"):
    return {"content": text}


def turn(runtime, text, sid=None, *, workspace=None):
    """Send a message and wait for the turn to settle; the session's id."""
    sid = send(runtime, text, session=sid, workspace=workspace)["session"]
    # Started once: a started runtime runs what is sent on its own, and a
    # second start would race its runner for the session's lock
    if not runtime.started:
        runtime.start()
    assert runtime.wait(timeout=10), "the runtime didn't go idle"
    return sid


@pytest.fixture
def workspace(tmp_path):
    folder = tmp_path / "workspace"
    folder.mkdir()
    return folder


def edited(make_runtime, workspace):
    """A session whose one turn writes notes.txt and edits conf."""
    (workspace / "conf").write_text("port = 8080\nhost = a\n")
    model = ScriptedModel([
        call("read_file", path="conf"),
        call("write_file", path="notes.txt", content="first\n"),
        call("edit_file", path="conf", old_string="8080", new_string="9090"),
        answer(),
    ])
    runtime = make_runtime({"change things": model})
    return runtime, turn(runtime, "change things", workspace=str(workspace))


# No copies


def test_write_and_edit_keep_no_copies_only_hashes(make_runtime, workspace, paths):
    runtime, sid = edited(make_runtime, workspace)
    log_path = paths.sessions / f"{sid}.jsonl"
    assert list(paths.sessions.iterdir()) == [log_path]
    notes = [
        r.entry.get("notes")["file"] for r in log_of(paths, sid)
        if entries.has(r.entry, "tool_result")
        and "after" in (r.entry.get("notes") or {}).get("file", {})
    ]
    assert [Path(n["path"]).name for n in notes] == ["notes.txt", "conf"]
    assert notes[0]["before"] is None
    assert notes[1]["before"] == seen.sha(b"port = 8080\nhost = a\n")
    assert notes[1]["after"] == seen.sha(b"port = 9090\nhost = a\n")


def test_the_file_tools_say_nothing_of_a_saved_copy():
    for name in ("write_file", "edit_file"):
        text = TOOLS[name]["schema"]["function"]["description"]
        assert "rewind" not in text and "copy" not in text


# The restart note's facts


def test_a_restart_note_names_the_files_changed_while_cut_off(scripted, tmp_path):
    from sessions.log import Log
    from test_resume import CutOff, FailingLog

    log = FailingLog(tmp_path / "session.jsonl", after=6)
    first, _ = scripted([
        call("write_file", path="todo.txt", content="a\n"),
        call("run_command", command="echo next"),
    ], log=log)
    with pytest.raises(CutOff):
        first.run_turn("work on todo")
    (tmp_path / "workspace" / "todo.txt").write_text("the user's change\n")
    second, _ = scripted([answer("asking first")], log=Log(log.path))
    second.resume()
    note = next(r.entry for r in reversed(second.log.records())
                if r.entry.get("kind") == "restarted")
    text = entries.text(note)
    assert "Nothing has come from the user since" in text
    assert "todo.txt" in text and "Changed since then" in text


# The effort


def test_the_model_call_sends_the_selected_effort(tmp_path, discovered):
    model = ScriptedModel([answer()])
    session = assembly.make_session(
        "deepseek/swift", tmp_path / "t", client=model,
        workspace=tmp_path / "ws", thinking_effort="low",
    )
    session.run_turn("go")
    assert model.options[0]["reasoning"] == {"effort": "low"}
    assert session.settings["thinking_effort"] == "low"


def test_effort_offers_the_model_default_and_explicit_levels():
    setting = settings.BY_NAME["thinking_effort"]
    assert setting.default == "default"
    assert setting.kind == "effort" and setting.choices == ()
    assert setting.group == "Default"


def test_a_new_session_takes_the_configs_effort_and_keeps_it(paths, tmp_path, discovered):
    info = {"workspace": str(tmp_path), "model": "deepseek/swift",
            "mode": "workspace", "title": "t"}
    model = ScriptedModel([answer()])
    session = assembly.server_session(paths, "s1", info, ask=None, client=model,
                                      instructions=None,
                                      config=lambda: {"thinking_effort": "max"})
    session.run_turn("hi")
    assert model.options[0]["reasoning"] == {"effort": "max"}
    again = assembly.server_session(paths, "s1", info, log=session.log, ask=None,
                                    client=ScriptedModel([]), instructions=None,
                                    config=lambda: {"thinking_effort": "low"})
    assert again.model.effort == "max"


def test_effort_switches_from_the_next_turn(make_runtime, paths):
    model = ScriptedModel([answer(), answer()])
    runtime = make_runtime({"hello": model})
    sid = turn(runtime, "hello")
    with pytest.raises(rt.Refused, match="Available efforts"):
        runtime.set_session(sid, thinking_effort="off")
    reply = runtime.set_session(sid, thinking_effort="high")
    assert reply["set"] == {"thinking_effort": "high"}
    with pytest.raises(rt.Refused, match="needs one thinking effort value"):
        runtime.set_session(sid, thinking_effort="two words")
    turn(runtime, "again", sid)
    records = log_of(paths, sid)
    switch = next(r for r in records if timeline.is_switch(r))
    assert switch.entry.get("to") == {"thinking_effort": "high"}
    assert timeline.settings_now(records)["thinking_effort"] == "high"
    assert timeline.running_with(records)["thinking_effort"] == "high"


def test_a_rewinds_note_names_the_files_written_on_the_part_it_leaves():
    from components.files.seen import ChangedFiles, written

    def tool(path, **file):
        return {"type": "tool", "ran": True,
                "notes": {"file": {"path": path, "real": path, **file}}}

    left = [tool("a.py", before=None, after="h1"), tool("b.md", seen="h2"),
            tool("a.py", before="h1", after="h3"), tool("c.txt", after="h4"),
            {"type": "tool", "ran": False, "notes": {"file": {
                "path": "d.py", "after": "h5"}}}]
    left = entry_records(left)
    assert written(left) == ["a.py", "c.txt"]
    assert ChangedFiles().rewound(None, left) == (
        "\nFiles the file tools wrote or edited there: a.py, c.txt.")
    assert ChangedFiles().rewound(None, left[1:2]) == ""
