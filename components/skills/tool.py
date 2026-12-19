"""Discover, read, and write skills through a session's skills folders."""

import fnmatch
from itertools import islice

from components.skills.prompts import PROMPTS
from core.tools import ERROR, Result, tool
from components.skills import regular_expression, writer
from components.skills.entries import FROM, UNREADABLE, files_line, skill_details, skill_text
from components.skills.found import SkillProblem, cut, instructions_of, one_line

SNIPPET_CHARS = 200


def catalog_result(matched, limit):
    shown = matched[:limit]
    text = "\n".join([f"{len(matched)} matching skills.", *(text for _, text in shown)])
    return Result(text, fields={"skills": [skill.name for skill, _ in shown], "total": len(matched)})


def skill_label(skill):
    return f"- {skill.name} ({skill.found_in}, {skill.folder})"


def limit_error(limit, maximum):
    if type(limit) is not int or not 1 <= limit <= maximum:
        return Result(ERROR + f"limit must be a whole number from 1 to {maximum}.", failed=True)
    return None


@tool(
    PROMPTS,
    injected=('skills',),
    traits=("side_by_side",),
    metadata={"permissions": {"needs_permission": lambda args: False}},
    ready=lambda context: context.get("skills") is not None,
)
def glob_skills(pattern: str = '*', limit: int = 20, skills=None):
    if not isinstance(pattern, str):
        return Result(ERROR + "pattern must be a string.", failed=True)
    if error := limit_error(limit, 100):
        return error
    folded = pattern.casefold()
    matches = [
        (skill, f"{skill_label(skill)}\n  Author description: {cut(skill.description, SNIPPET_CHARS)}")
        for skill in skills.found().skills if fnmatch.fnmatchcase(skill.name.casefold(), folded)
    ]
    return catalog_result(matches, limit)


def snippet(value, match):
    start = max(0, match.start() - SNIPPET_CHARS // 4)
    prefix = "…" if start else ""
    return cut(prefix + one_line(value[start:start + SNIPPET_CHARS + 1]), SNIPPET_CHARS)


@tool(
    PROMPTS,
    injected=('skills',),
    traits=("side_by_side",),
    metadata={"permissions": {"needs_permission": lambda args: False}},
    ready=lambda context: context.get("skills") is not None,
)
def grep_skills(pattern: str, limit: int = 10, skills=None):
    if error := limit_error(limit, 50):
        return error
    try:
        regex, search_work = regular_expression.compile_search(pattern)
        work_left = regular_expression.CATALOG_WORK_LIMIT
        matched = []
        for skill in skills.found().skills:
            try:
                instructions, _ = instructions_of(skill)
            except SkillProblem:
                continue
            snippets = []
            for label, value in (("name", skill.name), ("description", skill.description),
                                 ("instructions", instructions)):
                work, may_match = search_work(value)
                work_left -= work
                if work > regular_expression.FIELD_WORK_LIMIT or work_left < 0:
                    raise regular_expression.SearchError(regular_expression.WORK_LIMIT)
                if may_match:
                    snippets.extend(
                        f"  Author {label}: {snippet(value, match)}"
                        for match in islice(regex.finditer(value), 2 - len(snippets))
                    )
                if len(snippets) == 2:
                    break
            if snippets:
                matched.append((skill, "\n".join([skill_label(skill), *snippets])))
        return catalog_result(matched, limit)
    except regular_expression.SearchError as error:
        return Result(ERROR + str(error), failed=True)


@tool(
    PROMPTS,
    injected=('skills',),
    summary=lambda args: f"read_skill {args.get('name', '')}",
    ready=lambda context: context.get("skills") is not None,
    traits=("side_by_side", "never_cleared"),
    metadata={"permissions": {"needs_permission": lambda args: False}},
)
def read_skill(name: str, skills=None):
    found = skills.found()
    skill = found.named(str(name).strip())
    if skill is None:
        return Result(
            ERROR + f"no model-invocable skill named {name!r} is installed. {len(found.skills)} "
            "model-invocable skills are available; glob_skills and grep_skills find them.",
            failed=True,
        )
    try:
        return Result(skill_text(skill), fields=skill_details(skill))
    except SkillProblem as problem:
        return Result(ERROR + UNREADABLE.format(name=skill.name, problem=problem), failed=True)


WRITE_CROSSING = (
    "It changes the skills available to sessions via glob_skills, grep_skills, read_skill, and /name."
)
SHOWN_CHARS = 2000
WRITTEN = (
    "Wrote the skill {name} in {folder}{over}. It is available immediately "
    "via glob_skills, grep_skills, read_skill, and /name. {files}"
)
OVER = ", over the one there"
NOT_WRITTEN = "Not written: {why}."
TAKEN = ("a skill named {name} is in {whose}, {folder}; a name another skills "
         "folder uses is taken")


def skill_folder(limits, context):
    folders = context.get("skills")
    return folders.own if folders and folders.own else "your skills folder"


def clipped(text, whole=False):
    text = str(text or "")
    if whole or len(text) <= SHOWN_CHARS:
        return text
    return f"{text[:SHOWN_CHARS]}… [{len(text) - SHOWN_CHARS:,} more characters]"


def write_summary(args, whole=False):
    """Summarize a skill write for approval."""
    files = args.get("files") if isinstance(args.get("files"), dict) else {}
    lines = [f"write_skill {args.get('name', '')}: "
             f"{' '.join(str(args.get('description', '')).split())}",
             clipped(args.get("instructions"), whole)]
    for path, text in files.items():
        if text is None:
            lines.append(f"remove {path}")
        else:
            lines.append(f"{path}:\n{clipped(text, whole)}")
    return "\n".join(lines)


def write_crossing(args):
    return {"rule": "skill", "fact": WRITE_CROSSING, "why": args.get("reason"),
            "every_mode": True}


def can_write(context):
    found = context.get("skills")
    return found is not None and found.own is not None


@tool(
    PROMPTS,
    injected=('skills',),
    values={
        "folder": skill_folder,
    },
    summary=write_summary,
    ready=can_write,
    metadata={"permissions": {"crossing": write_crossing}},
)
def write_skill(
    name: str, description: str, instructions: str, files: dict = None,
    compatibility: str = None, reason: str = '', skills=None,
):
    """`skills`: the session's SkillFolders; ZERO's own folder is where a
    skill is written (writer.py)."""
    if skills is None or skills.own is None:
        return Result(ERROR + "this session has no skills folder of its own.",
                      failed=True)
    wanted = str(name or "").strip()
    other = next((s for s in skills.found().all_skills
                  if s.name == wanted and s.found_in != "zero"), None)
    if other is not None:
        why = TAKEN.format(name=wanted, whose=FROM[other.found_in],
                           folder=other.folder)
        return Result(NOT_WRITTEN.format(why=why), failed=True)
    try:
        folder, replaced = writer.write(skills.own, wanted, description,
                                        instructions, files, compatibility)
    except writer.NotWritten as why:
        return Result(NOT_WRITTEN.format(why=why), failed=True)
    except OSError as error:
        return Result(NOT_WRITTEN.format(why=error), failed=True)
    text = WRITTEN.format(name=wanted, folder=folder,
                          over=OVER if replaced else "",
                          files=files_line(folder))
    return Result(text, fields={"name": wanted, "folder": str(folder)})


TOOLS = (glob_skills, grep_skills, read_skill, write_skill)
