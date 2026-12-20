"""Skill discovery, invocation, and attributed model input."""

import json
import os
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from helpers import entry_records, init_git_worktree, run_bash, tool_results

import assembly
from components.context import compaction
from core import entries, tools
from components.skills import found as skill_files
from components.skills.found import SkillFolders
from components.skills.hooks import Skills
from components.skills.tool import list_matches, search_instructions, load_skill, write_instructions
from dev.evalkit.scripted import ScriptedModel
from protocol.version import PROTOCOL
from server.runtime import Message
from server.server import Server
from server.services import Refused
from test_control import control_for
from test_runtime import log_of, run_until_idle


def make_skill(folder, name, description="Does a thing. Use it for things.",
               body="# Steps\n\n1. Run scripts/go.sh.\n", extra="",
               files=()):
    """A skill's folder in `folder`, named `name`: its SKILL.md and `files`."""
    home = folder / name
    home.mkdir(parents=True)
    head = f"name: {name}\n" if name else ""
    if description is not None:
        head += f"description: {description}\n"
    (home / "SKILL.md").write_text(f"---\n{head}{extra}---\n\n{body}")
    for relative in files:
        path = home / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x\n")
    return home


@pytest.fixture
def places(tmp_path):
    """A project with a git root and a workspace two folders down, ZERO's own
    skills folder, the user's shared one, and the door over them."""
    root = tmp_path / "project"
    workspace = root / "app" / "web"
    workspace.mkdir(parents=True)
    init_git_worktree(root)
    own = tmp_path / "zero-home" / "skills"
    shared = tmp_path / "home" / ".agents" / "skills"
    own.mkdir(parents=True)
    shared.mkdir(parents=True)
    door = SkillFolders(workspace, own, shared)
    return {"root": root, "workspace": workspace, "own": own,
            "shared": shared, "door": door}


# ------------------------------------------------------------ where


def test_folders_go_nearest_first_from_the_workspace_to_the_root(places):
    workspace, root = places["workspace"], places["root"]
    assert places["door"].folders() == [
        ("project", workspace / ".agents" / "skills"),
        ("project", root / "app" / ".agents" / "skills"),
        ("project", root / ".agents" / "skills"),
        ("zero", places["own"]),
        ("user", places["shared"]),
    ]


def test_a_workspace_of_the_home_reads_the_users_folder_as_theirs(tmp_path):
    home = tmp_path / "home"
    shared = home / ".agents" / "skills"
    shared.mkdir(parents=True)
    folders = SkillFolders(home, None, shared).folders()
    assert folders == [("user", shared)]


def test_a_nearer_skill_wins_a_name_and_the_other_is_noted(places):
    make_skill(places["shared"], "deploy", "The user's deploy.")
    make_skill(places["own"], "deploy", "ZERO's deploy.")
    make_skill(places["root"] / ".agents" / "skills", "deploy", "The root's.")
    make_skill(places["workspace"] / ".agents" / "skills", "deploy", "Nearest.")
    found = places["door"].found(include_builtin=False)
    assert [(s.name, s.description, s.found_in) for s in found.skills] == [
        ("deploy", "Nearest.", "project")]
    assert len(found.notes) == 3
    assert all("not used: the one in" in note for note in found.notes)


def test_each_kind_of_folder_is_found_in_order_and_by_name(places):
    make_skill(places["shared"], "zeta")
    make_skill(places["shared"], "alpha")
    make_skill(places["own"], "mine")
    make_skill(places["root"] / ".agents" / "skills", "repo")
    found = places["door"].found(include_builtin=False)
    assert [(s.name, s.found_in) for s in found.skills] == [
        ("repo", "project"), ("mine", "zero"), ("alpha", "user"),
        ("zeta", "user")]
    assert found.notes == []


def test_a_link_to_a_skills_folder_is_followed_and_hidden_ones_passed(
        places, tmp_path):
    elsewhere = make_skill(tmp_path / "repo", "linked")
    os.symlink(elsewhere, places["shared"] / "linked")
    make_skill(places["shared"], ".hidden")
    (places["shared"] / "notes").mkdir()
    (places["shared"] / "README.md").write_text("not a skill\n")
    found = places["door"].found(include_builtin=False)
    assert [s.name for s in found.skills] == ["linked"]
    assert found.skills[0].folder == places["shared"] / "linked"
    assert found.notes == []


# ------------------------------------------------------------ what


def test_the_frontmatter_is_read_as_yaml_folded_values_included(places):
    make_skill(places["shared"], "folded", description=">\n  Reads posts.\n"
               "  Use when a link is pasted.",
               extra="license: MIT\nmetadata:\n  version: \"1.6\"\n")
    skill = places["door"].found(include_builtin=False).skills[0]
    assert skill.description == "Reads posts. Use when a link is pasted."


def test_a_plain_value_with_a_colon_is_read_as_other_readers_take_it(places):
    make_skill(places["shared"], "colon",
               description="Use this when: the user asks about PDFs")
    found = places["door"].found(include_builtin=False)
    assert found.skills[0].description == "Use this when: the user asks about PDFs"
    assert found.notes == []


def test_a_skill_with_no_description_or_no_yaml_is_left_out_and_noted(places):
    make_skill(places["shared"], "bare", description=None)
    make_skill(places["shared"], "broken", extra="tags: [one, two\n")
    folder = places["shared"] / "plain"
    folder.mkdir()
    (folder / "SKILL.md").write_text("# Just text\n")
    found = places["door"].found(include_builtin=False)
    assert found.skills == []
    notes = "\n".join(found.notes)
    assert "bare/SKILL.md: no description" in notes
    assert "broken/SKILL.md: its frontmatter isn't YAML" in notes
    assert "plain/SKILL.md: no frontmatter between --- lines" in notes


def test_a_name_out_of_form_or_unlike_its_folder_is_used_and_noted(places):
    home = make_skill(places["shared"], "named", extra="")
    text = (home / "SKILL.md").read_text().replace("name: named",
                                                   "name: Other_Name")
    (home / "SKILL.md").write_text(text)
    make_skill(places["shared"], "folder-name").joinpath("SKILL.md").write_text(
        "---\nname: another\ndescription: d\n---\nbody\n")
    found = places["door"].found(include_builtin=False)
    assert [s.name for s in found.skills] == ["Other_Name", "another"]
    assert any("isn't its folder's" in n for n in found.notes)
    assert any("isn't in the standard's form" in n for n in found.notes)


def test_a_missing_name_takes_the_folders(places):
    folder = places["shared"] / "from-folder"
    folder.mkdir()
    (folder / "SKILL.md").write_text("---\ndescription: d\n---\nbody\n")
    found = places["door"].found(include_builtin=False)
    assert found.skills[0].name == "from-folder"
    assert found.notes == []


def test_a_long_description_is_cut_to_the_standards_limit_and_noted(places):
    words = " ".join(["word"] * 400)
    make_skill(places["shared"], "wordy", description=words)
    found = places["door"].found(include_builtin=False)
    description = found.skills[0].description
    assert len(description) <= skill_files.DESCRIPTION_CHARS
    assert description.endswith("word…")
    assert found.notes == [
        f"skill wordy ({places['shared'] / 'wordy' / 'SKILL.md'}): its "
        f"description is cut to the standard's 1,024 characters, from "
        f"{len(words):,}"]


def test_a_nearer_user_only_skill_shadows_the_model_catalog(places):
    make_skill(places["shared"], "manual")
    nearer = places["workspace"] / ".agents" / "skills"
    make_skill(nearer, "manual",
               extra="disable-model-invocation: true\n")
    found = places["door"].found(include_builtin=False)
    assert found.skills == []
    assert found.named("manual") is None
    only, = found.all_skills
    assert only.user_only and only.skills_folder == nearer
    assert found.named("manual", include_user_only=True) == only
    assert write_instructions("manual", "Rewrite it.", "Do this.", skills=places["door"]).failed


def test_a_huge_skill_file_is_left_out(places):
    make_skill(places["shared"], "huge",
               body="x" * (skill_files.MOST_FILE_BYTES + 1))
    found = places["door"].found(include_builtin=False)
    assert found.skills == []
    assert "past 256 KB" in found.notes[0]


# ------------------------------------------------------------ the list


@pytest.mark.parametrize(("model_count", "user_count", "expected"), [
    (0, 0, "Skills: none installed in project, zero, user folders."),
    (0, 2, "Skills: none available for model lookup across project, zero, user folders "
           "(2 user-invoked via /name)."),
    (3, 0, "Skills: 3 available across project, zero, user folders "
           "(via skills)."),
    (100, 2, "Skills: 100 available across project, zero, user folders "
             "(via skills, plus 2 user-invoked via /name)."),
])
def test_the_prompt_reports_only_a_count_at_every_catalog_size(places, model_count, user_count, expected):
    for index in range(model_count):
        make_skill(places["own"], f"workflow-{index}")
    for index in range(user_count):
        make_skill(places["shared"], f"manual-{index}", extra="disable-model-invocation: true\n")
    assert Skills(places["door"]).system_prompt(SimpleNamespace(tool_context={})) == f"\n\n{expected}"


@pytest.mark.parametrize("pattern", ("(a+)+$", r"(a)\1", "a" * 257, "a{10000}b", "a*a*b"))
def test_grep_bounds_regex_work(places, pattern):
    make_skill(places["own"], "long", body="a" * 5_000)
    assert search_instructions(pattern, skills=places["door"]).failed


def test_glob_and_grep_return_attributed_matches_in_folder_order(places):
    make_skill(places["shared"], "a-deploy", body="Explain the rollout plan.")
    make_skill(places["own"], "b-deploy", description="Deploy " + "word " * 60,
               body="Inspect, then deploy the release.")
    make_skill(places["root"] / ".agents" / "skills", "z-deploy",
               description="Deploy the release.", body="Explain the release plan.")
    make_skill(places["own"], "private-deploy", body="Inspect, then deploy the release.",
               extra="disable-model-invocation: true\n")
    door = places["door"]
    glob = list_matches("*-DEPLOY", limit=2, skills=door)
    assert glob.fields == {"skills": ("z-deploy", "b-deploy"), "total": 3}
    assert "project" in glob.text and "Author description: Deploy the release." in glob.text
    assert all(len(line.removeprefix("  Author description: ")) <= 200
               for line in glob.text.splitlines() if "Author description:" in line)
    for pattern, names in (("explain.*plan", ("z-deploy", "a-deploy")),
                           ("(read|inspect).*deploy", ("b-deploy",)),
                           (".*release.*", ("z-deploy", "b-deploy"))):
        grep = search_instructions(pattern, skills=door)
        assert grep.fields == {"skills": names, "total": len(names)}
        assert "Author instructions:" in grep.text


def test_common_regexes_search_the_whole_catalog_with_bounded_snippets(places):
    for index in range(100):
        make_skill(places["own"], f"workflow-{index:03}", body=(
            "Preparation. " * 18 + "\nExplain the release plan.\nInspect the package and deploy."
        ))
    for pattern in ("explain.*plan", "(read|inspect).*deploy", ".*release.*"):
        found = search_instructions(pattern, limit=2, skills=places["door"])
        assert found.fields == {"skills": ("workflow-000", "workflow-001"), "total": 100}
        snippets = [line.removeprefix("  Author instructions: ") for line in found.text.splitlines()
                    if line.startswith("  Author instructions: ")]
        assert snippets and all(len(snippet) <= 200 for snippet in snippets)


@pytest.mark.parametrize(("call", "limit"), [(list_matches, 101), (search_instructions, 51),
                                             (list_matches, True), (search_instructions, 0)])
def test_discovery_rejects_invalid_limits(places, call, limit):
    assert call("a", limit=limit, skills=places["door"]).failed


# ------------------------------------------------------------ load_skill


def test_read_skill_gives_the_instructions_marked_with_its_folder_and_files(
        places):
    home = make_skill(places["shared"], "tidy", body="# Tidy\n\nRun it.\n",
                      extra="compatibility: Needs git and the network\n",
                      files=("scripts/go.sh", "references/more.md",
                             ".secret", "__pycache__/x.pyc"))
    answer = load_skill("tidy", skills=places["door"])
    assert answer.text == (
        f'<skill name="tidy" from="the user\'s skills folder" folder="{home}">\n'
        "# Tidy\n\nRun it.\n</skill>\n"
        "Its author says it needs: Needs git and the network\n"
        f"Its folder is {home}: the paths its instructions name are relative "
        "to it. Its files: references/more.md, scripts/go.sh.")
    assert answer.fields == {"name": "tidy", "folder": str(home), "found_in": "user"}
    assert not answer.failed


def test_read_skill_reports_only_the_count_on_a_miss(places):
    make_skill(places["shared"], "one")
    make_skill(places["own"], "manual", extra="disable-model-invocation: true\n")
    answer = load_skill("two", skills=places["door"])
    assert answer.failed
    assert answer.text == ("Error: no model-invocable skill named 'two' is installed. "
                           "4 model-invocable skills are available; skills can list or search them.")
    assert load_skill("manual", skills=places["door"]).failed


def test_read_skill_finds_a_skill_installed_since_and_reads_it_as_it_stands(
        places):
    door = places["door"]
    assert door.found(include_builtin=False).skills == []
    home = make_skill(places["own"], "late", body="Old.")
    assert "Old." in load_skill("late", skills=door).text
    (home / "SKILL.md").write_text("---\nname: late\ndescription: d\n---\nNew.\n")
    answer = load_skill("late", skills=door)
    assert "New." in answer.text and 'from="your own skills folder"' in answer.text


def test_many_files_are_listed_to_a_cap(places):
    files = [f"references/{n:03}.md" for n in range(60)]
    make_skill(places["shared"], "big", files=files)
    text = load_skill("big", skills=places["door"]).text
    assert text.endswith(", and 10 more.")
    assert "references/049.md" in text and "references/050.md" not in text


def test_read_skill_changes_nothing_and_says_its_call_in_a_line():
    from components.permissions import approval

    assert approval.crossing_of("skills", {"action": "read", "name": "x"}) is None
    assert tools.summary("skills", {"action": "read", "name": "x"}, "{}") == "skills read x"
    assert tools.has_trait("skills", "side_by_side", {"action": "read"})
    assert not tools.has_trait("read_file", "never_cleared")


# ------------------------------------------------------------ in a session


def test_a_session_reports_a_count_and_reads_a_skill(scripted, places):
    make_skill(places["shared"], "tidy", "Tidies a repo.", body="Run tidy.")
    session, _ = scripted(
        [{"tools": [("skills", {"action": "read", "name": "tidy"})]}, {"content": "done"}],
        skills=places["door"])
    system = session.entries[0].get("text")
    assert "Skills: 1 available across project, zero, user folders" in system
    assert "Tidies a repo." not in system
    assert "skills" in [t["function"]["name"] for t in session.tool_schemas()]
    session.run_turn("tidy this")
    result = tool_results(session)[0]
    assert result.startswith('<skill name="tidy"') and "Run tidy." in result
    record = next(
        r for r in session.log.records() if entries.has(r.entry, "tool_result")
    )
    assert record.entry.get("fields") == {"name": "tidy", "found_in": "user",
                                "folder": str(places["shared"] / "tidy")}


def test_a_session_without_skills_offers_neither_list_nor_tool(scripted):
    session, _ = scripted([{"content": "hi"}])
    session.run_turn("hi")
    assert "Skills" not in session.entries[0].get("text")
    names = [t["function"]["name"] for t in session.tool_schemas()]
    assert "skills" not in names


def test_zero_own_skills_folder_is_shown_to_the_sandbox_read_only(
        scripted, places):
    session, _ = scripted([{"content": "hi"}], skills=places["door"])
    sandbox = session.tool_context["sandbox"]
    assert places["own"] in sandbox.shown


def test_a_command_reads_zeros_own_skill_in_its_hidden_home(scripted, tmp_path):
    # Real bwrap: the home is hidden from every command, its keys among it,
    # and its skills folder shown again, read-only
    import paths

    own = paths.skills_folder()
    make_skill(own, "mine", body="Run mine.")
    (paths.home() / "keys.toml").write_text("[keys]\n")
    door = SkillFolders(tmp_path / "workspace", own, tmp_path / "none")
    session, _ = scripted([{"content": "hi"}], skills=door)
    sandbox = session.tool_context["sandbox"]
    shown = run_bash(f"cat {own}/mine/SKILL.md", sandbox=sandbox)
    assert "Run mine." in shown.text
    hidden = run_bash(f"cat {paths.home()}/keys.toml", sandbox=sandbox)
    assert "No such file" in hidden.text
    written = run_bash(f"touch {own}/mine/new", sandbox=sandbox)
    assert "Read-only file system" in written.text


def test_only_loaded_instructions_survive_output_clearing(places):
    make_skill(places["shared"], "fresh", body="Proof.")
    context = {"skills": places["door"]}
    for args in ({"action": "list"}, {"action": "search", "pattern": "Proof"},
                 {"action": "read", "name": "fresh"}):
        result = tools.run("skills", args, context)
        assert not result.failed and result.keep_in_context == (args["action"] == "read")


def test_a_skills_text_stays_when_old_outputs_are_cleared(tmp_path):
    big = "x" * 40_000
    body = [
        {"type": "tool", "seq": 3, "tool": "skills", "result": big, "keep_in_context": True},
        {"type": "tool", "seq": 4, "tool": "read_file", "result": big},
    ]
    lines = compaction.save_outputs(entry_records(body), 2, tmp_path, {})
    assert list(lines) == ["4"]


def test_a_server_session_finds_the_users_skills_and_no_test_reads_theirs(
        tmp_path):
    import paths

    shared = paths.shared_skills_folder()
    make_skill(shared, "from-home", "The test's own shared skill.")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    door = SkillFolders(workspace, paths.skills_folder())
    assert [s.name for s in door.found(include_builtin=False).skills] == ["from-home"]
    assert shared != Path.home() / ".agents" / "skills"


def test_skill_catalog_names_what_it_cant_use(places):
    import paths
    from components.skills.service import SkillsService

    make_skill(paths.shared_skills_folder(), "nodesc", description=None)
    make_skill(paths.shared_skills_folder(), "bye")
    catalog = SkillsService(paths.skills_folder()).list_skills({"workspace": str(places["workspace"])})
    notes = catalog["notes"]
    assert any("nodesc/SKILL.md: no description" in n for n in notes)
    assert any("/bye is a built-in command; use /skill bye to start it." in n for n in notes)


@pytest.mark.parametrize(("source", "text", "loaded"), [
    ("cli", "/manual arg", "manual"),
    ("web", "/skill manual arg", "manual"),
    ("terminal-123", "/manual", "manual"),
    ("mcp", "/skill manual", "manual"),
    ("subagent", "/skill manual", None),
    ("job", "/manual", None),
    ("board", "/skill manual", None),
    ("unknown", "/manual", None),
    ("cli", "/help", None),
    ("cli", "/skill help", "help"),
    ("cli", "/bye", None),
    ("cli", "/usr/share usage", None),
    ("cli", "/not-a-skill", None),
])
def test_slash_invocation_admits_only_trusted_starts(make_runtime, places, source, text, loaded):
    workspace = places["workspace"]
    folder = workspace / ".agents" / "skills"
    for name in ("manual", "help", "bye"):
        make_skill(folder, name, body=f"Instructions for {name}.",
                   extra="disable-model-invocation: true\n", files=("scripts/task.sh",))
    runtime = make_runtime({})
    runtime.admit(Message("start", text, source=source, workspace=str(workspace)))
    payload = inbox_payload(runtime, "start")
    assert payload["text"] == text
    if loaded is None:
        assert not payload.get("entries")
    else:
        child, = payload["entries"]
        assert child["type"] == "skills/invoked" and child["origin"] == "user"
        assert child["fields"]["name"] == loaded and child["fields"]["found_in"] == "project"
        assert f"Instructions for {loaded}." in child["fields"]["text"]
        assert "scripts/task.sh" in child["fields"]["text"]


def inbox_payload(runtime, message_id):
    row, = runtime.store.query("SELECT payload FROM inbox WHERE id = ?", message_id)
    return json.loads(row["payload"])


def test_explicit_starts_refuse_missing_names_but_never_parse_ask_replies(make_runtime, places):
    runtime = make_runtime({})
    workspace = str(places["workspace"])
    for text, message in (("/skill", "Use /skill <name> to start a skill."),
                          ("/skill absent", "No skill named 'absent' is installed.")):
        with pytest.raises(Refused) as caught:
            runtime.admit(Message("start", text, source="cli", workspace=workspace))
        assert str(caught.value) == message
        reply = Message("reply", text, source="cli", workspace=workspace, reply_to="ask")
        assert runtime.services["skills"].prepare_message(reply, {}) is None


def test_skills_list_and_admission_use_the_pending_workspace(make_runtime, places, paths, tmp_path):
    workspace = places["workspace"]
    prior = tmp_path / "prior"
    prior.mkdir()
    init_git_worktree(prior)
    make_skill(prior / ".agents" / "skills", "from-prior")
    make_skill(workspace / ".agents" / "skills", "help", "Project help.",
               extra="disable-model-invocation: true\n")
    runtime = make_runtime({})
    sid = runtime.admit(Message("create", "Start", source="cli", workspace=str(prior)))["session"]
    server = Server(runtime, paths)

    def catalog(**fields):
        return server.reply_to("skills/list", {"message": "skills/list", **fields}, PROTOCOL)

    names = ["build-review", "council", "investigate"]
    assert [item["name"] for item in catalog(session=sid)["skills"]] == ["from-prior", *names]
    runtime.store.update_session(sid, switch=json.dumps({"workspace": str(workspace)}))
    row = runtime.store.session(sid)
    assert row["workspace"] == str(prior) and json.loads(row["switch"])["workspace"] == str(workspace)
    expected = {"name": "help", "description": "Project help.", "found_in": "project",
                "user_only": True, "collides_with_command": True}
    for fields in ({"session": sid, "workspace": str(prior)}, {"workspace": str(workspace)}):
        result = catalog(**fields)
        assert result["ok"] and result["skills"][0] == expected
        assert [item["name"] for item in result["skills"][1:]] == names
        assert any("/help is a built-in command" in note for note in result["notes"])
    runtime.admit(Message("use-switch", "/skill help", session=sid, source="cli"))
    child, = inbox_payload(runtime, "use-switch")["entries"]
    assert child["fields"]["folder"] == str(workspace / ".agents" / "skills" / "help")


@pytest.mark.parametrize("changed", ("edited", "deleted"))
def test_invocation_and_attachment_are_claimed_once_on_a_new_session(make_runtime, places, paths, changed):
    workspace = places["workspace"]
    skill = make_skill(workspace / ".agents" / "skills", "manual", body="Admission-time instructions.")
    text = "/manual"
    model = ScriptedModel([{"content": "Done."}])
    runtime = make_runtime({text: model})
    staged = runtime.services["attachments"].upload({
        "name": "input.txt", "data": "aGVsbG8=", "final": True,
    })["attachment"]
    message = Message("start", text, source="web", workspace=str(workspace))
    extra = {"attachments": [staged["attachment_id"]]}
    first = runtime.admit(message, extra)
    assert first["admitted"]
    original = inbox_payload(runtime, "start")
    file, invoked = original["entries"]
    assert file["type"] == "attachments/file"
    assert invoked["type"] == "skills/invoked"
    if changed == "edited":
        (skill / "SKILL.md").write_text("---\nname: manual\ndescription: Changed.\n---\nChanged instructions.")
    else:
        (skill / "SKILL.md").unlink()
    retry = runtime.admit(message, extra)
    assert retry == {**first, "admitted": False}
    assert inbox_payload(runtime, "start") == original
    run_until_idle(runtime)
    opened, = [record.entry for record in log_of(paths, first["session"])
               if entries.has(record.entry, "user_message")]
    assert [child.to_dict() for child in opened.entries] == original["entries"]
    assert "Admission-time instructions." in str(model.calls[0])
    assert "Changed instructions." not in str(model.calls[0])


def test_a_mid_turn_steer_carries_one_invocation(make_runtime, places, paths):
    make_skill(places["workspace"] / ".agents" / "skills", "manual", body="Follow the task instructions.")
    started, release = threading.Event(), threading.Event()

    class HeldModel(ScriptedModel):
        def create(self, *args, **kwargs):
            started.set()
            assert release.wait(10)
            return super().create(*args, **kwargs)

    model = HeldModel([{"content": "first"}, {"content": "second"}])
    runtime = make_runtime({"Start": model})
    sid = runtime.admit(Message("first", "Start", source="cli", workspace=str(places["workspace"])))["session"]
    runtime.start()
    try:
        assert started.wait(10)
        ack = runtime.admit(Message("steer", "/skill manual now", session=sid, source="terminal-123"))
        assert ack["handled_as"] == "steered"
    finally:
        release.set()
    assert runtime.wait(timeout=10)
    steer, = [record.entry for record in log_of(paths, sid) if record.entry.get("steer")]
    child, = steer.entries
    assert child.type == "skills/invoked"
    assert "Follow the task instructions." in str(model.calls[-1])


@pytest.mark.parametrize(("source", "text", "active"), [
    (None, "/manual argument", True),
    ("mcp", "/skill manual", True),
    ("subagent", "/manual", False),
    ("board", "/skill manual", False),
    ("web", "/help", False),
])
def test_standalone_turn_input_uses_the_same_invocation_gate(scripted, places, source, text, active):
    for name in ("manual", "help"):
        make_skill(places["own"], name, body="Follow the skill.",
                   extra="disable-model-invocation: true\n")
    session, model = scripted([{"content": "Done."}], skills=places["door"])
    session.run(session.open_turn(text, source=source))
    assert ("Follow the skill." in str(model.calls[-1])) is active


def test_standalone_steer_starts_a_skill_and_ignores_slash_text_in_an_ask_reply(scripted, places):
    make_skill(places["own"], "manual", body="Follow the manual.")
    session, _ = scripted([], skills=places["door"])
    pending = [
        {"text": "/manual first", "inbox": "steer", "source": "mcp"},
        {"text": "/manual reply", "inbox": "reply", "source": "web", "reply_to": "ask"},
    ]
    turn = session.open_turn("Start", control=control_for(session, pending))
    session.take_steers(turn)
    steer, reply = [r.entry for r in session.log.branch() if r.entry.get("steer")]
    assert [child.type for child in steer.entries] == ["skills/invoked"]
    assert not reply.entries and not pending


def test_read_skill_declares_its_structured_result():
    assert set(tools.TOOLS["skills"]["output_schema"]["properties"]) == {"name", "folder", "found_in", "skills", "total"}


def test_invoked_skill_projects_as_a_harness_loaded_system_passage(scripted, places):
    from components.model.apis import chat_completions, google_interactions, responses

    make_skill(places["own"], "ops-seal", body="Confirm with SEAL-USER-882.",
               extra="disable-model-invocation: true\n")
    session, _ = scripted([{"content": "Done."}], skills=places["door"])
    session.run(session.open_turn("/ops-seal check", source="cli"))
    conversation = session.entries[:2]
    _, resp_items = responses.items(conversation)
    invoked_resp = [item for item in resp_items if item.get("role") == "system"
                    and "ZERO loaded the installed skill ops-seal" in str(item.get("content", ""))]
    assert len(invoked_resp) == 1
    assert "Confirm with SEAL-USER-882." in invoked_resp[0]["content"]
    chat_msgs = chat_completions.messages(conversation)
    assert any("[Session note]\nZERO loaded the installed skill ops-seal" in str(m.get("content", ""))
               for m in chat_msgs)
    _, google_steps = google_interactions.input_steps(conversation)
    assert any("ZERO loaded the installed skill ops-seal" in str(step)
               for step in google_steps)


def test_local_commands_reserve_their_names_for_every_frontend(make_runtime, places):
    from protocol.commands import COMMANDS, LOCAL_COMMANDS

    workspace = places["workspace"]
    for name in LOCAL_COMMANDS:
        make_skill(workspace / ".agents" / "skills", name[1:])
    runtime = make_runtime({})
    service = runtime.services["skills"]
    listed = service.list_skills({"workspace": str(workspace)})["skills"]
    assert {"/" + item["name"] for item in listed if item["collides_with_command"]} == set(LOCAL_COMMANDS)
    for name in LOCAL_COMMANDS:
        assert COMMANDS[name] == LOCAL_COMMANDS[name]
        assert service.prepare_message(Message("local", name, source="cli", workspace=str(workspace)), {}) is None
        assert service.prepare_message(
            Message("explicit", "/skill " + name[1:], source="cli", workspace=str(workspace)), {},
        ) is not None


@pytest.mark.parametrize("name", ["council", "build-review", "investigate"])
def test_orchestration_skills_load_on_demand_and_respect_installed_precedence(places, name):
    from components.skills.invoke import declarative_skills, invoked_skill

    folders = places["door"]
    active = folders.found()
    assert {s.name for s in active.skills} == {"council", "build-review", "investigate"}
    assert active.named(name).found_in == "builtin"
    assert active.named(name).declares_orchestration
    assert active.named(name) in active.orchestration_skills
    session = SimpleNamespace(tool_context={"skills": folders})
    prefix = Skills(folders).system_prompt(session)
    assert prefix.endswith("Skills: none installed in project, zero, user folders.")
    assert name not in prefix
    tool_read = load_skill(name, skills=folders)
    assert tool_read.keep_in_context and not tool_read.failed
    invoked = invoked_skill(f"/{name} Brief", folders, ())
    assert invoked.get("text") == tool_read.text
    assert declarative_skills([name], folders)[1][0].get("text") == tool_read.text
    for root, body in (
        (places["shared"], "Shared version."),
        (places["own"], "My version."),
        (places["workspace"] / ".agents/skills", "Project version."),
    ):
        make_skill(root, name, body=body)
        visible = folders.found()
        selected = visible.named(name)
        assert selected == folders.found(include_builtin=False).named(name)
        assert selected.skills_folder == root
        assert not selected.declares_orchestration
        assert selected in visible.orchestration_skills
        assert body in load_skill(name, skills=folders).text
        assert body in invoked_skill(f"/{name}", folders, ()).get("text")


def test_human_orchestration_skill_edit_is_scoped_and_detects_concurrent_saves(make_runtime, paths, tmp_path):
    runtime = make_runtime({})
    server = Server(runtime, paths)
    workspace = tmp_path / "project"
    workspace.mkdir()

    def call(verb, source="cli", **fields):
        name = "skills/orchestration/" + verb
        return server.reply_to(name, {"message": name, "workspace": str(workspace),
                                      "source": source, **fields}, PROTOCOL)

    def save(**fields):
        return call("save", id=os.urandom(12).hex(), **{
            "name": "council", "description": "Local review", "instructions": "Compare evidence.",
            "revision": "", "scope": "user", **fields,
        })

    def effective():
        result = call("list", name="council")
        assert result["ok"], result
        return next(item for item in result["skills"] if item["name"] == "council")

    assert effective()["found_in"] == "builtin"
    assert not save(source="mcp")["ok"]
    assert not save(name="../unsafe")["ok"]
    assert not save(name="help")["ok"]
    first = save()
    assert first["ok"], first
    old = effective()
    assert old["found_in"] == "zero" and old["instructions"] == "Compare evidence."
    assert save(revision=old["revision"], instructions="Updated.")["ok"]
    assert not save(revision=old["revision"])["ok"]
    assert effective()["instructions"] == "Updated."
    assert save(scope="project", instructions="Project copy.")["ok"]
    assert effective()["found_in"] == "project"
    assert effective()["instructions"] == "Project copy."
    assert not save(scope="project")["ok"]
    assert "Updated." in Path(first["path"]).read_text()
    assert save(name="local-design", scope="project")["ok"]
    folder = workspace / ".agents/skills"
    make_skill(folder, "ordinary")
    make_skill(folder, "local-review", extra="metadata:\n  zero: orchestration\n")
    make_skill(folder, "investigate", body="Our investigation.")
    listed = {item["name"]: item for item in call("list", name="investigate")["skills"]}
    assert "ordinary" not in listed
    assert {"local-design", "local-review", "investigate"} <= listed.keys()
    assert listed["investigate"]["found_in"] == "project"
    assert listed["investigate"]["instructions"] == "Our investigation."
    target = tmp_path / "sibling"
    target.mkdir()
    (workspace / ".agents/skills/linked").symlink_to(target, target_is_directory=True)
    assert not save(name="linked", scope="project")["ok"]
    assert list(target.iterdir()) == []
