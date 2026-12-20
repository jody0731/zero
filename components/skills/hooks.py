"""Lazy skill discovery, trusted invocation, and compaction carry."""

from itertools import chain

from core import entries, timeline, tools
from core.hooks import CarryCandidate, Hook
from components.skills.entries import (
    INVOKED, REATTACHED, reattached_entry, saved_snippets, skill_details, skill_text,
)
from components.skills.found import SkillProblem, cut
from components.skills.invoke import invoked_skill
from components.skills.prompts import PROMPTS
from components.skills.tool import skills

READER = skills.__name__
CANDIDATE_DESCRIPTION_CHARS = 200


def previous_entries(previous):
    if previous is not None:
        yield from (node for node in entries.matching(previous, "skill_loaded", include_private=False)
                    if node.type == REATTACHED)


def loaded_in(records, cleared_lines):
    """Yield skill metadata with whether its original text was cleared."""
    for record in records:
        for node, effective_origin, _, _ in entries.walk(record.entry, include_private=False):
            if (
                entries.has(node, "skill_loaded")
                and node.type == INVOKED
                and effective_origin in ("user", "system")
            ):
                is_decl = node.get("loaded_by") == "declarative"
                if effective_origin == "system" and not is_decl:
                    continue
                yield {**{key: node.get(key) for key in ("name", "folder", "found_in")},
                       "source": "declarative" if is_decl else "user"}, False
        for result in timeline.result_entries(record.entry):
            loaded = result.get("tool") == "read_skill" or (
                result.get("tool") == READER and result.get("keep_in_context")
            )
            if (not loaded or not result.get("ran")
                    or any(result.get(key) for key in ("failed", "denied", "bad_call"))):
                continue
            fields = result.get("fields") or {}
            if fields.get("name"):
                yield {**{key: fields.get(key) for key in ("name", "folder", "found_in")},
                       "source": "tool"}, str(record.seq) in cleared_lines


def authorized_candidates(previous, replaced_records, kept_records, cleared_lines):
    tail = tuple(loaded_in(kept_records, cleared_lines))
    verbatim = {item["name"] for item, cleared in tail if not cleared}
    loaded = chain(
        (skill for entry in previous_entries(previous) for skill in entry.get("skills") or ()),
        (skill for skill, _ in loaded_in(replaced_records, {})),
        (skill for skill, cleared in tail if cleared),
    )
    candidates = {}
    for skill in loaded:
        name, source = skill.get("name"), skill.get("source")
        if not name or name in verbatim or source not in ("user", "tool", "declarative"):
            continue
        if name not in candidates or source in ("user", "declarative"):
            candidates[name] = skill
    return candidates


class Skills(Hook):
    """The skill catalog and recently loaded instructions of this session."""

    def __init__(self, folders, reserved_commands=(), *, pinned_skills=()):
        self.folders = folders
        self.reserved_commands = reserved_commands
        self.pinned_skills = tuple(dict.fromkeys(pinned_skills))

    def system_prompt(self, session):
        if not tools.allowed_in_context(tools.entry_of(READER), session.tool_context):
            return None
        # Only installed skills contribute to the system prefix.
        catalog = self.folders.found(include_builtin=False)
        kinds = dict.fromkeys(kind for kind, _ in self.folders.folders())
        folders = ", ".join(kinds) + " folders"
        if catalog.skills:
            user_only = len(catalog.all_skills) - len(catalog.skills)
            if user_only:
                line = PROMPTS.text("available_and_user_only",
                    count=len(catalog.skills), folders=folders, user_only=user_only,
                )
            else:
                line = PROMPTS.text("available", count=len(catalog.skills), folders=folders)
        elif catalog.all_skills:
            line = PROMPTS.text("user_only", count=len(catalog.all_skills), folders=folders)
        else:
            line = PROMPTS.text("none_installed", folders=folders)
        return "\n\n" + line

    def turn_input_entries(self, session, text, source):
        # Server input is resolved once at admission, including a catalog miss.
        if session.tool_context.get("on_a_server"):
            return ()
        try:
            invoked = invoked_skill(text, self.folders, self.reserved_commands)
        except SkillProblem:
            return ()
        return (invoked,) if invoked is not None else ()

    def compaction_carry_candidates(self, session, previous, replaced_records, kept_records, cleared_lines):
        candidates = authorized_candidates(previous, replaced_records, kept_records, cleared_lines)
        if not candidates:
            return ()
        catalog = self.folders.found()
        by_name = {skill.name: skill for skill in catalog.all_skills}
        described = []
        for name, item in candidates.items():
            skill = by_name.get(name)
            description = ""
            if skill is not None and (item["source"] in ("user", "declarative") or not skill.user_only):
                description = cut(skill.description, CANDIDATE_DESCRIPTION_CHARS)
            described.append(CarryCandidate(name, description))
        return tuple(described)

    def _mandatory_declarative_items(self, candidates, kept_records, cleared_lines):
        """Declarative and session-pinned skills that must unconditionally survive compaction."""
        verbatim_trusted = {
            item["name"]
            for item, cleared in loaded_in(kept_records, cleared_lines)
            if not cleared and item.get("source") == "declarative"
        }
        items = {}
        for name, item in candidates.items():
            if item.get("source") == "declarative" and name not in verbatim_trusted:
                items[name] = item
        for name in self.pinned_skills:
            if name in verbatim_trusted or name in items:
                continue
            existing = candidates.get(name)
            if existing is not None:
                items[name] = {**existing, "source": "declarative"}
            else:
                items[name] = {"name": name, "source": "declarative"}
        return list(items.values())

    @staticmethod
    def _admitted_bodies(previous, replaced_records, kept_records):
        """Recover already-admitted skill bodies from prior handoffs and turn records."""
        bodies = {}
        for entry in previous_entries(previous):
            snippets = saved_snippets(entry)
            if snippets:
                bodies.update(snippets)
        for record in chain(replaced_records, kept_records):
            for node, effective_origin, _, _ in entries.walk(
                record.entry, include_private=False,
            ):
                if (
                    entries.has(node, "skill_loaded")
                    and node.type == INVOKED
                    and effective_origin in ("user", "system")
                ):
                    name = node.get("name")
                    body = node.get("text")
                    if name and isinstance(body, str) and body:
                        bodies[name] = body
        return bodies

    def compaction_carry(self, session, previous, replaced_records, kept_records, cleared_lines,
                         selected_names):
        candidates = authorized_candidates(previous, replaced_records, kept_records, cleared_lines)
        mandatory = self._mandatory_declarative_items(candidates, kept_records, cleared_lines)
        mandatory_names = {item["name"] for item in mandatory}
        preserved_bodies = self._admitted_bodies(previous, replaced_records, kept_records)
        carried = []
        if selected_names is None:
            prev = self._carry_previous(
                previous, kept_records, cleared_lines, fallback_bodies=preserved_bodies,
            )
            prev_decl = set()
            for entry in prev:
                carried.append(entry)
                if entry.get("declarative"):
                    for item in entry.get("skills") or ():
                        if item.get("name"):
                            prev_decl.add(item["name"])
            missing_decl = [item for item in mandatory if item["name"] not in prev_decl]
            if missing_decl:
                extra_decl = self._reattach(
                    missing_decl, declarative=True, fallback_bodies=preserved_bodies,
                )
                if extra_decl is not None:
                    carried.append(extra_decl)
            return tuple(carried)
        selected = set(selected_names)
        regular = [
            skill for name, skill in candidates.items()
            if name in selected and name not in mandatory_names
        ]
        if mandatory:
            decl_entry = self._reattach(
                mandatory, declarative=True, fallback_bodies=preserved_bodies,
            )
            if decl_entry is not None:
                carried.append(decl_entry)
        if regular:
            reg_entry = self._reattach(regular, declarative=False)
            if reg_entry is not None:
                carried.append(reg_entry)
        return tuple(carried)

    def _carry_previous(self, previous, kept_records, cleared_lines, *, fallback_bodies=None):
        saved = tuple(previous_entries(previous))
        if not saved:
            return ()
        verbatim = {skill["name"] for skill, cleared in loaded_in(kept_records, cleared_lines)
                    if not cleared}
        carried = []
        for entry in saved:
            is_decl = bool(entry.get("declarative"))
            skills = entry.get("skills") or ()
            remaining = [skill for skill in skills if skill["name"] not in verbatim]
            if len(remaining) == len(skills):
                carried.append(entry)
                continue
            unavailable = entry.get("unavailable") or ()
            if not remaining and not unavailable:
                continue
            snippets = saved_snippets(entry) if remaining else {}
            if snippets is None:
                rebuilt = self._reattach(
                    remaining, unavailable, declarative=is_decl,
                    fallback_bodies=fallback_bodies if is_decl else None,
                )
                if rebuilt is not None:
                    carried.append(rebuilt)
            else:
                carried.append(reattached_entry(
                    remaining,
                    [snippets[skill["name"]] for skill in remaining],
                    unavailable,
                    declarative=is_decl,
                ))
        return tuple(carried)

    def _reattach(self, selected, unavailable=(), *, declarative=False, fallback_bodies=None):
        if not selected and not unavailable:
            return None
        catalog = self.folders.found()
        kept, snippets, missing = [], [], list(unavailable)
        for item in selected:
            include_user_only = item["source"] in ("user", "declarative")
            name = item["name"]
            skill = catalog.named(name, include_user_only=include_user_only)
            if skill is None:
                saved = fallback_bodies.get(name) if (declarative and fallback_bodies) else None
                if saved:
                    kept.append(item)
                    snippets.append(saved)
                else:
                    missing.append(name)
                continue
            try:
                snippet = skill_text(skill, include_user_only=include_user_only)
            except SkillProblem:
                saved = fallback_bodies.get(name) if (declarative and fallback_bodies) else None
                if saved:
                    kept.append(item)
                    snippets.append(saved)
                else:
                    missing.append(name)
                continue
            kept.append({**skill_details(skill), "source": item["source"]})
            snippets.append(snippet)
        return reattached_entry(kept, snippets, missing, declarative=declarative)
