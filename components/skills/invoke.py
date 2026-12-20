"""Resolve a slash invocation in the trusted caller's workspace."""

from core.entries import Entry
from components.skills.entries import INVOKED, UNREADABLE, skill_details, skill_text
from components.skills.found import NAME_FORM, SkillProblem


def parse_slash_skill(text, reserved_commands):
    """Return (skill name, explicit) for a possible invocation."""
    words = text.split(None, 1)
    if not words:
        return None
    first = words[0]
    if first == "/skill":
        if len(words) == 1:
            raise SkillProblem("Use /skill <name> to start a skill.")
        return words[1].split(None, 1)[0], True
    if first.startswith("/") and first not in reserved_commands:
        name = first[1:]
        if "/" not in name and NAME_FORM.fullmatch(name):
            return name, False
    return None


def invoked_skill(text, folders, reserved_commands):
    parsed = parse_slash_skill(text, reserved_commands)
    if parsed is None:
        return None
    name, explicit = parsed
    skill = folders.found().named(name, include_user_only=True)
    if skill is None:
        if explicit:
            raise SkillProblem(f"No skill named {name!r} is installed.")
        return None
    try:
        rendered = skill_text(skill, include_user_only=True)
    except SkillProblem as problem:
        raise SkillProblem(UNREADABLE.format(name=name, problem=problem)) from problem
    return Entry(INVOKED, origin="user", fields={**skill_details(skill), "text": rendered})


def declarative_skills(names, folders):
    """Validate and build trusted `system_passage` entries for declarative `skills=[...]`."""
    if not isinstance(names, (list, tuple)):
        raise SkillProblem("skills must be a list of installed skill names.")
    deduped = []
    seen = set()
    for raw in names:
        if not isinstance(raw, str) or not raw.strip():
            raise SkillProblem("Each skill name must be a non-empty string.")
        cleaned = raw.strip()
        if cleaned not in seen:
            seen.add(cleaned)
            deduped.append(cleaned)
    if not deduped:
        return [], ()
    catalog = folders.found()
    resolved = []
    missing = []
    for name in deduped:
        skill = catalog.named(name, include_user_only=True)
        if skill is None:
            missing.append(name)
        else:
            resolved.append(skill)
    if missing:
        available = sorted(skill.name for skill in catalog.all_skills)
        installed_text = ", ".join(available) if available else "none"
        raise SkillProblem(
            f"Unknown skill(s): {', '.join(missing)}. Installed skills: {installed_text}."
        )
    loaded = []
    for skill in resolved:
        try:
            rendered = skill_text(skill, include_user_only=True)
        except SkillProblem as problem:
            raise SkillProblem(UNREADABLE.format(name=skill.name, problem=problem)) from problem
        loaded.append(
            Entry(
                INVOKED,
                fields={
                    **skill_details(skill),
                    "loaded_by": "declarative",
                    "text": rendered,
                },
            )
        )
    return [skill.name for skill in resolved], tuple(loaded)
