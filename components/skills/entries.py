"""Skill entries and the shared rendering of attributed instructions."""

import re
from html import escape

from core.entries import Entry, EntrySpec
from components.skills.found import files_of, instructions_of

INVOKED = "skills/invoked"
REATTACHED = "skills/reattached"
FROM = {
    "builtin": "the built-in skills",
    "project": "the project's skills folder",
    "zero": "your own skills folder",
    "user": "the user's skills folder",
}
HEADING = '<skill name="{name}" from="{whose}" folder="{folder}">'
SAVED_HEADING = re.compile(HEADING.format(
    name=r'([^"]+)', whose=r'[^"\n]+', folder=r'([^"]+)',
) + "\n")
NEEDS = "Its author says it needs: {needs}"
FOLDER = ("Its folder is {folder}: the paths its instructions name are "
          "relative to it. {files}")
FILES = "Its files: {files}."
MORE_FILES = "{files}, and {more} more"
NO_FILES = "It holds its SKILL.md alone."
UNREADABLE = "the skill {name} can't be read now: {problem}."
UNAVAILABLE = "Selected skills no longer available on disk: {names}."
INVOKED_BY_SLASH = (
    "ZERO loaded the installed skill {name} from {whose} "
    "for the slash command in this message:"
)
INVOKED_DECLARATIVE = (
    "ZERO loaded the installed skill {name} from {whose} "
    "for this session:"
)


def files_line(folder):
    """The skill's files, as the folder line names them."""
    listed, more = files_of(folder)
    if not listed:
        return NO_FILES
    names = ", ".join(listed)
    if more:
        names = MORE_FILES.format(files=names, more=more)
    return FILES.format(files=names)


def heading(name, found_in, folder):
    return HEADING.format(name=escape(name), whose=FROM[found_in],
                          folder=escape(str(folder)))


def skill_text(skill, *, include_user_only=False):
    instructions, needs = instructions_of(skill, include_user_only=include_user_only)
    parts = [f"{heading(skill.name, skill.found_in, skill.folder)}\n{instructions}\n</skill>"]
    if needs:
        parts.append(NEEDS.format(needs=needs))
    parts.append(FOLDER.format(folder=skill.folder, files=files_line(skill.folder)))
    return "\n".join(parts)


def skill_details(skill):
    return {"name": skill.name, "found_in": skill.found_in, "folder": str(skill.folder)}


def project_invoked(entry):
    body = entry.get("text") or ""
    if not body:
        return ""
    name = entry.get("name")
    found_in = entry.get("found_in")
    if name and found_in in FROM:
        template = (
            INVOKED_DECLARATIVE
            if entry.get("loaded_by") == "declarative"
            else INVOKED_BY_SLASH
        )
        header = template.format(name=name, whose=FROM[found_in])
        return f"{header}\n{body}"
    return body


def project_reattached(entry):
    return entry.get("text") or ""


ENTRY_SPECS = (
    EntrySpec(INVOKED, frozenset({"model_visible", "skill_loaded", "system_passage"}),
              project=project_invoked, public_fields=("name", "found_in", "folder", "loaded_by")),
    EntrySpec(REATTACHED, frozenset({"model_visible", "skill_loaded"}),
              project=project_reattached, public_fields=("skills", "unavailable", "declarative")),
)


def unavailable_note(names):
    return UNAVAILABLE.format(names=", ".join(names)) if names else ""


def reattached_entry(skills, snippets, unavailable, *, declarative=False):
    text = "\n\n".join(filter(None, (*snippets, unavailable_note(unavailable))))
    fields = {"skills": skills, "unavailable": unavailable, "text": text}
    if declarative:
        fields["declarative"] = True
    return Entry(REATTACHED, origin="system", fields=fields)


def saved_snippets(entry):
    """Match the recorded name and folder even if the source label has changed."""
    skills = entry.get("skills") or ()
    text = entry.get("text") or ""
    if unavailable := entry.get("unavailable"):
        text = text.removesuffix("\n\n" + unavailable_note(unavailable))
    expected = [(escape(skill["name"]), escape(skill["folder"])) for skill in skills]
    keys = set(expected)
    matches = [match for match in SAVED_HEADING.finditer(text) if match.groups() in keys]
    if len(keys) != len(skills) or [match.groups() for match in matches] != expected:
        return None
    starts = [match.start() for match in matches]
    stops = [*starts[1:], len(text)]
    return {skill["name"]: text[start:stop].removesuffix("\n\n")
            for skill, start, stop in zip(skills, starts, stops)}
