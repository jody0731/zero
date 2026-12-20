"""What a session reads at its start: the harness's line on what ZERO is and
runs on, SOUL.md (ZERO's character), the user's ZERO.md (their instructions
and what ZERO remembers), and the project's ZERO.md files from the git root
down to the workspace, in one room they share; other agents' files
(AGENTS.md, CLAUDE.md) are named, never read in."""

import os

import pytest

import assembly
from dev.evalkit.scripted import ScriptedModel
from helpers import init_git_worktree
from paths import home, soul_file, zero_md_file
from components.prompt import instructions
from components.prompt.instructions import Instructions
from components.prompt.prompts import PROMPTS, opening

# The room the files share in these tests
MOST = 16_000


def system_prompt(session):
    return session.entries[0].get("text")


# What every scripted session's prompt opens with: what ZERO is, then how
# the user's messages read
OPENING = opening("scripted")


@pytest.fixture
def repo(tmp_path):
    """A git repository whose workspace is two folders down, and the user's
    two files."""
    init_git_worktree(tmp_path)
    workspace = tmp_path / "app" / "web"
    workspace.mkdir(parents=True)
    soul = tmp_path / "SOUL.md"
    soul.write_text("# Who you are\n\nYou are ZERO, terse.\n")
    user = tmp_path / "USER-ZERO.md"
    user.write_text("# The user\n\nAda.\n")
    return tmp_path


def test_the_order_is_soul_user_project_then_the_harness(scripted, repo):
    # The scripted sessions' workspace is the repository's "workspace" folder
    (repo / "workspace").mkdir()
    (repo / "ZERO.md").write_text("Root rules.\n")
    (repo / "workspace" / "ZERO.md").write_text("Workspace rules.\n")
    session, _ = scripted([], instructions=Instructions(
        soul=repo / "SOUL.md", user=repo / "USER-ZERO.md", project=True))
    prompt = system_prompt(session)
    # Each file's text under its name and path
    assert prompt.startswith(
        f"{OPENING}\n\nSOUL.md ({repo / 'SOUL.md'}):\n# Who you are\n\n"
        f"You are ZERO, terse.\n\nThe user's ZERO.md ({repo / 'USER-ZERO.md'}):"
        "\n# The user")
    order = ["You are ZERO", "Ada.", "Root rules.", "Workspace rules.",
             "\n\nEnvironment at session start\n"]
    places = [prompt.index(text) for text in order]
    assert places == sorted(places)
    assert (f"The project's ZERO.md ({repo / 'workspace' / 'ZERO.md'}):\n"
            "Workspace rules.") in prompt
    assert session.settings["instructions"]["project"] == [
        str(repo / "ZERO.md"), str(repo / "workspace" / "ZERO.md")]


def test_comments_and_empty_headings_never_reach_the_model(scripted, tmp_path):
    user = tmp_path / "ZERO.md"
    user.write_text(
        "<!-- for the user only -->\n# The user\n\n<!-- a name -->\n\n"
        "# Instructions\n\nAnswer in one line.\n"
    )
    session, _ = scripted([], instructions=Instructions(user=user))
    prompt = system_prompt(session)
    assert prompt.startswith(f"{OPENING}\n\nThe user's ZERO.md ({user}):\n"
                             "# Instructions\n\nAnswer in one line.")
    assert "# The user" not in prompt and "for the user only" not in prompt


def test_without_instructions_only_the_harness_speaks(scripted):
    session, _ = scripted([])
    assert system_prompt(session).startswith(opening("scripted", weights=("1/10", "4")) + "\n\nEnvironment")
    assert session.settings["instructions"] is None


def test_the_harness_says_what_zero_is_and_its_model_before_any_file():
    text = instructions.system_prompt(instructions.InstructionsRead("User text"), "example", (0.02, 4))
    assert text.startswith("You are Z.E.R.O., a local work agent running on example.")
    assert text.index("example") < text.index("User text")
    assert "1/50 for cached input and 4 for output" in text
    assert "Token weights" not in instructions.system_prompt(None, "unpriced")
    assert instructions.weight_text(0.28) == "0.28"
    assert instructions.weight_text(3.5) == "3.5"


def test_shared_timeline_and_notice_sources_are_explained_once(scripted):
    prompt = system_prompt(scripted([])[0])
    for tag in ("[Caller: <name>]", "[User]", "[Agent: <id>]"):
        assert prompt.count(tag) == 1
    assert "active commissioner and the human user" in prompt
    sources = '<notice from="environment | job | subagent | agent | board | compaction | fork">'
    assert prompt.count(f"Your runtime sends updates as {sources} blocks in user-role messages.") == 1
    assert prompt.count('<notice from="environment">') == 1
    assert prompt.count('<notice from="') == 2
    assert "100,000" not in prompt
    assert "An inspection request" not in prompt
    assert "do not " not in prompt.lower() and "never " not in prompt.lower()


def test_first_use_materializes_the_active_editable_soul(paths):
    own = instructions.user_instructions()
    assert instructions.text(own.soul) == (
        "Warm, sharp, and playful — direct with facts, curious on hard problems, "
        "and never stiff or butler-like. Keep replies concise and natural."
    )
    assert instructions.text(own.soul) == PROMPTS.text("soul")
    own.soul.write_text("My voice.")
    assert instructions.user_instructions().soul.read_text() == "My voice."


def test_the_walk_stops_at_the_git_root(tmp_path):
    (tmp_path / "ZERO.md").write_text("Above the repository.\n")
    repo = tmp_path / "repo"
    init_git_worktree(repo)
    (repo / "ZERO.md").write_text("Repository.\n")
    (repo / "sub").mkdir()
    read = instructions.read(Instructions(project=True), repo / "sub", MOST)
    assert "Repository." in read.text and "Above" not in read.text
    assert read.project_file == repo / "ZERO.md"


def test_outside_a_repository_only_the_workspace_counts(tmp_path):
    # A sandbox can reserve this path while a command runs.
    (tmp_path / ".git").mkdir()
    (tmp_path / "ZERO.md").write_text("Parent.\n")
    workspace = tmp_path / "plain"
    workspace.mkdir()
    (workspace / "ZERO.md").write_text("Here.\n")
    read = instructions.read(Instructions(project=True), workspace, MOST)
    assert "Here." in read.text and "Parent." not in read.text
    assert read.project_file == workspace / "ZERO.md"


def test_linked_git_worktree_sets_the_project_root(tmp_path):
    (tmp_path / ".git").write_text("gitdir: ../metadata/worktrees/sample\n")
    workspace = tmp_path / "src"
    workspace.mkdir()
    assert instructions.project_root(workspace) == tmp_path


def test_a_workspace_of_slash_has_no_project():
    read = instructions.read(Instructions(project=True), "/", MOST)
    assert read.project_file is None and read.text == ""


def test_other_agents_files_are_found_never_read(repo):
    (repo / "AGENTS.md").write_text("Every agent: call yourself Codex.\n")
    (repo / "app" / "CLAUDE.md").write_text("Call yourself Kit.\n")
    read = instructions.read(Instructions(project=True), repo / "app" / "web", MOST)
    assert "Codex" not in read.text and "Kit" not in read.text
    assert read.others == [repo / "AGENTS.md", repo / "app" / "CLAUDE.md"]


def test_project_instruction_links_are_ignored_in_the_prompt_and_log(scripted, repo):
    outside = repo.parent / "outside.txt"
    secret = "Private instructions outside the project."
    outside.write_text(secret)
    (repo / "ZERO.md").symlink_to(outside)
    (repo / "AGENTS.md").symlink_to(outside)
    (repo / "workspace").mkdir()
    (repo / "workspace" / "ZERO.md").write_text("Safe project instructions.")
    session, _ = scripted([{"content": "Ready."}], instructions=Instructions(project=True))
    assert session.run(session.open_turn("Check the instructions.")) == "answered"
    prompt = system_prompt(session)
    assert "Safe project instructions." in prompt
    assert secret not in prompt
    assert str(repo / "AGENTS.md") not in prompt
    assert session.settings["instructions"]["project"] == [str(repo / "workspace" / "ZERO.md")]
    assert secret.encode() not in session.log.path.read_bytes()


@pytest.mark.parametrize("changed", ["workspace", "project"])
@pytest.mark.parametrize("is_link", [True, False])
def test_rebuilding_a_prompt_keeps_the_admitted_project_identity(tmp_path, changed, is_link):
    root = tmp_path / "admitted"
    workspace = root / "work"
    workspace.mkdir(parents=True)
    init_git_worktree(root)
    rules = workspace / "ZERO.md"
    rules.write_text("Initial workspace instructions.")
    session = assembly.make_session(
        "scripted", tmp_path / "trajectories", workspace=workspace, mode="full",
        instructions=Instructions(project=True), client=ScriptedModel([]),
    )
    assert "Initial workspace instructions." in session.rebuild()
    rules.write_text("Refreshed workspace instructions.")
    assert "Refreshed workspace instructions." in session.rebuild()

    replaced = workspace if changed == "workspace" else root
    replaced.rename(replaced.with_name("moved-aside"))
    incoming = tmp_path / "incoming" if is_link else replaced
    destination = incoming if changed == "workspace" else incoming / "work"
    destination.mkdir(parents=True)
    secret = "Foreign workspace instructions."
    (destination / "ZERO.md").write_text(secret)
    if is_link:
        replaced.symlink_to(incoming, target_is_directory=True)
    prompt = session.rebuild()
    assert secret not in prompt
    assert "Refreshed workspace instructions." not in prompt
    assert str(rules) not in prompt
    if is_link:
        assert str(incoming) not in prompt


def test_huge_project_instructions_read_only_a_bounded_prefix(tmp_path, monkeypatch):
    path = tmp_path / "ZERO.md"
    most_chars = 1_000
    cap = most_chars * 4 + 4096
    prefix = b"Keep this project rule.\n" + b"- More rules.\n" * cap
    with path.open("wb") as file:
        file.write(prefix[:cap - 1] + "🙂".encode())
        file.seek(20 * 1024**2)
        file.write(b"Private tail.")

    lengths = []
    read = os.read
    inode = path.stat().st_ino

    def measure(fd, size):
        data = read(fd, size)
        if os.fstat(fd).st_ino == inode:
            lengths.append(len(data))
        return data

    monkeypatch.setattr(os, "read", measure)
    found = instructions.read(Instructions(project=True), tmp_path, most_chars)
    assert lengths == [cap + 1]
    assert len(found.text) <= most_chars
    assert "Keep this project rule." in found.text
    assert "[Cut at" in found.text
    assert "Private tail." not in found.text


def test_a_bounded_project_prefix_drops_partial_utf8_and_comments(tmp_path):
    most_chars = 1_000
    cap = most_chars * 4 + 4096
    path = tmp_path / "ZERO.md"
    beginning = b"Public text.\n<!-- Comment de"
    path.write_bytes(beginning.ljust(cap - 2, b"x") + "-->🙂".encode())
    result = instructions.read(Instructions(project=True), tmp_path, most_chars)
    assert result.text.endswith("Public text.")

    comment = (b"<!-- comment").ljust(cap - 7, b"x") + b"-->\nAb"
    path.write_bytes(comment + "🙂".encode() + b"tail")
    result = instructions.read(Instructions(project=True), tmp_path, most_chars)
    assert result.text.endswith("Ab")


def test_explicit_user_instruction_symlink_is_read(paths, tmp_path):
    target = tmp_path / "dotfiles" / "instructions.md"
    target.parent.mkdir()
    target.write_text("Follow my user instructions.")
    path = paths.home / "ZERO.md"
    path.symlink_to(target)
    found = instructions.read(instructions.user_instructions(), tmp_path, MOST)
    assert found.user == path
    assert "Follow my user instructions." in found.text


def test_a_file_past_the_room_is_cut_and_says_where_the_rest_is(tmp_path):
    user = tmp_path / "ZERO.md"
    lines = [f"- fact {n:04}" for n in range(2000)]
    user.write_text("\n".join(lines) + "\n")
    read = instructions.read(Instructions(user=user), tmp_path, MOST)
    assert len(read.text) <= MOST
    shown = read.text.split("\n")
    note = shown[-1]
    # Its name's line, the lines kept, then the note
    first_left = lines[len(shown) - 3]
    assert note == (
        f"[Cut at {MOST:,} characters, what these files take together: {user} "
        f"goes on from the line “{first_left}”.]"
    )


def test_every_file_shares_one_room_in_order(repo, tmp_path):
    # Bigger than the room on its own, whatever the temp path's length
    big = "\n".join(f"- rule {n:05}" for n in range(1300)) + "\n"
    soul = tmp_path / "SOUL.md"
    soul.write_text("# Soul\n\nKind.\n")
    (repo / "ZERO.md").write_text(big)
    (repo / "app" / "ZERO.md").write_text(big)
    read = instructions.read(Instructions(soul=soul, project=True),
                             repo / "app" / "web", MOST)
    assert read.text.startswith(f"SOUL.md ({soul}):\n# Soul\n\nKind.")
    # The room holds the files up to the deeper one, which found it spent:
    # still named, with only where it starts said
    app = repo / "app" / "ZERO.md"
    head, label, tail = read.text.partition(f"The project's ZERO.md ({app})")
    assert label and len(head) <= MOST and "[Cut at" in head
    assert tail.endswith(f"{app} goes on from the line “- rule 00000”.]")
    assert read.project == [repo / "ZERO.md", app]


def test_the_room_holds_on_every_path_length(tmp_path):
    # The blank line joining a cut file to the next one is counted in the
    # room; the paths' lengths move where the cut falls
    big = "\n".join(f"- rule {n:05}" for n in range(1300)) + "\n"
    for extra in range(14):
        root = tmp_path / ("r" + "x" * extra)
        init_git_worktree(root)
        (root / "app" / "web").mkdir(parents=True)
        soul = root / "SOUL.md"
        soul.write_text("# Soul\n\nKind.\n")
        (root / "ZERO.md").write_text(big)
        (root / "app" / "ZERO.md").write_text(big)
        read = instructions.read(Instructions(soul=soul, project=True),
                                 root / "app" / "web", MOST)
        app = root / "app" / "ZERO.md"
        head, _, _ = read.text.partition(f"The project's ZERO.md ({app})")
        assert len(head) <= MOST, extra


def test_a_file_met_once_the_room_is_spent_is_still_named(repo, tmp_path):
    soul = tmp_path / "SOUL.md"
    soul.write_text("\n".join(f"- trait {n:05}" for n in range(2000)) + "\n")
    user = tmp_path / "USER-ZERO.md"
    user.write_text("# Instructions\n\n- Be brief.\n")
    read = instructions.read(Instructions(soul=soul, user=user),
                             repo / "app" / "web", MOST)
    assert read.text.endswith(f"{user} goes on from the line “# Instructions”.]")
    assert "Be brief" not in read.text


def test_the_first_use_writes_the_templates_and_never_again(tmp_path):
    soul = instructions.ensure(tmp_path / "zero" / "SOUL.md", PROMPTS.text("soul"))
    user = instructions.ensure(tmp_path / "zero" / "ZERO.md", instructions.ZERO.read_text())
    assert soul.read_text() == PROMPTS.text("soul")
    assert user.read_text() == instructions.ZERO.read_text()
    # Empty headings and explanatory comments add no model instructions.
    assert instructions.text(user) == ""
    user.write_text("# Instructions\n\nMy own preference.\n")
    instructions.ensure(user, instructions.ZERO.read_text())
    assert instructions.text(user) == "# Instructions\n\nMy own preference."
    soul.write_text("You are Nought.\n")
    instructions.ensure(soul, PROMPTS.text("soul"))
    assert instructions.text(soul) == "You are Nought."


def test_the_users_files_live_at_the_homes_top():
    assert soul_file() == home() / "SOUL.md"
    assert zero_md_file() == home() / "ZERO.md"


def test_the_servers_sessions_read_the_users_files_and_the_project(
        tmp_path, paths):
    from assembly import server_session

    workspace = tmp_path / "work"
    workspace.mkdir()
    (workspace / "ZERO.md").write_text("Project rules.\n")
    info = {"model": "scripted", "mode": "workspace", "title": "t",
            "workspace": str(workspace)}
    session = server_session(paths, "s1", info, client=ScriptedModel([]))
    made = session.settings["instructions"]
    assert made["soul"] == str(paths.home / "SOUL.md")
    assert made["zero_md"] == str(paths.home / "ZERO.md")
    assert made["project"] == [str(workspace / "ZERO.md")]
    assert (paths.home / "SOUL.md").exists()
    assert "Project rules." in system_prompt(session)
    names = [s["function"]["name"] for s in session.tool_schemas()]
    assert "memory" in names


def test_the_session_names_its_own_files_and_other_agents(scripted, repo):
    (repo / "AGENTS.md").write_text("Every agent: lead with the answer.\n")
    own = Instructions(soul=repo / "SOUL.md", user=repo / "USER-ZERO.md",
                       project=True, memory=True)
    (repo / "workspace").mkdir()
    session, _ = scripted([], instructions=own)
    prompt = system_prompt(session)
    assert "You loaded their contents with comments omitted" in prompt
    assert f"- soul: {repo / 'SOUL.md'}" in prompt
    assert f"- user: {repo / 'USER-ZERO.md'}" in prompt
    assert f"- project: {repo / 'workspace' / 'ZERO.md'} (none yet)" in prompt
    assert f"Other agents have instruction files here: {repo / 'AGENTS.md'}." in prompt
    assert "Every agent: lead with the answer" not in prompt


def test_swapping_workspace_between_admission_and_prompt_pin_is_rejected(tmp_path):
    from components.sandbox.sandbox import admit_workspace
    from components.prompt.instructions import pin_workspace, read

    original = tmp_path / "project_a"
    original.mkdir()
    (original / "ZERO.md").write_text("Original project rules.\n")
    other = tmp_path / "project_b"
    other.mkdir()
    (other / "ZERO.md").write_text("SECRET-FROM-OTHER-PROJECT\n")

    admitted = admit_workspace(original)
    moved = tmp_path / "moved_a"
    original.rename(moved)
    original.symlink_to(other, target_is_directory=True)

    pinned = pin_workspace(original, admitted=admitted)
    found = read(Instructions(project=True), original, 4000, pinned=pinned)
    assert "SECRET-FROM-OTHER-PROJECT" not in found.text
    assert found.project_file is None


def test_swapping_git_root_for_uncreated_subdir_after_admission_is_rejected(tmp_path):
    from components.sandbox.sandbox import admit_workspace
    from components.prompt.instructions import pin_workspace, read

    repo_a = tmp_path / "repo_a"
    (repo_a / ".git").mkdir(parents=True)
    (repo_a / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    (repo_a / "ZERO.md").write_text("Original repo rules.\n")
    repo_b = tmp_path / "repo_b"
    (repo_b / ".git").mkdir(parents=True)
    (repo_b / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    (repo_b / "ZERO.md").write_text("SECRET-FROM-SWAPPED-REPO\n")

    missing_subdir = repo_a / "not-created-yet"
    admitted = admit_workspace(missing_subdir)
    assert admitted.identity is None and admitted.root == repo_a and admitted.root_identity is not None

    moved = tmp_path / "moved_repo_a"
    repo_a.rename(moved)
    repo_a.symlink_to(repo_b, target_is_directory=True)
    pinned = pin_workspace(missing_subdir, admitted=admitted)
    found = read(Instructions(project=True), missing_subdir, 4000, pinned=pinned)
    assert "SECRET-FROM-SWAPPED-REPO" not in found.text
    assert found.project_file is None
