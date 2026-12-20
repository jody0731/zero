"""Skills ZERO writes (skills/writer.py, write_skill): into its own skills
folder in its home, written whole, held to the standard, and available
immediately after approval."""

import os
import stat
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date

import pytest
from helpers import tool_results

from components.skills import writer
from components.skills.found import SkillFolders, parsed, read_file
from components.skills.tool import WRITE_CROSSING, write_summary
from core import entries, tools
from test_skills import make_skill, places


def write(own, name="census", description="Counts a repo's files by kind. "
          "Use it when asked what a repository holds.",
          instructions="Run scripts/count.sh in the repository.", **options):
    return writer.write(own, name, description, instructions, **options)


def hidden(own):
    return sorted(e.name for e in os.scandir(own) if e.name.startswith("."))


# ---------------------------------------------------------------- writing


def test_a_new_skill_is_written_whole_by_the_standard(places):
    own = places["own"]
    folder, replaced = write(own, files={
        "scripts/count.sh": "#!/bin/sh\nfind . -type f | wc -l\n",
        "reference.md": "Kinds by suffix.\n"})
    assert (folder, replaced) == (own / "census", False)
    fields, body = parsed(read_file(folder / "SKILL.md"))
    assert fields == {"name": "census", "description": (
        "Counts a repo's files by kind. Use it when asked what a repository "
        "holds.")}
    assert body == "Run scripts/count.sh in the repository."
    # A script runs as one
    assert os.stat(folder / "scripts" / "count.sh").st_mode & stat.S_IXUSR
    assert not os.stat(folder / "reference.md").st_mode & stat.S_IXUSR
    # Found as ZERO's own, with nothing hidden left beside it
    [skill] = places["door"].found(include_builtin=False).skills
    assert (skill.name, skill.found_in) == ("census", "zero")
    assert hidden(own) == []


def test_a_value_any_text_stays_one_value_in_the_frontmatter(places):
    folder, _ = write(places["own"], description="Reads: a: b, then --- and "
                      "\"quotes\" # not a comment", compatibility="needs  git")
    fields, _ = parsed(read_file(folder / "SKILL.md"))
    assert fields["description"] == ('Reads: a: b, then --- and "quotes" # '
                                     "not a comment")
    assert fields["compatibility"] == "needs git"


def test_writing_over_keeps_the_files_not_named_and_its_other_fields(places):
    own = places["own"]
    make_skill(own, "census", extra="license: MIT\n", files=("old.txt",
                                                            "notes/a.md"))
    folder, replaced = write(own, instructions="New steps.",
                             files={"old.txt": None, "new.txt": "n\n"})
    assert replaced is True
    assert not (folder / "old.txt").exists()
    assert (folder / "new.txt").read_text() == "n\n"
    assert (folder / "notes" / "a.md").exists()
    fields, body = parsed(read_file(folder / "SKILL.md"))
    assert fields["license"] == "MIT" and body == "New steps."
    assert hidden(own) == []


def test_concurrent_skill_edits_keep_both_files(places, monkeypatch):
    own = places["own"]
    folder = make_skill(own, "census")
    first_staged = threading.Event()
    release_first = threading.Event()
    second_started = threading.Event()
    second_staged = threading.Event()
    write_file = writer.write_file

    def staged_write(building, relative, text):
        if relative == "a.txt":
            first_staged.set()
            assert release_first.wait(4)
        elif relative == "b.txt":
            second_staged.set()
        write_file(building, relative, text)

    def second_edit():
        second_started.set()
        return write(own, files={"b.txt": "second"})

    monkeypatch.setattr(writer, "write_file", staged_write)
    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(write, own, files={"a.txt": "first"})
        try:
            assert first_staged.wait(4)
            second = workers.submit(second_edit)
            assert second_started.wait(4)
            assert not second_staged.wait(0.1)
        finally:
            release_first.set()
        assert first.result(timeout=4) == second.result(timeout=4) == (folder, True)
    assert (folder / "a.txt").read_text() == "first"
    assert (folder / "b.txt").read_text() == "second"
    assert hidden(own) == []


@pytest.mark.parametrize("replacement", ["mine", None])
def test_writing_or_deleting_a_symlinked_file_fails(places, tmp_path, replacement):
    outside = tmp_path / "outside.txt"
    outside.write_text("theirs\n")
    folder = make_skill(places["own"], "census")
    (folder / "data.txt").symlink_to(outside)
    with pytest.raises(writer.NotWritten, match="symlink"):
        write(places["own"], files={"data.txt": replacement})
    assert outside.read_text() == "theirs\n"
    assert (folder / "data.txt").readlink() == outside
    assert hidden(places["own"]) == []


@pytest.mark.parametrize("name, content", [("old", "updated"), ("new", "created"), ("old", None)])
def test_writing_or_deleting_through_a_symlinked_parent_fails(places, tmp_path, name, content):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "old").write_text("kept")
    own = places["own"]
    folder = make_skill(own, "census")
    old_skill = (folder / "SKILL.md").read_bytes()
    (folder / "linked").symlink_to(outside, target_is_directory=True)
    with pytest.raises(writer.NotWritten, match="symlink"):
        write(own, files={f"linked/{name}": content})
    assert (outside / "old").read_text() == "kept"
    assert not (outside / "new").exists()
    assert (folder / "linked").readlink() == outside
    assert (folder / "SKILL.md").read_bytes() == old_skill
    assert hidden(own) == []


def test_editing_a_skill_with_a_symlinked_skill_file_fails(places, tmp_path):
    own = places["own"]
    folder = make_skill(own, "census")
    path = folder / "SKILL.md"
    outside = tmp_path / "outside.md"
    path.rename(outside)
    original = outside.read_bytes()
    path.symlink_to(outside)
    with pytest.raises(writer.NotWritten, match="symlink"):
        write(own, instructions="New steps.")
    assert outside.read_bytes() == original
    assert path.readlink() == outside
    assert hidden(own) == []


def test_a_failed_write_leaves_the_old_skill_as_it_was(places, monkeypatch):
    own = places["own"]
    make_skill(own, "census", body="Old steps.\n")
    calls = []

    def failing(building, relative, text):
        calls.append(relative)
        if len(calls) == 2:
            raise OSError("disk full")
        writer.paths.write_whole_inside(building, relative, text)

    monkeypatch.setattr(writer, "write_file", failing)
    with pytest.raises(OSError):
        write(own, files={"a.txt": "a"})
    _, body = parsed(read_file(own / "census" / "SKILL.md"))
    assert body == "Old steps." and not (own / "census" / "a.txt").exists()
    assert hidden(own) == []


def test_a_write_cut_between_its_moves_is_put_back_by_the_next(places):
    own = places["own"]
    # The old skill moved aside, the new one not yet in: no skill reads
    aside = make_skill(own, ".census.replaced-0a0a", body="Old steps.\n")
    make_skill(own, ".census.writing-1b1b")
    assert places["door"].found(include_builtin=False).skills == []
    writer.put_back(own, "census")
    _, body = parsed(read_file(own / "census" / "SKILL.md"))
    assert body == "Old steps." and not aside.exists()
    assert hidden(own) == []


@pytest.mark.parametrize("name, options, why", [
    ("Census", {}, "isn't in the standard's form"),
    ("a--b", {}, "isn't in the standard's form"),
    ("census", {"description": " "}, "description is empty"),
    ("census", {"description": "x" * 1025}, "past the standard's 1,024"),
    ("census", {"instructions": ""}, "instructions is empty"),
    ("census", {"files": {"../x": "a"}}, "isn't a path inside"),
    ("census", {"files": {"/etc/x": "a"}}, "isn't a path inside"),
    ("census", {"files": {"SKILL.md": "a"}}, "is written from description"),
    ("census", {"files": {"a": 3}}, "is a string"),
    ("census", {"files": ["a"]}, "files is an object"),
])
def test_what_is_written_is_held_to_the_standard(places, name, options, why):
    fields = {"description": "Does a thing.", "instructions": "Steps.",
              **options}
    with pytest.raises(writer.NotWritten, match=why):
        writer.write(places["own"], name, **fields)
    assert not (places["own"] / "census").exists()


def test_a_skill_kept_elsewhere_by_a_link_is_not_written_over(places, tmp_path):
    kept = make_skill(tmp_path / "repo", "census")
    (places["own"] / "census").symlink_to(kept)
    with pytest.raises(writer.NotWritten, match="is a link to"):
        write(places["own"])


# ------------------------------------------------------------ in a session


def write_call(**args):
    return {"tools": [("skills", {"action": "write",
        "name": "census", "description": "Counts a repo's files by kind.",
        "instructions": "Run scripts/count.sh.",
        "files": {"scripts/count.sh": "#!/bin/sh\nfind . -type f | wc -l\n"},
        "reason": "the user asked to keep the count as a skill", **args})]}


def test_a_write_asks_in_default_and_is_available_immediately(
        scripted, places):
    asked = []
    session, _ = scripted([write_call(), {"content": "kept"}],
                          skills=places["door"],
                          ask=lambda call, why: asked.append(why) or True)
    assert "skills" in [t["function"]["name"]
                             for t in session.tool_schemas()]
    session.run_turn("keep this as a skill")
    assert asked == [
        "rule: it changes the skills available to sessions via skills and /name: the user asked to keep the count as a skill"]
    result = tool_results(session)[0]
    assert result.startswith(
        f"Wrote the skill census in {places['own'] / 'census'}. It is available immediately")
    assert "Its files: scripts/count.sh." in result
    body = (places["own"] / "census" / "SKILL.md").read_text(encoding="utf-8")
    assert body.endswith(f"Run scripts/count.sh.\n\n(zero, {date.today().isoformat()})\n")
    record = next(
        r for r in session.log.records() if entries.has(r.entry, "tool_result")
    )
    assert record.entry.get("fields") == {"name": "census",
                                "folder": str(places["own"] / "census")}
    assert "Skills: none installed" in session.entries[0].get("text")
    assert tools.run("skills", {"action": "read", "name": "census"}, session.tool_context).fields["name"] == "census"
    later, _ = scripted([{"content": "hi"}], skills=places["door"])
    assert "Skills: 1 available" in later.entries[0].get("text")


def test_bypass_still_asks_and_with_nobody_to_ask_nothing_is_written(
        scripted, places):
    asked = []
    session, _ = scripted([write_call(), {"content": "."}],
                          skills=places["door"], mode="full",
                          keep_sandbox=True,
                          ask=lambda call, why: asked.append(call.name) or True)
    session.run_turn("q")
    assert asked == ["skills"]
    (places["own"] / "census" / "SKILL.md").unlink()
    (places["own"] / "census" / "scripts" / "count.sh").unlink()
    (places["own"] / "census" / "scripts").rmdir()
    (places["own"] / "census").rmdir()
    session, _ = scripted([write_call(), {"content": "."}],
                          skills=places["door"], mode="full",
                          keep_sandbox=True, ask=None)
    session.run_turn("q")
    assert not (places["own"] / "census").exists()


def test_a_name_another_skills_folder_uses_is_taken(scripted, places):
    make_skill(places["shared"], "census")
    session, _ = scripted([write_call(), {"content": "."}],
                          skills=places["door"],
                          ask=lambda call, why: True)
    session.run_turn("q")
    result = tool_results(session)[0]
    assert result.startswith("Not written: a skill named census is in the "
                             "user's skills folder")
    assert not (places["own"] / "census").exists()


def test_a_session_without_its_own_skills_folder_offers_no_write(
        scripted, tmp_path):
    door = SkillFolders(tmp_path / "workspace", None, tmp_path / "shared")
    session, _ = scripted([{"content": "hi"}], skills=door)
    names = [t["function"]["name"] for t in session.tool_schemas()]
    assert "skills" in names
    assert tools.run("skills", {"action": "write", "name": "x", "description": "x",
                                 "instructions": "x"}, session.tool_context).failed


def test_write_summary_shows_abbreviated_and_full_instructions():
    long = "x" * 3000
    args = {"action": "write", "name": "census", "description": "Counts.",
            "instructions": long, "files": {"a.sh": "echo", "old": None}}
    shown = write_summary(args)
    assert shown.startswith("skills write census: Counts.\n")
    assert "[1,000 more characters]" in shown
    assert "a.sh:\necho" in shown and "remove old" in shown
    assert long in write_summary(args, whole=True)
    assert WRITE_CROSSING == "It changes the skills available to sessions via skills and /name."


def test_the_sandbox_says_zeros_own_skills_folder_is_shown_read_only(
        scripted, places):
    # A skill ZERO writes may hold scripts: its sessions read that they run
    # in the sandbox, where the rest of ZERO's home is hidden
    session, _ = scripted([{"content": "hi"}], skills=places["door"])
    line = session.tool_context["sandbox"].environment_line()
    assert (f"its skills folder ({places['own']}) is shown again, read-only, "
            "so a skill there is read and its scripts run as anywhere else"
            ) in line
