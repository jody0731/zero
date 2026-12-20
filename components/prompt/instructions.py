"""What a session reads at its start, after the code's own lines (what ZERO
is and runs on, when it acts): ZERO's character (SOUL.md),
the user's ZERO.md (their instructions, them, their machines and what ZERO
remembers) and the project's ZERO.md files, from the git root down to the
workspace (Codex's walk, with ZERO's own file name).

The user edits every one of them by hand; ZERO changes them only through its
memory tool (memory/), so the harness's own rules (how its tools work, what
they may touch) stay in code, where no file can undo them. Another agent's
files on the walk (AGENTS.md, CLAUDE.md) are found and named, never read in:
they are written for those agents. The files share one room, a share of the
session's context that the assembly works out, and a cut says where the rest
is (OpenClaw, Hermes). HTML comments are for the user and never reach
the model; a heading left with nothing under it is dropped too. The first use
writes the user's two files from the templates beside this file.

"""

import codecs
import re
import stat
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path

import paths
from operating_system import files
from components.prompt.prompts import PROMPTS, opening

HERE = Path(__file__).resolve().parent
ZERO = HERE / "ZERO.md"
# The file a project's folders hold for ZERO, and other agents' own
PROJECT_FILE = "ZERO.md"
OTHER_AGENT_FILES = ("AGENTS.md", "CLAUDE.md")
# The longest piece of a line a cut quotes
QUOTED_CHARS = 60
COMMENT = re.compile(r"<!--.*?(?:-->|\Z)", re.DOTALL)
HEADING = re.compile(r"^#{1,6} ")


@dataclass(frozen=True)
class Instructions:
    """What a session reads: `soul` and `user`, the paths of SOUL.md and the
    user's ZERO.md (None: none); `project`, whether the project's ZERO.md
    files are read; `memory`, whether the memory tool may change them."""

    soul: Path | None = None
    user: Path | None = None
    project: bool = False
    memory: bool = False
    shipped_soul: bool = False
    preview: bool = False


@dataclass
class InstructionsRead:
    """What a session read at its start: the text that leads its system
    prompt, the files it came from, where the project's ZERO.md is (None for
    a workspace of /, which has no project) and the other agents' files the
    walk found."""

    text: str = ""
    soul: Path | None = None
    user: Path | None = None
    project: list = field(default_factory=list)
    project_file: Path | None = None
    others: list = field(default_factory=list)

    def record(self):
        """What the session's log keeps of it."""
        return {
            "soul": str(self.soul) if self.soul else None,
            "zero_md": str(self.user) if self.user else None,
            "project": [str(p) for p in self.project],
        }


def ensure(path, template):
    """The user's file, written from `template` when there is none."""
    path = Path(path)
    if not path.exists():
        paths.write_whole(path, template)
    return path


def text(path):
    """The file as the model gets it (`clean`); "" for no file."""
    try:
        return clean(Path(path).read_text(encoding="utf-8"))
    except (FileNotFoundError, IsADirectoryError):
        return ""


def clean(raw):
    """A file's text as the model gets it: comments out, empty sections out,
    blank runs squeezed."""
    sections = []
    for part in re.split(r"(?m)^(?=#{1,6} )", COMMENT.sub("", raw)):
        part = part.strip()
        if not part:
            continue
        head, _, body = part.partition("\n")
        if HEADING.match(head) and not body.strip():
            continue
        sections.append(re.sub(r"\n{3,}", "\n\n", part))
    return "\n\n".join(sections)


def cut(body, room, path, limit):
    """`body` in `room` characters at most: whole lines, then a line that says
    where the rest of `path` goes on. `limit` is the room the files share,
    which the note names."""
    if len(body) <= room:
        return body
    kept = []
    for line in body.split("\n"):
        quoted = line.strip()[:QUOTED_CHARS]
        note = (
            f"[Cut at {limit:,} characters, what these files take together: "
            f"{path} goes on from the line “{quoted}”.]"
        )
        # The line that doesn't fit beside its note is where the rest starts
        if len("\n".join(kept + [line])) + 2 + len(note) > room:
            return ("\n".join(kept) + "\n\n" + note).lstrip("\n")
        kept.append(line)
    return body


def is_git_worktree(folder):
    """Recognize Git metadata, including a linked worktree's gitdir file."""
    try:
        paths.read_bounded_inside(folder, ".git/HEAD", 0)
        return True
    except (OSError, ValueError):
        pointer = b"gitdir: "
        try:
            prefix, _ = paths.read_bounded_inside(folder, ".git", len(pointer))
            return prefix == pointer
        except (OSError, ValueError):
            return False


def project_root(workspace, *, resolve=True):
    """The nearest Git worktree root, or the workspace itself."""
    workspace = Path(workspace)
    if resolve:
        workspace = workspace.resolve()
    if workspace == workspace.parent:
        return None
    for folder in (workspace, *workspace.parents):
        if folder != folder.parent and is_git_worktree(folder):
            return folder
    return workspace


def walk(root, workspace):
    """The folders from the project's root down to the workspace."""
    workspace = Path(workspace).resolve()
    if not workspace.is_relative_to(root):
        return []
    folders = [workspace]
    while folders[-1] != root and folders[-1] != folders[-1].parent:
        folders.append(folders[-1].parent)
    return list(reversed(folders))


@dataclass(frozen=True, slots=True)
class PinnedWorkspace:
    path: Path
    identity: tuple[int, int] | None = None
    root: Path | None = None
    root_identity: tuple[int, int] | None = None


def directory_identity(info):
    return (info.st_dev, info.st_ino) if stat.S_ISDIR(info.st_mode) else None


def pin_workspace(workspace, *, admitted=None):
    """Record the admitted directories without keeping them open between reads."""
    if admitted is not None:
        return PinnedWorkspace(
            Path(admitted.path),
            admitted.identity,
            Path(admitted.root) if admitted.root is not None else None,
            admitted.root_identity,
        )
    workspace = Path(workspace)
    try:
        workspace = workspace.resolve()
    except OSError:
        return PinnedWorkspace(workspace)
    root = project_root(workspace, resolve=False)
    if root is None:
        return PinnedWorkspace(workspace)

    def identity_of(folder):
        try:
            return paths.directory_identity_no_symlinks(folder)
        except (OSError, ValueError):
            return None

    identity = identity_of(workspace)
    root_identity = identity if root == workspace else identity_of(root)
    return PinnedWorkspace(workspace, identity, root, root_identity)


def open_project_folders(pinned, opened):
    """Check pinned directory identities before reading through verified descriptors."""
    root = pinned.root
    if root is None or pinned.root_identity is None:
        return ()
    try:
        fd = opened.enter_context(paths.open_directory_inside(root.anchor, root.relative_to(root.anchor)))
        if directory_identity(files.fstat(fd)) != pinned.root_identity:
            return ()
        folders = [(root, fd)]
        folder = root
        for part in pinned.path.relative_to(root).parts:
            try:
                fd = opened.enter_context(paths.open_directory_inside(fd, part))
            except FileNotFoundError:
                if pinned.identity is None:
                    return folders
                return ()
            folder = folder / part
            folders.append((folder, fd))
        if pinned.identity is not None and directory_identity(files.fstat(fd)) != pinned.identity:
            return ()
        return folders
    except (OSError, ValueError):
        return ()


def read(instructions, workspace, most_chars, *, pinned=None):
    """What a session with these instructions reads in `workspace`: its
    files in order, SOUL.md, the user's ZERO.md, the project's, in
    `most_chars` characters together. A file met once they are spent is
    still named, with the line where it starts, so none goes unsaid."""
    found = InstructionsRead(soul=instructions.soul, user=instructions.user)
    parts = [PROMPTS.system['soul']] if instructions.shipped_soul else []
    room = most_chars

    def add(label, body, path):
        nonlocal room
        # The room keeps two characters for the blank line that joins the
        # next file to this one
        block = label + cut(body, room - len(label) - 2, path, most_chars)
        parts.append(block)
        room -= len(block) + 2

    # Each file's text under its name and path: told that the sandbox hides
    # ZERO's home, a model read SOUL.md's text, unnamed, as the harness's own
    for label, path in (("SOUL.md", instructions.soul),
                        ("The user's ZERO.md", instructions.user)):
        if path is not None:
            body = text(path)
            if instructions.preview and not path.exists():
                body = clean(PROMPTS.text("soul") if path == instructions.soul
                             else ZERO.read_text(encoding="utf-8"))
            if body:
                add(f"{label} ({path}):\n", body, path)
    if instructions.project:
        pinned = pin_workspace(workspace) if pinned is None else pinned
        max_bytes = most_chars * 4 + 4096
        with ExitStack() as opened:
            folders = open_project_folders(pinned, opened)
            if folders:
                found.project_file = pinned.root / PROJECT_FILE
            for folder, fd in folders:
                for name in OTHER_AGENT_FILES:
                    try:
                        paths.read_bounded_inside(fd, name, 0)
                    except (OSError, ValueError):
                        continue
                    found.others.append(folder / name)
                path = folder / PROJECT_FILE
                try:
                    raw, truncated = paths.read_bounded_inside(fd, PROJECT_FILE, max_bytes)
                except (OSError, ValueError):
                    continue
                body = clean(codecs.utf_8_decode(raw, "replace", not truncated)[0])
                if not body:
                    continue
                add(f"The project's ZERO.md ({path}):\n", body, path)
                found.project.append(path)
    found.text = "\n\n".join(parts)
    return found


def weight_text(weight):
    """A kind of token's weight as the opening says it: "1/50" for a whole
    fraction, else two figures ("4", "3.5", "0.28")."""
    if 0 < weight < 1 and abs(1 / weight - round(1 / weight)) < 0.01 / weight:
        return f"1/{round(1 / weight)}"
    return f"{weight:.2g}"


def system_prompt(found, model, weights=None, frame="", allowed_tools=None):
    return opening(model, found.text if found else "",
                   tuple(map(weight_text, weights)) if weights else None, frame, allowed_tools)


def user_instructions(*, preview=False):
    """The user's own files, written from the templates on first use, the
    project's, and the memory tool to change them: what a server's session
    reads."""
    return Instructions(
        preview=preview,
        soul=paths.soul_file() if preview else ensure(paths.soul_file(), PROMPTS.text("soul") + "\n"),
        user=paths.zero_md_file() if preview else ensure(paths.zero_md_file(), ZERO.read_text(encoding="utf-8")),
        project=True,
        memory=True,
    )


def shipped_instructions():
    """The soul ZERO ships with and nothing else: the evals' yardstick, which
    the user's files never move."""
    return Instructions(shipped_soul=True)
