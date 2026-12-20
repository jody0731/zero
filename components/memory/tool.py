"""Interactive workspace edits to user instructions require a content-bound diff."""

import difflib
import hashlib
import re
import sys
from pathlib import Path
from typing import Literal

import paths
from operating_system import files, locks
from core import tools
from components.memory.prompts import PROMPTS
from core.tools import tool
from components.prompt.instructions import clean

ACTIONS = ("add", "replace", "remove")
# Names used in approval requests and refusals.
ASK_NAMES = {
    "soul": "SOUL.md", "user": "the user's ZERO.md",
    "project": "the project's ZERO.md",
}
HEADING = re.compile(r"^#{1,6}\s+(.*?)\s*$")
# The approval shows the full diff even when a summary is clipped.
SHOWN_CHARS = 2000
# Where a change lives from now: this session (its result) and every later
# one (the file)
NOW = (
    "It now reads as below, in this session from here on, where the system "
    "message still shows it as it read when that message was written, and in "
    "every session started from now."
)


class Refusal(str):
    """Why a change isn't made, with {name} for the file's name."""


def title(heading):
    """A heading's words, without its #s."""
    return str(heading).strip().lstrip("#").strip()


def changed(text, action, new, old, heading):
    """`text` after the change, or a Refusal."""
    if action == "add":
        if not new or not new.strip():
            return Refusal("Not changed: add needs text.")
        return added(text, new.strip("\n").rstrip() + " " + tools.provenance(), heading)
    if action not in ACTIONS:
        return Refusal("Not changed: action is add, replace or remove.")
    if action == "replace" and (new is None or not old):
        return Refusal("Not changed: replace needs text and old_text.")
    if action == "remove" and not old:
        return Refusal("Not changed: remove needs old_text.")
    count = text.count(old)
    if count == 0:
        return Refusal("Not changed: old_text isn't in {name}.")
    if count > 1:
        return Refusal(
            f"Not changed: old_text occurs {count} times in {{name}}; it names "
            "one place."
        )
    at = text.index(old)
    end = at + len(old)
    if action == "replace" and old == new:
        return text
    # Refresh the attribution at the end of the edited line. Removing the
    # whole entry also removes its date, including when old_text omits it.
    start_of_line = at == 0 or text[at - 1] == "\n"
    tail = end if old.endswith("\n") else text.find("\n", end)
    tail = len(text) if tail < 0 else tail
    part = text[end:tail]
    if action == "remove":
        if start_of_line and re.fullmatch(r" \(zero, \d{4}-\d\d-\d\d\)", part):
            end = tail
        if start_of_line and not old.endswith("\n") and text[end:end + 1] == "\n":
            end += 1
        return text[:at] + text[end:]
    line = new + part
    if new.strip():
        ending = line[len(line.rstrip("\n")):]
        line = re.sub(r" \(zero, \d{4}-\d\d-\d\d\)$", "", line.rstrip("\n"))
        line += " " + tools.provenance() + ending
    return text[:at] + line + text[tail:]


def added(text, new, heading):
    """`new` at the end of `heading`'s section, the heading made at the end
    when missing; at the end of the file with no heading."""
    body = text.rstrip("\n")
    lead = body + "\n\n" if body else ""
    if not heading or not title(heading):
        return f"{lead}{new}\n"
    wanted = title(heading).lower()
    lines = text.split("\n")
    found = None
    for number, line in enumerate(lines):
        match = HEADING.match(line)
        if match and match.group(1).lower() == wanted:
            found = number
            break
    if found is None:
        return f"{lead}# {title(heading)}\n\n{new}\n"
    end = next(
        (n for n in range(found + 1, len(lines)) if HEADING.match(lines[n])),
        len(lines),
    )
    at = end
    while at > found + 1 and not lines[at - 1].strip():
        at -= 1
    # An empty section gets a blank line under its heading first
    inserted = ([""] if at == found + 1 else []) + new.split("\n")
    done = "\n".join(lines[:at] + inserted + lines[at:])
    return done if done.endswith("\n") else done + "\n"


def clipped(text, whole=False):
    text = str(text or "")
    if whole or len(text) <= SHOWN_CHARS:
        return text
    return f"{text[:SHOWN_CHARS]}… [{len(text) - SHOWN_CHARS:,} more characters]"


def summary(args, whole=False):
    """Summarize the change for an approval request."""
    name = ASK_NAMES.get(args.get("target"), str(args.get("target")))
    action = args.get("action")
    text = clipped(args.get("text"), whole)
    old = clipped(args.get("old_text"), whole)
    if action == "add":
        under = f" under “{title(args['heading'])}”" if args.get("heading") else ""
        return f"memory: add to {name}{under}:\n{text}"
    if action == "replace":
        return f"memory: replace in {name}:\n{old}\nwith\n{text}"
    return f"memory: {action} from {name}:\n{old}"


def refusal(mode, target, own_files):
    if mode not in ("workspace", "full"):
        return f"This session is {mode}."
    if not (own_files or {}).get(target):
        return "This instruction file is unavailable in this session."


def edit(folder, path, args):
    try:
        data, _ = paths.read_bounded_inside(folder, path.name, sys.maxsize - 1)
        before = data.decode("utf-8")
        existed = True
    except FileNotFoundError:
        before, existed = "", False
    after = changed(before, args["action"], args.get("text"),
                    args.get("old_text"), args.get("heading"))
    if isinstance(after, Refusal):
        raise ValueError(after.format(name=path))
    if before == after:
        raise ValueError("The edit would leave the file unchanged.")
    info = files.fstat(folder)
    state = {"path": str(path), "device": info.st_dev, "inode": info.st_ino,
             "existed": existed, "before": hashlib.sha256(before.encode()).hexdigest(),
             "after": hashlib.sha256(after.encode()).hexdigest()}
    return before, after, state


def destination(own_files, target, sandbox):
    path = Path(own_files[target])
    path = path.absolute()
    if target == "project":
        for key in ("soul", "user"):
            other = own_files.get(key)
            if other and path == Path(other).parent.resolve() / Path(other).name:
                raise ValueError("The workspace instructions are the user's own file.")
    if sandbox is not None:
        sandbox.check_publication(path.parent, project=target == "project")
    return path


def crossing(args, context, notes):
    if (context or {}).get("mode") != "workspace" or args.get("target") == "project":
        return None
    fact = "Edit instructions"
    if notes is not None:
        try:
            path = destination(context["own_files"], args["target"], context.get("sandbox"))
            with paths.open_directory_inside(path.anchor, path.parent.relative_to(path.anchor)) as folder:
                before, after, state = edit(folder, path, args)
            # A parked approval retains the state shown before it was answered.
            notes.setdefault("memory_edit", state)
            lines = difflib.unified_diff(before.splitlines(True), after.splitlines(True),
                                         fromfile=str(path), tofile=str(path))
            fact = "".join(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n"
                           for line in lines)
        except (OSError, ValueError, TypeError, KeyError) as error:
            notes["memory_error"] = str(error)
    return {"rule": "memory", "fact": fact, "reason": "Edit instructions",
            "requires_user": True, "require_direct_approval": True,
            "why": args.get("reason")}


def memory_share(limits, context):
    percent = context.get("own_files_percent")
    return f"{percent()}%" if percent else "a share"


@tool(
    PROMPTS,
    injected=("own_files", "notes", "mode", "sandbox"),
    values={
        "share": memory_share,
    },
    summary=summary,
    ready=lambda context: context.get("own_files") is not None,
    metadata={
        "permissions": {"crossing": crossing, "crossing_uses_notes": True},
    },
)
def memory(
    target: Literal[*ASK_NAMES], action: Literal[*ACTIONS], text: str = None,
    old_text: str = None, heading: str = None,
    reason: str = "", own_files=None, notes=None, mode=None, sandbox=None,
):
    if why := refusal(mode, target, own_files):
        return tools.Result(f"Not changed: {why}", failed=True)
    args = {"action": action, "text": text, "old_text": old_text, "heading": heading}
    try:
        path = destination(own_files, target, sandbox)
        with paths.open_directory_inside(path.anchor, path.parent.relative_to(path.anchor)) as folder:
            locks.lock(folder)
            _, after, state = edit(folder, path, args)
            if target == "project":
                identity = getattr(sandbox, "workspace_identity", None)
                if identity and (state["device"], state["inode"]) != identity:
                    raise ValueError("The workspace directory changed.")
            review = (notes or {}).get("memory_edit")
            if (mode == "workspace" and target != "project" or review is not None) and state != review:
                raise ValueError("The file or edit changed after approval.")
            if destination(own_files, target, sandbox) != path:
                raise ValueError("The instruction directory changed.")
            paths.write_whole_inside(folder, path.name, after)
    except (OSError, ValueError) as error:
        return tools.Result(f"Not changed: {error}", failed=True)
    if action == "add":
        under = f" under “{title(heading)}”" if heading and title(heading) else ""
        done = f"Added to {path}{under}."
    elif action == "replace":
        done = f"Replaced in {path}."
    else:
        done = f"Removed from {path}."
    size = f"It holds {len(clean(after)):,} characters as sessions read it."
    return f"{done} {size} {NOW}\n\n{clean(after)}"


# What this component offers the model, in the order it reads them; the
# assembly adds them to core's registry (core/tools.py, add)
TOOLS = (memory,)
