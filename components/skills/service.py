"""List skills for clients and attach a trusted invocation at admission."""

import hashlib
import json
from pathlib import Path

import paths
from paths import default_workspace
from components.skills import writer
from components.skills.entries import INVOKED
from components.skills.found import (
    MOST_FILE_BYTES, SKILL_FILE, STANDARD_FOLDER, SkillFolders, SkillProblem, parsed, read_file,
)
from components.skills.hooks import previous_entries
from components.skills.invoke import declarative_skills, invoked_skill
from core import attribution, entries, replay
from protocol.commands import RESERVED_COMMANDS
from server.services import PreparedMessage, Refused, Service


def _session_pins(row):
    raw = row.get("pins") if isinstance(row, dict) else None
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except ValueError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


class SkillsService(Service):
    name = "skills"
    principal_messages = ("skills/orchestration/list", "skills/orchestration/save")

    def __init__(self, own):
        self.own = own

    def messages(self):
        return {
            "skills/list": self.list_skills,
            "skills/orchestration/list": self.list_orchestration_skills,
            "skills/orchestration/save": self.save_orchestration_skill,
        }

    def _folders(self, request, principal):
        if not attribution.is_user_actor(principal.actor):
            raise Refused("Only a human session can browse or edit orchestration skills here.")
        root = Path(request.get("workspace") or default_workspace())
        if not root.is_absolute() or not root.is_dir():
            raise Refused("Choose an existing absolute workspace.")
        return SkillFolders(root.resolve(), self.own)

    def list_orchestration_skills(self, request, principal):
        folders = self._folders(request, principal)
        rows = []
        for item in folders.found().orchestration_skills:
            if item.name != item.folder.name or f"/{item.name}" in RESERVED_COMMANDS:
                continue
            row = {"name": item.name, "description": item.description, "found_in": item.found_in,
                   "path": str(item.path)}
            if request.get("name") == item.name:
                try:
                    raw = read_file(item.path)
                    fields, body = parsed(raw)
                    row.update(instructions=body, description=fields["description"],
                               revision=hashlib.sha256(raw.encode()).hexdigest())
                except (SkillProblem, KeyError) as exc:
                    raise Refused(f"Reload this skill. {exc}") from None
            rows.append(row)
        return {"ok": True, "skills": rows, "workspace": str(folders.workspace)}

    def save_orchestration_skill(self, request, principal):
        folders = self._folders(request, principal)
        try:
            name = writer.checked_name(request["name"])
            if f"/{name}" in RESERVED_COMMANDS:
                raise Refused(f"/{name} is a command. Give the skill a different name.")
            selected = folders.found().named(name, include_user_only=True)
            if request["scope"] == "user":
                if selected and selected.found_in == "project":
                    raise Refused("A project skill already owns that name here. Choose another name.")
                root, relative = self.own, Path(name) / SKILL_FILE
            elif request["scope"] == "project" and folders.workspace != folders.workspace.parent:
                root = folders.workspace
                if selected and selected.found_in == "project" and request.get("revision"):
                    root = selected.skills_folder.parent.parent
                relative = STANDARD_FOLDER / name / SKILL_FILE
            else:
                raise Refused("Choose a project folder or save to your own skills.")
            with paths.changing(root / relative.parts[0]):
                existing = {}
                try:
                    raw, clipped = paths.read_bounded_inside(root, relative, MOST_FILE_BYTES)
                except FileNotFoundError:
                    if request["revision"]:
                        raise Refused("The original is missing. Reload before saving.")
                else:
                    if clipped or hashlib.sha256(raw).hexdigest() != request["revision"]:
                        raise Refused("This skill already exists or changed. Reload before saving.")
                    existing, _ = parsed(raw.decode())
                metadata = existing.get("metadata") or {}
                if not isinstance(metadata, dict):
                    raise Refused("Skill metadata must be a mapping.")
                existing["metadata"] = {**metadata, "zero": "orchestration"}
                body = writer.skill_text(name, request["description"], request["instructions"],
                                         existing.get("compatibility"), existing)
                paths.write_whole_inside(root, relative, body.encode(), exclusive=not request["revision"])
            return {"ok": True, "name": name, "path": str(root / relative)}
        except (OSError, ValueError, KeyError, writer.NotWritten, SkillProblem) as error:
            raise Refused(f"Could not save this skill. {error}") from None

    def workspace(self, session, workspace):
        if session is None:
            return workspace or default_workspace()
        row = self.runtime.store.session(session)
        if row is None:
            return None
        switch = json.loads(row["switch"]) if row.get("switch") else {}
        return switch.get("workspace") or row["workspace"]

    def validate_skills(self, workspace, skills):
        """Validate declarative `skills=[...]` against `workspace` and own skills folders."""
        if skills is None:
            return None
        folder = Path(workspace or default_workspace())
        if not folder.is_absolute() or not folder.is_dir():
            raise Refused(f"a workspace is an existing absolute folder, not {workspace!r}")
        try:
            names, _ = declarative_skills(skills, SkillFolders(folder.resolve(), self.own))
        except SkillProblem as problem:
            raise Refused(str(problem)) from None
        return names

    def _already_loaded_names(self, sid, *, upto_seq=None):
        """Declarative skill names already present in `sid`'s active post-compaction context."""
        if sid is None:
            return set()
        try:
            records = self.runtime.read_branch(sid)
        except Exception:
            return set()
        if not records:
            return set()
        if upto_seq is not None:
            records = [r for r in records if r.seq <= upto_seq]
            if not records:
                return set()
        active_records = replay.in_context(records)
        loaded = set()
        for record in active_records:
            entry = record.entry if hasattr(record, "entry") else record
            for node, effective_origin, _, _ in entries.walk(entry, include_private=False):
                if (
                    entries.has(node, "skill_loaded")
                    and node.type == INVOKED
                    and node.get("loaded_by") == "declarative"
                    and effective_origin in ("user", "system")
                ):
                    if name := node.get("name"):
                        loaded.add(name)
            for node in previous_entries(entry):
                is_decl_node = node.get("declarative") is True
                for item in node.get("skills") or ():
                    if (
                        (is_decl_node or item.get("source") == "declarative")
                        and (name := item.get("name"))
                    ):
                        loaded.add(name)
        return loaded

    def list_skills(self, request):
        session = request.get("session")
        workspace = self.workspace(session, request.get("workspace"))
        if workspace is None:
            raise Refused(f"no session {session!r}")
        folder = Path(workspace)
        if not folder.is_absolute():
            raise Refused(f"a workspace is an absolute folder, not {workspace!r}")
        catalog = SkillFolders(folder.resolve(), self.own).found(reserved_commands=RESERVED_COMMANDS)
        return {"ok": True, "notes": catalog.notes, "skills": [
            {"name": skill.name, "description": skill.description,
             "found_in": skill.found_in, "user_only": skill.user_only,
             "collides_with_command": f"/{skill.name}" in RESERVED_COMMANDS}
            for skill in catalog.all_skills
        ]}

    def prepare_message(self, message, extra, *, principal=None):
        extra = extra or {}
        if message.reply_to is not None:
            return None
        children = []
        fork_sid = getattr(message, "fork_session_id", None)
        fork_seq = getattr(message, "fork_seq", None)
        project_id = getattr(message, "project_id", None)
        if message.session is not None:
            workspace = self.workspace(message.session, message.workspace)
        else:
            project_root = None
            if not message.workspace and project_id is not None:
                projects = self.runtime.services.get("projects")
                if projects is not None:
                    project_root = projects.require_project(project_id).root
            if message.workspace:
                workspace = message.workspace
            elif project_root:
                workspace = project_root
            elif fork_sid is not None:
                workspace = self.workspace(fork_sid, None)
            else:
                workspace = self.workspace(None, None)
        if workspace is None:
            return None
        folder = Path(workspace)
        if not folder.is_absolute() or (message.session is None and not folder.is_dir()):
            return None
        folders = SkillFolders(folder.resolve(), self.own)

        # 1. Declarative skills from session pins + per-submit `skills=[...]`.
        desired = []
        if message.session is not None:
            row = self.runtime.store.session(message.session)
            pinned_skills = _session_pins(row).get("skills")
            if isinstance(pinned_skills, list):
                desired.extend(pinned_skills)
        else:
            if fork_sid is not None:
                parent_row = self.runtime.store.session(fork_sid)
                parent_skills = _session_pins(parent_row).get("skills")
                if isinstance(parent_skills, list):
                    desired.extend(parent_skills)
            init_pins = extra.get("initial_pins")
            if isinstance(init_pins, dict) and isinstance(init_pins.get("skills"), list):
                desired.extend(init_pins["skills"])
        per_msg_skills = extra.get("skills")
        if isinstance(per_msg_skills, list):
            desired.extend(per_msg_skills)
        declarative_children = []
        if desired:
            try:
                _, loaded_entries = declarative_skills(desired, folders)
            except SkillProblem as problem:
                raise Refused(str(problem)) from None
            if message.session is not None:
                already = self._already_loaded_names(message.session)
            elif fork_sid is not None:
                cutoff = extra.get("_fork_cutoff_seq", fork_seq)
                already = self._already_loaded_names(fork_sid, upto_seq=cutoff)
            else:
                already = set()
            for entry in loaded_entries:
                if entry.get("name") not in already:
                    already.add(entry.get("name"))
                    declarative_children.append(entry.to_dict())

        # 2. Trusted slash-command skill invocation.
        if (
            (attribution.is_user_source(message.source) or message.source == "mcp")
            and message.text.lstrip().startswith("/")
        ):
            try:
                invoked = invoked_skill(message.text, folders, RESERVED_COMMANDS)
            except SkillProblem as problem:
                raise Refused(str(problem)) from None
            if invoked is not None:
                children.append(invoked.to_dict())

        if not declarative_children and not children:
            return None

        def claim(db, sid, payload):
            add = []
            if declarative_children:
                queued_names = set()
                rows = db.execute(
                    "SELECT payload FROM inbox WHERE session = ? "
                    "AND status IN ('queued', 'delivered') AND kind = 'user'",
                    (sid,),
                ).fetchall()
                for row in rows:
                    try:
                        pending_payload = json.loads(row["payload"])
                    except ValueError:
                        continue
                    for item in pending_payload.get("entries") or ():
                        if (
                            isinstance(item, dict)
                            and item.get("type") == INVOKED
                            and isinstance(item.get("fields"), dict)
                            and item["fields"].get("loaded_by") == "declarative"
                        ):
                            name = item["fields"].get("name")
                            if isinstance(name, str) and name:
                                queued_names.add(name)
                for item in declarative_children:
                    name = (item.get("fields") or {}).get("name")
                    if not name or name not in queued_names:
                        if name:
                            queued_names.add(name)
                        add.append(item)
            add.extend(children)
            if add:
                payload["entries"] = [*(payload.get("entries") or ()), *add]

        return PreparedMessage(claim=claim)
