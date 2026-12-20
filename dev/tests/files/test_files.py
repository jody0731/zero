"""The file tools (read, write, edit), their wall and the stale check.

They run real bwrap, as the sandbox's tests do: sandboxed_io does its disk work
through the session's own sandbox. Each checks the files from outside.
"""

import json
import uuid
from pathlib import Path

import pytest

from core import tools
from core import entries
from helpers import entry_records, tool_results
from components.files import seen
from components.files import tool as files
from components.sandbox.sandbox import Outside, Sandbox, Unsandboxed

@pytest.fixture
def box(tmp_path):
    return Sandbox(tmp_path / "workspace")


def call(name, **args):
    return {"tools": [(name, args)]}


def read(box, path, **options):
    return files.read_file(path, sandbox=box, **options)


# read


def test_read_numbers_lines_from_one(box):
    box.workspace.mkdir()
    (box.workspace / "a.txt").write_text("one\ntwo\nthree\n")
    assert read(box, "a.txt") == "1→one\n2→two\n3→three"


def test_read_takes_a_range_and_says_how_to_go_on(box):
    box.workspace.mkdir()
    (box.workspace / "a.txt").write_text("".join(f"l{n}\n" for n in range(1, 11)))
    out = read(box, "a.txt", offset=3, limit=2)
    path = box.workspace / "a.txt"
    assert out == f"3→l3\n4→l4\n\n[Lines 3–4 of 10; offset 5 goes on.]"
    assert str(path) not in out
    assert read(box, "a.txt", offset=10) == "10→l10"


def test_read_gives_every_line_whole_and_says_how_it_was_sized(box):
    # Its share of the context's room is the context component's to judge
    # (context/test_context.py): a read with a limit is ZERO's own size, one
    # without names the file that holds it whole
    box.workspace.mkdir()
    body = "".join("z" * 2000 + f"{n}\n" for n in range(3000))
    (box.workspace / "a.txt").write_text(body)
    notes = {}
    out = read(box, "a.txt", notes=notes)
    assert out.count("\n") == 2999 and out.endswith("z" * 2000 + "2999")
    assert notes["whole_at"] == str(box.workspace / "a.txt")
    assert "sized" not in notes
    notes = {}
    read(box, "a.txt", offset=2, limit=5, notes=notes)
    assert notes["sized"] is True and "whole_at" not in notes


def test_read_refuses_what_isnt_text(box):
    box.workspace.mkdir()
    (box.workspace / "bin").write_bytes(b"\x00\x01\x02")
    (box.workspace / "sub").mkdir()
    assert "is binary" in read(box, "bin")
    assert "0 entries" in read(box, "sub")
    (box.workspace / "sub/dir").mkdir()
    (box.workspace / "sub/note").write_text("ok")
    assert read(box, "sub", limit=1).endswith("Next offset 2.\ndir/")
    assert read(box, "sub", offset=2).endswith("\nnote")
    assert "doesn't exist" in read(box, "missing.txt")
    (box.workspace / "e").write_text("")
    assert read(box, "e") == f"{box.workspace / 'e'} is empty."


def test_read_says_when_an_offset_is_past_the_end(box):
    box.workspace.mkdir()
    (box.workspace / "a.txt").write_text("one\n")
    assert "has 1 lines; offset 5 is past its end" in read(box, "a.txt", offset=5)
    assert "whole number from 1" in read(box, "a.txt", offset=0)


def test_read_shows_a_crlf_file_without_its_carriage_returns(box):
    box.workspace.mkdir()
    (box.workspace / "a.txt").write_bytes(b"one\r\ntwo\r\n")
    assert read(box, "a.txt") == "1→one\n2→two"


def test_read_notes_the_contents_hash_for_the_stale_check(box):
    box.workspace.mkdir()
    (box.workspace / "a.txt").write_text("one\n")
    notes = {}
    read(box, "a.txt", notes=notes)
    assert notes["file"]["seen"] == seen.sha(b"one\n")
    assert notes["file"]["path"] == str(box.workspace / "a.txt")


# the wall


def test_the_sandbox_hides_and_protects_what_it_does_for_bash(tmp_path, visible_dir):
    hidden = visible_dir / "zero-config"
    hidden.mkdir()
    (hidden / "keys.toml").write_text("secret\n")
    box = Sandbox(tmp_path / "workspace", private=[hidden])
    box.workspace.mkdir()
    assert "doesn't exist" in read(box, str(hidden / "keys.toml"))
    target = visible_dir / "outside.txt"
    out = files.write_file(str(target), "x", sandbox=box)
    assert out.startswith("Not changed:") and "Read-only file system" in out
    assert "This ran in the sandbox" in out
    assert not target.exists()


def test_tmp_is_the_machines_and_the_scratch_is_where_it_says(box):
    # One path, one place: /tmp is the machine's, read-only; the session's
    # scratch folder is written at the path the model names
    box.workspace.mkdir()
    name = f"/tmp/zero-files-{uuid.uuid4().hex}"
    out = files.write_file(name, "hi\n", sandbox=box)
    assert out.startswith("Not ") and "Read-only file system" in out
    assert "This ran in the sandbox" in out and "$TMPDIR" in out
    assert not Path(name).exists()
    scratch = Path(box.private_tmp()) / "note.txt"
    assert files.write_file(str(scratch), "hi\n", sandbox=box).startswith("Created")
    assert scratch.read_text() == "hi\n"


def test_a_read_only_sandbox_refuses_writes(tmp_path):
    ro = Sandbox(tmp_path / "ws", read_only=True)
    ro.workspace.mkdir()
    out = files.write_file("a.txt", "x", sandbox=ro)
    assert "Read-only file system" in out and not (ro.workspace / "a.txt").exists()


def test_a_workspace_of_root_is_read_only():
    assert Sandbox("/").read_only


def test_outside_runs_bare_when_approved(tmp_path, visible_dir):
    inside = Sandbox(tmp_path / "ws")
    inside.workspace.mkdir()
    target = visible_dir / "out.txt"
    out = files.write_file(
        str(target), "x", outside_sandbox=True, sandbox=inside,
        outside=Outside(inside.workspace, sandbox=inside),
    )
    assert out.startswith("Created") and target.read_text() == "x"
    refused = files.write_file(str(visible_dir / "b.txt"), "x", outside_sandbox=True,
                          sandbox=inside)
    assert "isn't available in this session" in refused


def test_unsandboxed_writes_anywhere_the_user_can(tmp_path, visible_dir):
    bare = Unsandboxed(tmp_path / "ws")
    bare.workspace.mkdir()
    assert files.write_file(str(visible_dir / "c.txt"), "x", sandbox=bare).startswith(
        "Created"
    )


# write and edit, with the stale check and the kept bytes


@pytest.fixture
def memory(tmp_path):
    """A SeenFiles over a log the test fills by hand with tool records."""

    class FakeLog:
        path = tmp_path / "sessions" / "s.jsonl"

        def __init__(self):
            self.items = []

        def records(self):
            return self.items

        def branch(self):
            return self.items

    log = FakeLog()
    mem = seen.SeenFiles(lambda: log)
    mem.log = log
    return mem


def ran(mem, notes):
    """The tool record a session writes after a call, with its notes."""
    mem.log.items.extend(entry_records([{
        "type": "tool", "ran": True, "seq": len(mem.log.items) + 1,
        "notes": notes,
    }]))


def test_write_creates_with_folders_and_notes_its_hash(box, memory):
    box.workspace.mkdir()
    notes = {}
    out = files.write_file("deep/new.txt", "a\nb\n", sandbox=box, notes=notes,
                      files=memory)
    path = box.workspace / "deep" / "new.txt"
    assert out == f"Created {path} (2 lines)."
    assert path.read_text() == "a\nb\n"
    assert notes["file"]["before"] is None
    assert notes["file"]["after"] == seen.sha(b"a\nb\n")


def test_write_refuses_an_existing_file_never_read(box, memory):
    box.workspace.mkdir()
    (box.workspace / "a.txt").write_text("old\n")
    out = files.write_file("a.txt", "new\n", sandbox=box, files=memory)
    assert "exists, and this session hasn't read it" in out
    assert (box.workspace / "a.txt").read_text() == "old\n"


def test_write_replaces_a_file_read_and_notes_the_old_hash(box, memory):
    box.workspace.mkdir()
    (box.workspace / "a.txt").write_text("old\nfile\n")
    notes = {}
    read(box, "a.txt", notes=notes)
    ran(memory, notes)
    notes = {}
    out = files.write_file("a.txt", "new\n", sandbox=box, notes=notes, files=memory)
    assert out.endswith("(1 lines; it had 2).")
    assert notes["file"]["before"] == seen.sha(b"old\nfile\n")


def test_a_file_changed_since_it_was_read_isnt_changed(box, memory):
    box.workspace.mkdir()
    path = box.workspace / "a.txt"
    path.write_text("one\n")
    notes = {}
    read(box, "a.txt", notes=notes)
    ran(memory, notes)
    path.write_text("someone else's\n")
    for out in (
        files.write_file("a.txt", "mine\n", sandbox=box, files=memory),
        files.edit_file("a.txt", "someone", "no one", sandbox=box, files=memory),
    ):
        assert "changed since this session last read or wrote it" in out
    assert path.read_text() == "someone else's\n"


def test_edit_replaces_one_exact_match_and_says_where(box, memory):
    box.workspace.mkdir()
    path = box.workspace / "conf"
    path.write_text("a = 1\nport = 8080\nb = 2\n")
    notes = {}
    out = files.edit_file("conf", "port = 8080", "port = 9090", sandbox=box,
                     notes=notes, files=memory)
    assert out == f"Edited {path}: line 2 (1 replacement)."
    assert path.read_text() == "a = 1\nport = 9090\nb = 2\n"
    assert notes["file"]["before"] == seen.sha(b"a = 1\nport = 8080\nb = 2\n")


def test_multi_hunk_edit_commits_once_or_leaves_every_byte_alone(box, memory):
    box.workspace.mkdir()
    path = box.workspace / "config"
    original = b"a = 1\r\nb = 2\r\n"
    path.write_bytes(original)
    edits = [
        {"old_string": "a = 1", "new_string": "a = 3"},
        {"old_string": "missing", "new_string": "b = 4"},
    ]
    notes = {}
    issue = files.edit_file("config", edits=edits, sandbox=box, files=memory, notes=notes)
    assert "Edit 2" in issue and path.read_bytes() == original and "file" not in notes
    edits[1]["old_string"] = "b = 2"
    out = files.edit_file("config", edits=edits, sandbox=box, files=memory, notes=notes)
    assert "2 replacements" in out and notes["file"]["before"] == seen.sha(original)
    assert path.read_bytes() == b"a = 3\r\nb = 4\r\n"
    assert files.edit_problem({"edits": edits, "old_string": "a", "new_string": "b"})


def test_overlapping_matches_refuse_the_whole_edit(box, memory, monkeypatch):
    box.workspace.mkdir()
    path = box.workspace / "f"
    path.write_bytes(b"aaaXYZ")
    edits = [{"old_string": "XYZ", "new_string": "Z"},
             {"old_string": "aa", "new_string": "b"}]
    with monkeypatch.context() as check:
        check.setattr(files, "store", lambda *args: pytest.fail("ambiguous edit wrote to disk"))
        assert "Edit 2: Not changed" in files.edit_file("f", edits=edits, sandbox=box, files=memory)
        assert "Not changed" in files.edit_file("f", "aa", "b", sandbox=box, files=memory)
    assert path.read_bytes() == b"aaaXYZ"
    result = files.edit_file("f", "aa", "b", replace_all=True, sandbox=box, files=memory)
    assert "1 replacement" in result and path.read_bytes() == b"baXYZ"


def test_edit_needs_a_unique_match_unless_replace_all(box):
    box.workspace.mkdir()
    path = box.workspace / "f"
    path.write_text("x\nx\n")
    out = files.edit_file("f", "x", "y", sandbox=box)
    assert out == f"Not changed: old_string occurs 2 times in {path}; " \
                  "replace_all replaces every one."
    assert files.edit_file("f", "x", "y", replace_all=True, sandbox=box).endswith(
        "(2 replacements)."
    )
    assert path.read_text() == "y\ny\n"
    assert "isn't in" in files.edit_file("f", "nope", "y", sandbox=box)


def test_edit_refuses_empty_and_identical_strings(box):
    assert "old_string is empty" in files.edit_file("f", "", "y", sandbox=box)
    assert "are the same" in files.edit_file("f", "a", "a", sandbox=box)


def test_edit_keeps_crlf_endings(box):
    box.workspace.mkdir()
    path = box.workspace / "w.txt"
    path.write_bytes(b"one\r\ntwo\r\nthree\r\n")
    out = files.edit_file("w.txt", "two\nthree", "2\n3", sandbox=box)
    assert out.endswith("lines 2–3 (1 replacement).")
    assert path.read_bytes() == b"one\r\n2\r\n3\r\n"


def test_edit_keeps_a_files_permissions(box):
    box.workspace.mkdir()
    path = box.workspace / "run.sh"
    path.write_text("echo a\n")
    path.chmod(0o755)
    files.edit_file("run.sh", "echo a", "echo b", sandbox=box)
    assert path.stat().st_mode & 0o777 == 0o755


def test_edit_and_write_follow_a_link_to_its_target(box, visible_dir):
    box.workspace.mkdir()
    outside = visible_dir / "target.txt"
    outside.write_text("a\n")
    (box.workspace / "link").symlink_to(outside)
    out = files.edit_file("link", "a", "b", sandbox=box)
    # The target is outside the workspace: the wall stops it
    assert "Read-only file system" in out and outside.read_text() == "a\n"


# through a session: the registry, notes in the log, asks and the judge


def test_a_session_has_the_three_tools(scripted):
    session, _ = scripted([])
    names = {s["function"]["name"] for s in session.tool_schemas()}
    assert {"read_file", "write_file", "edit_file", "run_command", "job"} <= names
    read_schema = next(
        s for s in session.tool_schemas() if s["function"]["name"] == "read_file"
    )
    assert "its share of the context's room" in read_schema["function"]["description"]


def test_a_sessions_tool_records_carry_the_change(scripted, tmp_path):
    session, _ = scripted([
        call("write_file", path="n.txt", content="hi\n"),
        call("edit_file", path="n.txt", old_string="hi", new_string="ho"),
        {"content": "done"},
    ])
    session.run_turn("make n.txt")
    results = tool_results(session)
    assert results[0].startswith("Created") and results[1].startswith("Edited")
    notes = [r.entry.get("notes")["file"] for r in session.log.records()
             if entries.has(r.entry, "tool_result")]
    assert notes[0]["before"] is None and notes[1]["before"] == notes[0]["after"]
    # Hashes only: nothing beside the log
    log = session.log.path
    assert [p for p in log.parent.iterdir() if p.stem.startswith(log.stem)] == [log]


def test_writing_a_file_read_in_an_earlier_turn_works_after_a_restart(scripted):
    session, _ = scripted([
        call("write_file", path="n.txt", content="one\n"), {"content": "ok"},
    ])
    session.run_turn("make it")
    again, _ = scripted([
        call("write_file", path="n.txt", content="two\n"), {"content": "ok"},
    ], log=session.log)
    again.run_turn("change it")
    assert tool_results(again, 1)[0].startswith("Replaced")


def test_leaving_the_sandbox_asks_for_a_file_tool_too(scripted):
    asked = []

    def ask(call, why):
        asked.append(why)
        return False

    session, _ = scripted([
        call("write_file", path="/etc/x", content="x", outside_sandbox=True,
             reason="needs it"),
        {"content": "ok"},
    ], ask=ask)
    session.run_turn("go")
    assert asked and "and the network: needs it" in asked[0]
    assert tool_results(session)[0].startswith("Declined")


def test_readonly_refuses_a_file_tools_ask(scripted):
    session, _ = scripted([
        call("write_file", path="/etc/x", content="x", outside_sandbox=True),
        {"content": "ok"},
    ], mode="readOnly")
    session.run_turn("go")
    assert "readOnly, asks nothing" in tool_results(session)[0]


def test_tool_summaries_use_readable_text():
    def summary(name, **args):
        return tools.summary(name, args, json.dumps(args))

    assert summary("read_file", path="a", offset=3, limit=2) == "read a lines 3–4"
    text = summary("write_file", path="a", content="x" * 3000)
    assert text.startswith("write a (1 lines):\nxxx") and "1,000 more" in text
    edit = summary("edit_file", path="a", old_string="p", new_string="q")
    assert edit == "edit a: replace\np\nwith\nq"
    assert summary("run_command", command="ls") == "ls"


def test_write_and_edit_outside_sandbox_description_matches_session_context():
    from types import SimpleNamespace

    without = {
        s["function"]["name"]: s["function"]["parameters"]["properties"]["outside_sandbox"]["description"]
        for s in tools.schemas({}, {"outside": None})
        if s["function"]["name"] in ("write_file", "edit_file")
    }
    with_outside = {
        s["function"]["name"]: s["function"]["parameters"]["properties"]["outside_sandbox"]["description"]
        for s in tools.schemas({}, {"outside": SimpleNamespace(allow_network=True)})
        if s["function"]["name"] in ("write_file", "edit_file")
    }
    for tool_name in ("write_file", "edit_file"):
        assert without[tool_name] == "This session has no separate outside-sandbox execution path."
        assert "Request the user's filesystem permissions" in with_outside[tool_name]
        assert "out-of-scope write" in with_outside[tool_name]


@pytest.mark.parametrize("approved", [False, True])
def test_file_tools_review_only_the_crossing_without_an_escape_flag(scripted, tmp_path, approved):
    asked = []

    def ask(call, why):
        asked.append(call)
        return approved

    target = tmp_path / "outside"
    session, _ = scripted([
        call("write_file", path="ZERO.md", content="notes"),
        call("edit_file", path="ZERO.md", old_string="notes", new_string="new"),
        call("write_file", path=str(target), content="initial"),
        call("edit_file", path=str(target), old_string="initial", new_string="updated"),
        {"content": "done"},
    ], ask=ask)
    session.run_turn("write notes and update the shared document")
    assert (tmp_path / "workspace" / "ZERO.md").read_text() == "new"
    assert len(asked) == 2, tool_results(session)
    if approved:
        assert target.read_text() == "updated"
    else:
        assert not target.exists()
