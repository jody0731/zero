"""The permissions memory: calls that run without an ask because someone
already said yes to them.

Three kinds of grant, each read from where it is kept, never held in memory
alone, so a restart, a switch of mode or a second client sees the same:
  plan     the calls of an approved plan (tool.py), each exactly as
           listed, until the user's next message: from the log
  session  "Yes, and don't ask again this session for …", picked by the user
           (an `answer` record's choice): from the log; a `forget` record
           takes one back
  saved    the same, saved by the user: from ~/.zero/permissions.toml
           (paths.permissions_file), for every session
A grant can answer a tool's ask on an interactive turn. The repeat guard also
honors grants. Caps still require their own answer. A remark tells the model
why a call ran unasked.

What "don't ask again" offers is each tool's own (its Grant, core/tools.py;
from Codex, OpenCode and Claude Code): for bash, each part's prefix
(shell/commands.py) and for a file tool, its path. A later call is covered
when every item it would be granted already is. A grant is
{"tool", <its field>: [items]}, as the user's saved file keeps it.
"""

import json
import re
import secrets
import sys
import tomllib
from datetime import datetime
from pathlib import Path

import paths
from core import attribution, entries, tools
from core.asking import PROJECT, SAVED, waiting_ask
from core.hooks import Hook

PLAN = "propose_plan"
SAVED_HEAD = (
    "# Permissions saved from an ask in ZERO: calls these cover run in "
    "every\n# session without asking. /permissions lists them; delete a block "
    "to take one back.\n"
)
# permissions.toml's format, a line under its head (paths.FILE_FORMAT_KEY)
FILE_FORMAT = 1

PLAN_REMARK = "(Run without review: one of the calls of the plan the user approved.)"
SESSION_REMARK = "(Run without review: the user allowed {what} for this session.)"
PROJECT_REMARK = "(Allowed in this project by user grant for {what}.)"
SAVED_REMARK = "(Run without review: the user saved a permission for {what}.)"
OUTSIDE_SANDBOX_RULE = "outside_sandbox"


def declared_grant(name):
    """The tool's grant descriptor dict, or None for a tool that offers none."""
    meta = tools.metadata_of(name, "permissions") or {}
    return meta.get("grant")


def grant_fields():
    """The lists a grant may keep, as the tools declare them."""
    fields = []
    for _, meta in tools.tools_with_metadata("permissions"):
        grant = meta.get("grant")
        while grant is not None:
            if grant["field"] not in fields:
                fields.append(grant["field"])
            grant = grant.get("previous")
    return fields


def dialect_scope(declared):
    # An omitted dialect means bash in the permission file and in session and project records.
    dialect = declared["dialect"]() if declared.get("dialect") else None
    return {"dialect": dialect} if dialect and dialect != "bash" else {}


def same_dialect(grant, scope):
    return grant.get("dialect", "bash") == scope.get("dialect", "bash")


def grant_items(declared, call):
    return getattr(call, "notes", {}).get("grant_items") or declared["of"](call.args or {})


def offer(call):
    """The grant "don't ask again" would make for this call, or None."""
    declared = declared_grant(call.name)
    if declared is None:
        return None
    found = grant_items(declared, call)
    return {"tool": call.name, declared["field"]: found, **dialect_scope(declared)} if found else None


def covered(grants, call):
    """Whether these grants (all for the call's tool) cover the call."""
    return covering_grant(grants, call) is not None


def covering_grant(grants, call):
    """The scope that covers this call, including an older narrow grant."""
    declared = declared_grant(call.name)
    while declared is not None:
        field = declared["field"]
        wanted = grant_items(declared, call)
        scope = dialect_scope(declared)
        have = {x for g in grants if same_dialect(g, scope) for x in g.get(field, ())}
        if wanted and set(wanted) <= have:
            return {"tool": call.name, field: list(wanted), **scope}
        declared = declared.get("previous")
    return None


def describe(grant):
    """A grant in a few words, its tool's ("`cd` and `git push` commands")."""
    declared = declared_grant(grant["tool"])
    while declared is not None:
        if declared["field"] in grant:
            return declared["words"](grant)
        declared = declared.get("previous")
    # A saved grant for a tool this ZERO doesn't have
    return f"{grant['tool']} to " + ", ".join(sorted(items(grant)))


def items(grant):
    """What a grant names: its prefixes, servers or paths."""
    return {x for field in grant_fields() for x in grant.get(field, ())}


def call_key(name, arguments):
    """A call as the loop keys it (core/records.py's Call.key)."""
    return (name, tools.normalise(arguments))


def plan_digest_key(name, arguments):
    """JSON-safe string key matching `call_key(name, arguments)` for plan digests."""
    return json.dumps(list(call_key(name, arguments)), separators=(",", ":"))


def judge_grant(entry):
    notes = entry.get("notes") or {}
    return (entry.get("by") == "judge" or notes.get("by") == "judge"
            or bool(notes.get("judge")) or (notes.get("granted") or {}).get("by") == "judge")


def plan_grants(records, *, requires_user=False):
    """Map of approved plan call keys to their approved plan digests (or None)."""
    approved = {}
    for record in records:
        entry = record.entry
        if attribution.is_turn_input(entry) and not attribution.is_notice(entry):
            approved.clear()
        elif (entries.has(entry, "tool_result") and entry.get("tool") == PLAN
              and entry.get("ran") and not entry.get("denied") and not entry.get("failed")):
            if judge_grant(entry) or (requires_user and not attribution.requires_user(entry)):
                continue
            try:
                calls = json.loads(entry.get("arguments"))["calls"]
            except (ValueError, KeyError, TypeError):
                continue
            saved_digests = (entry.get("notes") or {}).get("plan_digests") or {}
            for call in calls:
                arguments = json.dumps(call["arguments"])
                key = call_key(call["tool"], arguments)
                digest = saved_digests.get(plan_digest_key(call["tool"], arguments))
                approved.setdefault(key, set()).add(digest)
    return approved


def is_revocation(entry):
    return entries.has(entry, "note") and entry.get("record_type") == "forget"


def session_grants(records):
    """This session's grants, oldest first: {id, by, scope, grant, time}."""
    offers, grants, forgotten = {}, {}, set()
    for record in records:
        entry = record.entry
        notes = entry.get("notes") or {}
        if (entries.has(entry, "ask") and notes.get("offer")
                and not judge_grant(entry) and notes["offer"].get("by") != "judge"):
            offers[entry.id] = notes["offer"]
        elif entries.has(entry, "answer") and entry.get("yes"):
            ask = entries.linked_to(entry, "answers")
            choice = entry.get("choice")
            if choice in ("session", "saved") and ask in offers and not judge_grant(entry):
                grants[ask] = {
                    "id": ask, "by": "user", "scope": choice,
                    "grant": entries.thaw(offers[ask]), "time": record.time,
                }
        elif is_revocation(entry):
            forgotten.add(entry.get("grant"))
    return [g for key, g in grants.items() if key not in forgotten]


def read_saved(path, notes=None):
    """The user's saved grants: {id, by, scope, grant, time}. A file that
    can't be read counts as none (fewer grants only means more asks)."""
    if path is None:
        return []
    try:
        data = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        note = f"{path} can't be read, so no saved permission holds: {e}"
        if notes is not None:
            notes.append(note)
        else:
            print(f"ZERO: {note}", file=sys.stderr, flush=True)
        return []
    found = data.get(paths.FILE_FORMAT_KEY, FILE_FORMAT)
    if isinstance(found, int) and found > FILE_FORMAT:
        note = paths.newer_note(path, found, FILE_FORMAT)
        if notes is not None:
            notes.append(note)
        else:
            print(f"ZERO: {note}", file=sys.stderr, flush=True)
    saved = []
    for entry in data.get("allow", []):
        if (not isinstance(entry, dict) or not isinstance(entry.get("tool"), str)
                or entry.get("by") == "judge"):
            continue
        grant = {"tool": entry["tool"]}
        if "dialect" in entry:
            if entry["dialect"] not in ("bash", "powershell"):
                continue
            grant["dialect"] = entry["dialect"]
        for field in grant_fields():
            if isinstance(entry.get(field), list):
                grant[field] = [str(x) for x in entry[field]]
        saved.append({
            "id": str(entry.get("id", "")), "by": "user", "scope": "saved",
            "grant": grant, "time": entry.get("saved"),
        })
    return saved


def save(path, grant, session=None):
    """Add a grant to the user's file; returns its id."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    grant_id = f"p-{secrets.token_hex(3)}"
    lines = [
        "", "[[allow]]", f"id = {json.dumps(grant_id)}",
        f"tool = {json.dumps(grant['tool'])}",
    ]
    if "dialect" in grant:
        lines.append(f"dialect = {json.dumps(grant['dialect'])}")
    for field in grant_fields():
        if field in grant:
            items = ", ".join(json.dumps(x, ensure_ascii=False) for x in grant[field])
            lines.append(f"{field} = [{items}]")
    lines.append(f"saved = {json.dumps(datetime.now().astimezone().isoformat())}")
    if session is not None:
        lines.append(f"session = {json.dumps(session)}")
    with paths.changing(path):
        text = path.read_text(encoding="utf-8") if path.exists() else (
            f"{SAVED_HEAD}{paths.FILE_FORMAT_KEY} = {FILE_FORMAT}\n")
        paths.write_whole(
            path, text.rstrip("\n") + "\n" + "\n".join(lines) + "\n",
            mode=0o600)
    return grant_id


def save_grant(path, ask, choice, session):
    """A "saved" answer to an ask: its grant to the user's file at `path`
    (None: no file, as in the evals, where it counts for the session)."""
    if choice == SAVED and path is not None:
        save(path, ask["notes"]["offer"], session=session)


def forget_saved(path, grant_id):
    """Remove a saved grant's block; whether it was there."""
    path = Path(path)
    if not path.exists():
        return False
    with paths.changing(path):
        blocks = re.split(r"(?m)^(?=\[\[allow\]\])",
                          path.read_text(encoding="utf-8"))
        marker = f"id = {json.dumps(grant_id)}"
        kept = [b for b in blocks if marker not in b.splitlines()]
        if len(kept) == len(blocks):
            return False
        paths.write_whole(path, "".join(kept))
    return True


def listing(records, saved_path, project_grants=()):
    """Every grant that holds in a session: its plan's calls aside. A "saved"
    answer counts from the user's file; without one (the evals), for the
    session."""
    grants = []
    for grant in session_grants(records):
        if grant["scope"] == "saved":
            if saved_path is not None:
                continue
            grant = {**grant, "scope": "session"}
        grants.append(grant)
    grants.extend(project_grants)
    grants.extend(read_saved(saved_path))
    fields = grant_fields()
    return [row for row in grants if any(row["grant"].get(field) for field in fields)]


def _project_grant_eligible(call, rule):
    """Whether `rule` on `call` may offer or use a project-scoped grant."""
    if rule.get("every_mode") or rule.get("requires_user"):
        return False
    context = getattr(call.turn.session, "tool_context", None) or {}
    if rule.get("rule") == OUTSIDE_SANDBOX_RULE and context.get("writable_paths_narrowed"):
        return False
    return True


def _live_project_adapter(call):
    """Return the live project-grant adapter attached to `call`'s session, if any."""
    context = getattr(call.turn.session, "tool_context", None) or {}
    return context.get("project_grants")


def _matching_entries(entries, call_name, declared):
    return [
        entry for entry in entries
        if entry["grant"]["tool"] == call_name
        or (declared.get("across_tools") and declared["field"] in entry["grant"])
    ]


def _used_entries(entries, want):
    wanted = items(want)
    return [
        entry for entry in entries
        if same_dialect(entry["grant"], want) and any(
            set(entry["grant"].get(field, ())) & wanted
            for field in grant_fields() if field in want
        )
    ]


class GrantCheck(Hook):
    """Marks what a call's "don't ask again" would grant (`offer`), and a call
    a grant covers (`granted`), which core/asking.py's ask_of() then passes
    over. On unattended turns, a crossing still asks so approval refuses it."""

    def __init__(self, saved, unattended):
        self.saved = saved
        self.unattended = unattended

    def before_tool(self, call):
        if call.error or call.name == PLAN:
            return None
        rule = call.notes.get("rule") or {}
        if rule.get("crossing") and self.unattended(call.turn):
            return None
        if rule.get("action") != "ask":
            call.resolve_grant = self._granted
            return None
        found = offer(call)
        if found is not None:
            call.notes["offer"] = found
            # The words the box and the consent check put to the user
            call.notes["offer_text"] = describe(found)
            if _project_grant_eligible(call, rule):
                adapter = _live_project_adapter(call)
                project_id = adapter.project_id() if adapter is not None else None
                if project_id:
                    call.notes["offer_project_id"] = project_id
        granted = self._granted(call)
        if granted is not None:
            call.notes["granted"] = granted
        return None

    def approve(self, call):
        """A green call's ask was passed over: the model is told why."""
        granted = call.notes.get("granted")
        if granted is None or waiting_ask(call.notes, granted=False) is None:
            return None
        if granted["scope"] == "plan":
            text = PLAN_REMARK
        elif granted["scope"] == PROJECT:
            text = PROJECT_REMARK.format(what=describe(granted["grant"]))
        elif granted["scope"] == "saved":
            text = SAVED_REMARK.format(what=describe(granted["grant"]))
        else:
            text = SESSION_REMARK.format(what=describe(granted["grant"]))
        call.remarks.append(text)
        return None

    def _granted(self, call):
        records = call.turn.session.log.branch()
        rule = call.notes.get("rule") or {}
        approved_plans = plan_grants(
            records, requires_user=rule.get("requires_user", False),
        )
        if not rule.get("require_direct_approval") and call.key in approved_plans:
            current_digest = rule.get("plan_digest")
            if current_digest is None or current_digest in approved_plans[call.key]:
                return {"scope": "plan", "by": "user"}
        if rule.get("every_mode"):
            return None
        declared = declared_grant(call.name)
        if declared is None:
            return None
        project_id = None
        raw_project = []
        if _project_grant_eligible(call, rule):
            adapter = _live_project_adapter(call)
            if adapter is not None:
                project_id = adapter.project_id()
                if project_id:
                    raw_project = adapter.grants(project_id)
        # Partition grants to evaluate precedence strictly: session -> project -> global.
        held = listing(records, self.saved, project_grants=raw_project)
        session_entries = _matching_entries(
            [entry for entry in held if entry["scope"] == "session"], call.name, declared,
        )
        want = covering_grant([entry["grant"] for entry in session_entries], call)
        if want is not None:
            used = _used_entries(session_entries, want)
            return {
                "scope": "session",
                "by": "user",
                "grant": want,
                "ids": [entry["id"] for entry in used],
            }

        project_entries = _matching_entries(
            [entry for entry in held if entry["scope"] == PROJECT], call.name, declared,
        )
        if project_entries:
            session_and_project = session_entries + project_entries
            want = covering_grant([entry["grant"] for entry in session_and_project], call)
            if want is not None:
                used = _used_entries(session_and_project, want)
                return {
                    "scope": PROJECT,
                    "by": "user",
                    "project_id": project_id,
                    "grant": want,
                    "ids": [entry["id"] for entry in used],
                }

        saved_entries = _matching_entries(
            [entry for entry in held if entry["scope"] == "saved"], call.name, declared,
        )
        all_entries = session_entries + project_entries + saved_entries
        want = covering_grant([entry["grant"] for entry in all_entries], call)
        if want is None:
            return None
        used = _used_entries(all_entries, want)
        if all(entry["scope"] == "saved" for entry in used):
            scope = "saved"
        elif any(entry["scope"] == PROJECT for entry in used):
            scope = PROJECT
        else:
            scope = "session"
        result = {
            "scope": scope,
            "by": "user",
            "grant": want,
            "ids": [entry["id"] for entry in used],
        }
        if scope == PROJECT and project_id:
            result["project_id"] = project_id
        return result
