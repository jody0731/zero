"""Offline inspection and staged updates of the local home."""

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import tomllib
from contextlib import closing, nullcontext
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))

import assembly
from operating_system import home_lock
import paths
import settings
from components.projects.store import read_projects_state
from core import attribution, entries, timeline
from custody import oauth, store as custody
from server import rebuild, replies, store
from server.session_actions import title

PREVIOUS_STORES = (13, 14, 15, 16, 17)
RETIRED_ORCHESTRATION = frozenset(("workschemes", "workscheme_trust", "run_workscheme"))
RETIRED_ESTIMATES = {"estimate_minutes", "estimate_weighted_tokens",
                     "estimate_dollars", "past_estimate_at"}
RETIRED_COLUMNS = {
    "jobs": {"due_at"},
    "subagents": RETIRED_ESTIMATES,
}
STAGING = ".update-staging.json"
LIVE_CUSTODY_ENV = "ZERO_VERIFY_LIVE_CUSTODY_DIR"


def update_authority(values):
    changed = False
    for fields in paths.permission_settings(values):
        for key in ("network", "max_network"):
            if fields.get(key) == "web":
                fields[key] = "on"
                changed = True
        for key in ("mode", "runs_as", "max_mode"):
            if fields.get(key) == "ask":
                fields[key] = "workspace"
                changed = True
    return changed


def check_source_settings(path, values):
    update_authority(values)
    paths.check_modes(path, values)


def update_utilities(values):
    """Only a settings map owns these selectors. A model id, tool argument
    or piece of conversation can contain the same string."""
    if not isinstance(values, dict):
        return False
    changed = False
    for key in paths.UTILITY_FIELDS:
        if values.get(key) == paths.RETIRED_UTILITY_DEFAULT:
            values[key] = "auto"
            changed = True
    return changed


def update_tool_pins(values):
    """Map a complete allowlist only. An empty restriction stays an empty restriction."""
    if not isinstance(values, dict) or not isinstance(values.get("tools"), list):
        return False
    before = values["tools"]
    after = []
    for old in before:
        if old in assembly.RETIRED_TOOL_PINS or old in RETIRED_ORCHESTRATION:
            continue
        name = assembly.GRANT_TOOL_RENAMES.get(old, old)
        required = assembly.REQUIRED_TOOL_PINS.get(name)
        if required is not None and not required.issubset(before):
            continue
        if name not in after:
            after.append(name)
    if before == after:
        return False
    values["tools"] = after
    return True


def update_session_settings(field, values, *, source_store):
    """Map each durable authority column to its current and saved settings."""
    nested = {"switch": "_from", "pins": "switches", "turn_pins": "switches"}.get(field)
    if not nested or not isinstance(values, dict):
        return False
    changed = update_utilities(values)
    if source_store < 18:
        changed |= update_tool_pins(values)
        changed |= update_tool_pins(values.get(nested))
        changed |= update_tool_pins(values.get("ceiling"))
    # Agent launches before 17 unconditionally wrote this route, even for
    # callers that had no human approval channel. Preserve explicit routes.
    agent = values.get("agent")
    if (source_store < 17 and field in ("pins", "turn_pins") and isinstance(agent, dict)
            and agent.get("request_id") and not agent.get("workscheme_destination")
            and values.get("ask_policy") == "park_for_user"):
        del values["ask_policy"]
        changed = True
    if isinstance(agent, dict):
        if "workscheme_destination" in agent:
            del agent["workscheme_destination"]
            changed = True
        if str(agent.get("owner", "")).startswith("workscheme:"):
            agent["owner"] = "agent:" + agent["owner"].partition(":")[2]
            changed = True
    return update_utilities(values.get(nested)) or changed


def inline_value(value):
    if isinstance(value, dict):
        return "{" + ", ".join(f"{json.dumps(k)} = {inline_value(v)}" for k, v in value.items()) + "}"
    if isinstance(value, list):
        return "[" + ", ".join(map(inline_value, value)) + "]"
    return settings.toml(value)


def without_door_authority(text):
    """Keep unrelated tables and multiline values byte-for-byte, including apparent headers."""
    header = ""
    pending = ""
    for line in text.splitlines(keepends=True):
        pending += line
        try:
            statement = tomllib.loads(pending)
        except tomllib.TOMLDecodeError:
            continue
        if pending.lstrip().startswith("["):
            header = pending
        elif header:
            statement = tomllib.loads(header + pending)
        retired = paths.retired_door_fields(statement)
        if not retired:
            yield pending
        elif not header:
            # A single inline table can own both the browser port and retired fields.
            keep = {name: value for name, value in statement[paths.HTTP_DOOR_TABLE].items()
                    if name not in retired}
            if keep:
                yield f"{paths.HTTP_DOOR_TABLE} = {inline_value(keep)}\n"
        pending = ""


TOML_TOKEN = re.compile(
    r"""#[^\n]*|(=[ \t]*)?"""
    r"""("{3}(?:\\.|[^\\])*?"{3,5}|'{3}.*?'{3,5}|"(?:\\.|[^"\\])*"|'[^']*')""",
    re.DOTALL,
)


def retired_grant(grant):
    return isinstance(grant, dict) and grant.get("tool") in RETIRED_ORCHESTRATION


def rename_grant(grant):
    if not isinstance(grant, dict):
        return False
    tool = grant.get("tool")
    if not isinstance(tool, str) or tool not in assembly.GRANT_TOOL_RENAMES:
        return False
    grant["tool"] = assembly.GRANT_TOOL_RENAMES[tool]
    return True


def mark_string(match):
    if match[1]:
        return f'{match[1]}"{match.start()}"'
    return match[0]


def update_permissions(path):
    if not path.exists():
        return
    text = path.read_bytes().decode("utf-8")
    expected = tomllib.loads(text)
    # Locate only values owned by allow[].tool. Quoting, comments, inline
    # tables, and unrelated strings survive the round trip unchanged.
    changed = {i for i, item in enumerate(expected.get("allow", [])) if rename_grant(item)}
    keep = [item for item in expected.get("allow", ()) if not retired_grant(item)]
    if len(keep) != len(expected.get("allow", ())):
        # The writer stores each grant in an array of tables. Only re-encode
        # files that lose a table, and verify the complete parsed document.
        expected.pop("allow")
        converted = "".join(f"{json.dumps(k)} = {inline_value(v)}\n" for k, v in expected.items())
        if keep:
            expected["allow"] = keep
        for item in keep:
            converted += "\n[[allow]]\n"
            converted += "".join(f"{json.dumps(k)} = {inline_value(v)}\n" for k, v in item.items())
        if tomllib.loads(converted) != expected:
            raise paths.incompatible(path, "could not preserve unrelated grants")
        paths.write_whole(path, converted.encode(), mode=path.stat().st_mode & 0o777)
        return
    if not changed:
        return

    marked = tomllib.loads(TOML_TOKEN.sub(mark_string, text))
    replacements = {int(marked["allow"][i]["tool"]): expected["allow"][i]["tool"]
                    for i in changed}

    def replace(match):
        name = replacements.get(match.start())
        if not name:
            return match[0]
        quote = match[2][0]
        return f"{match[1]}{quote}{name}{quote}"

    converted = TOML_TOKEN.sub(replace, text)
    if tomllib.loads(converted) != expected:
        raise paths.incompatible(path, "could not preserve saved permissions")
    paths.write_whole(path, converted.encode(), mode=path.stat().st_mode & 0o777)


def update_projects(path):
    if not path.exists():
        return
    data = paths.read_document(path)
    changed = False
    for field in ("projects", "removing_projects"):
        projects = data.get(field, {})
        if not isinstance(projects, dict) or not all(isinstance(item, dict) for item in projects.values()):
            raise paths.incompatible(path, f"invalid '{field}' map")
        ordered = sorted(projects, key=lambda key: (projects[key].get("created_at", 0), key))
        for index, key in enumerate(ordered):
            if "sort_order" not in projects[key]:
                projects[key]["sort_order"] = index
                changed = True
    if not isinstance(data.get("project_grants", {}), dict):
        raise paths.incompatible(path, "invalid 'project_grants' map")
    for group in data.get("project_grants", {}).values():
        if not isinstance(group, list):
            raise paths.incompatible(path, "invalid project grants")
        for item in list(group):
            if isinstance(item, dict) and retired_grant(item.get("grant")):
                group.remove(item)
                changed = True
            elif isinstance(item, dict) and rename_grant(item.get("grant")):
                changed = True
    if changed:
        paths.write_whole(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                          mode=path.stat().st_mode & 0o777)


def update_config(path):
    if not path.exists():
        return
    text = path.read_bytes().decode("utf-8")
    expected = tomllib.loads(text)
    if retired := paths.retired_door_fields(expected):
        door = expected[paths.HTTP_DOOR_TABLE]
        for key in retired:
            del door[key]
        text = "".join(without_door_authority(text))
        actual = tomllib.loads(text)
        if not door and paths.HTTP_DOOR_TABLE not in actual:
            del expected[paths.HTTP_DOOR_TABLE]
        if actual != expected:
            raise paths.incompatible(path, "could not preserve browser configuration")
    for original, current in settings.COMMAND_RENAMES:
        if original not in expected:
            continue
        if current in expected:
            raise paths.incompatible(path, f"conflicting settings for {current}")
        expected[current] = expected.pop(original)
        text = re.sub(rf'(?m)^([ \t]*)(["\']?){original}\2(?=[ \t]*=)',
                      rf'\g<1>\g<2>{current}\g<2>', text, count=1)
        if tomllib.loads(text) != expected:
            raise paths.incompatible(path, f"cannot preserve {original}")
    prior = expected.copy()
    authority = {name: expected[name] for name in ("network", "mode", "runs_as") if name in expected}
    update_authority(authority)
    expected.update(authority)
    update_utilities(expected)
    if expected != prior:
        marked = tomllib.loads(TOML_TOKEN.sub(mark_string, text))
        changes = {int(marked[key]): value for key, value in expected.items() if prior[key] != value}

        def replace(match):
            if match.start() not in changes:
                return match[0]
            quote = match[2][0]
            return f"{match[1]}{quote}{changes[match.start()]}{quote}"

        text = TOML_TOKEN.sub(replace, text)
        if tomllib.loads(text) != expected:
            raise paths.incompatible(path, "could not preserve configuration during update")
    if text.encode() != path.read_bytes():
        paths.write_whole(path, text.encode(), mode=path.stat().st_mode & 0o777)


def update_model_pin(pins, model):
    if not isinstance(pins, dict) or "strict_model" not in pins:
        return False
    if pins.pop("strict_model"):
        if not isinstance(model, str) or not model.strip():
            raise ValueError("A pinned session needs a model.")
        pins["model_pin"] = model
    return True


def update_worktree_journal(path, source_store):
    if not path.exists():
        return
    document = paths.read_document(path)
    changed = False
    for row in paths.worktree_snapshots(path, document):
        if update_authority(row):
            changed = True
        for name, settings in paths.worktree_permissions(path, row):
            updated = update_authority(settings)
            updated |= update_session_settings(name, settings, source_store=source_store)
            if name == "pins":
                updated |= update_model_pin(settings, row.get("model"))
            if updated:
                if isinstance(row[name], str):
                    row[name] = json.dumps(settings)
                changed = True
    if changed:
        data = json.dumps(document, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
        paths.write_whole(path, data, mode=0o600)


def historical_text(kind, fields):
    """Freeze what the old transcript printed. Payloads stay private in the journal."""
    if kind == "started":
        scope = fields["scope"]
        label = {"user": "Global", "project": "Project", "builtin": "Built-in",
                 "inline": "Inline"}.get(scope, scope)
        return f"Python run · {fields['name']} · {label}"
    if kind == "step_started" and fields["kind"] != "branch":
        label = fields.get("label") or fields.get("child_session_id")
        return "  · " + fields["kind"].replace("_", " ") + (" · " + label if label else "")
    if kind == "step_completed" and fields.get("error"):
        return f"  ✗ {fields['kind']} · {fields['error']}"
    if kind == "restarted":
        return f"Restart {fields['generation']}"
    if kind == "stopping":
        return "Stop requested"
    if kind == "ended":
        text = f"{fields['outcome']} · {fields['elapsed_seconds']:g} s"
        if fields.get("error"):
            return text + "\n" + fields["error"]
        value = fields.get("result")
        if value is not None:
            text += "\n" + (value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2))
        return text
    return ""


def update_actor(value):
    if isinstance(value, dict) and value.get("kind") == "workscheme":
        value["kind"] = "agent"
        return True
    return False


def read_previous(line, *, first):
    # Normalize before actor validation, keeping byte offsets for verified
    # damage spans. The second pass below publishes only valid records.
    if isinstance(line, dict) and isinstance(entry := line.get("entry"), dict):
        fields = entry.get("fields")
        if isinstance(fields, dict):
            update_actor(fields.get("actor"))
    return timeline.read_record(line, first=first)


def update_log(path, data, source, source_store, sid):
    """Rewrite selected authority records only. Preserve repaired damage byte for byte."""
    if not source.records or source.invalid_offset is not None:
        raise paths.incompatible(path, "incomplete or damaged log")
    historical = False
    output = bytearray()
    gaps = {span.damage_offset: span.receipt_offset for span in source.spans}
    offset = 0
    for record in source.records:
        while True:
            if offset in gaps:
                output.extend(data[offset:gaps[offset]])
                offset = gaps[offset]
            end = data.index(b"\n", offset) + 1
            line = data[offset:end]
            offset = end
            if line.strip():
                break
            output.extend(line)
        if record.entry.get("actor") is not None:
            raw = json.loads(line)
            fields = raw["entry"]["fields"]
            if update_actor(fields["actor"]):
                actor = attribution.validate_actor(fields["actor"])
                fields["recorded_speaker"] = f"[Workscheme: {actor.label}]"
                line = json.dumps(raw, ensure_ascii=False).encode() + b"\n"
        if record.entry.type.startswith("workschemes/"):
            raw = json.loads(line)
            entry = raw["entry"]
            kind = entry["type"].partition("/")[2]
            fields = entry["fields"]
            if kind == "started":
                historical = True
                check_source_settings(path, fields.get("ceiling"))
            event = {"event": kind, "payload": fields, "text": historical_text(kind, fields)}
            if kind == "ended":
                event["outcome"] = fields["outcome"]
            entry["type"] = "sessions/history_end" if kind == "ended" else "sessions/history"
            entry["fields"] = event
            output.extend(json.dumps(raw, ensure_ascii=False).encode() + b"\n")
            continue
        if historical and entries.has(record.entry, "ask"):
            raw = json.loads(line)
            raw["entry"]["fields"]["turn_id"] = sid
            line = json.dumps(raw, ensure_ascii=False).encode() + b"\n"
        if (entries.has(record.entry, "tool_result") and record.entry.get("tool") == "read_skill"
                and record.entry.get("ran") and not record.entry.get("failed")):
            raw = json.loads(line)
            raw["entry"]["fields"]["keep_in_context"] = True
            line = json.dumps(raw, ensure_ascii=False).encode() + b"\n"
        elif entries.has(record.entry, "ask") and (record.entry.get("notes") or {}).get("offer"):
            raw = json.loads(line)
            notes = raw["entry"]["fields"]["notes"]
            if retired_grant(notes["offer"]):
                del notes["offer"]
                line = json.dumps(raw, ensure_ascii=False).encode() + b"\n"
            elif rename_grant(notes["offer"]):
                line = json.dumps(raw, ensure_ascii=False).encode() + b"\n"
        elif record is source.records[0] or timeline.is_switch(record):
            raw = json.loads(line)
            fields = raw["entry"].get("fields") or {}
            changed = update_authority(fields)
            for field in ("settings", "from", "to"):
                changed |= update_utilities(fields.get(field))
                changed |= update_tool_pins(fields.get(field))
            if record is source.records[0]:
                row = fields.get("row") or {}
                changed |= update_actor(row.get("commissioned_by"))
                for field in ("switch", "pins"):
                    changed |= update_session_settings(field, row.get(field), source_store=source_store)
                changed |= update_model_pin(row.get("pins"), fields.get("model") or row.get("model"))
                subagent = row.get("subagent")
                if isinstance(subagent, dict) and "start_from" in subagent:
                    subagent["context"] = "fork" if subagent.pop("start_from") == "fork" else "fresh"
                    if row.get("pins") is None:
                        row["pins"] = {}
                    row["pins"].setdefault("agent", {"owner": "agent:" + subagent["parent"], "contacts": []})
                    changed = True
                settings = fields.get("settings") or {}
                if "strict_model" in settings:
                    del settings["strict_model"]
                    changed = True
                paths.check_session_header(path, raw, timeline.LOG_FORMAT)
            if changed:
                line = json.dumps(raw, ensure_ascii=False).encode() + b"\n"
        output.extend(line)
    output.extend(data[offset:])
    return bytes(output)


def read_session(path, *, source_store=None, write=False):
    sid = path.stem if path.suffix == ".jsonl" else path.name[1:].removesuffix(".fork.tmp")
    data = path.read_bytes()
    if source_store is not None:
        # Store 13 predates the retirement of network="web" even though
        # its session logs already have the current envelope.
        data = update_log(path, data, timeline.read_prefix(data, sid, decode=read_previous), source_store, sid)
    prefix = timeline.read_prefix(data, sid)
    records = prefix.records
    if not records or prefix.invalid_offset is not None:
        raise paths.incompatible(path, "incomplete or damaged log")
    timeline.check_terminal_ids(records, after_seq=attribution.copied_through(records[0]))
    rebuild.check_modes(records)
    if write:
        paths.write_whole(path, data)
    return records


def tables(db):
    return {name for name, in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
            if not name.startswith("sqlite_")}


def columns(db, name):
    return [row[1] for row in db.execute(f'PRAGMA table_info("{name}")')]


def check_integrity(db, path):
    if (db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
            or db.execute("PRAGMA foreign_key_check").fetchone()):
        raise paths.incompatible(path, "database integrity check failed")


def update_receipt(message, reply):
    """Upgrade response snapshots in place. Never look up later session state."""
    if not isinstance(reply, dict):
        return False
    if message == "session/set":
        changed = False
        for field in ("set", "effective_pins"):
            changed |= update_authority(reply.get(field))
            changed |= update_utilities(reply.get(field))
            changed |= update_tool_pins(reply.get(field))
        return changed
    if message == "session/fork" and isinstance(row := reply.get("session"), dict):
        changed = update_authority(row)
        if "pinned" not in row or not row.get("sort_order"):
            row.setdefault("pinned", False)
            row.setdefault("sort_order", None)
            row["sort_order"] = replies.session_order(row)
            changed = True
        return changed
    return False


def copy_rows(source, target):
    # Let current DDL own every constraint. Carry database-only state (including
    # receipts, pending work, pins and the arrival high-water mark) across by name.
    with paths.readonly_database(source) as old, closing(sqlite3.connect(target)) as new, new:
        check_integrity(old, source)
        source_store, = old.execute("PRAGMA user_version").fetchone()
        names = tables(old)
        if "workscheme_runs" in names:
            active = old.execute(
                "SELECT session FROM workscheme_runs "
                "WHERE status NOT IN ('completed','failed','stopped') LIMIT 1"
            ).fetchone()
            if active:
                raise paths.incompatible(
                    source, f"stop orchestration {active[0]} with the previous version before updating",
                )
            names.difference_update(("workscheme_runs", "workscheme_children"))
        if "rounds" in names:
            active = old.execute(
                "SELECT id FROM rounds WHERE state NOT IN ('done','stuck','stopped') LIMIT 1"
            ).fetchone()
            if active:
                raise paths.incompatible(
                    source, f"stop rounds run {active[0]} with the previous version before updating",
                )
            names.remove("rounds")
        if not names <= tables(new) or "sessions" not in names:
            raise paths.incompatible(source, "unexpected database tables")
        for name in sorted(names):
            fields = columns(new, name)
            previous = set(columns(old, name))
            current = set(fields)
            older_subagents = name == "subagents" and "start_from" in previous
            if older_subagents:
                previous.remove("start_from")
                previous.add("context")
            if name == "session_worktrees" and "additional" not in previous:
                fields.remove("additional")
                current.remove("additional")
            if name == "sessions" and previous.isdisjoint({"pinned", "sort_order"}):
                fields = [field for field in fields if field not in ("pinned", "sort_order")]
                current = set(fields)
            if previous not in (current, current | RETIRED_COLUMNS.get(name, set())):
                raise paths.incompatible(source, f"unexpected {name} columns")
            projection = ", ".join(f'"{field}"' for field in fields)
            values = ", ".join("?" for field in fields)
            source_fields = projection
            if older_subagents:
                source_fields = projection.replace(
                    '"context"', "CASE start_from WHEN 'handoff' THEN 'fresh' ELSE start_from END",
                )
            new.executemany(f'INSERT INTO "{name}" ({projection}) VALUES ({values})',
                            old.execute(f'SELECT {source_fields} FROM "{name}"'))
        for table, field in (("boards", "owner"), ("board_members", "member"),
                             ("board_posts", "author"), ("agent_cursors", "observer")):
            if table in names:
                new.execute(f"UPDATE {table} SET {field}='agent:' || substr({field}, 12) "
                            f"WHERE {field} GLOB 'workscheme:*'")
        new.execute("UPDATE sessions SET commissioned_by=json_set(commissioned_by, '$.kind', 'agent') "
                    "WHERE json_extract(commissioned_by, '$.kind')='workscheme'")
        if "subagents" in names:
            new.execute(
                "UPDATE sessions SET pins = json_insert(coalesce(pins, '{}'), '$.agent', "
                "json_object('owner', 'agent:' || subagents.parent, 'contacts', json_array())) "
                "FROM subagents WHERE sessions.id = subagents.session"
            )
        new.execute("UPDATE sessions SET network = 'on' WHERE network = 'web'")
        new.execute("UPDATE sessions SET mode = 'workspace' WHERE mode = 'ask'")
        for table, fields in paths.PERMISSION_COLUMNS.items():
            if table not in names:
                continue
            for field in fields:
                for rowid, encoded in new.execute(
                    f'SELECT rowid, {field} FROM {table} WHERE {field} IS NOT NULL'
                ):
                    values = json.loads(encoded)
                    changed = update_authority(values)
                    changed |= update_session_settings(field, values, source_store=source_store)
                    if field in ("pins", "turn_pins") and isinstance(values, dict) and "strict_model" in values:
                        query = ("SELECT model FROM sessions WHERE rowid=?" if table == "sessions" else
                                 "SELECT model FROM sessions WHERE id=(SELECT session FROM asks WHERE rowid=?)")
                        model, = new.execute(query, (rowid,)).fetchone()
                        changed |= update_model_pin(values, model)
                    if changed:
                        new.execute(
                            f'UPDATE {table} SET {field} = ? WHERE rowid = ?',
                            (json.dumps(values), rowid),
                        )
        if "inbox" in names:
            for arrival, encoded in new.execute(
                "SELECT arrival, payload FROM inbox"
            ):
                payload = paths.decode_settings(source, encoded)
                changed = False
                overrides = payload.get("continuation_overrides") or {}
                updates = overrides.get("policy_updates")
                changed |= update_utilities(overrides.get("fields"))
                changed |= update_session_settings("pins", updates, source_store=source_store)
                if isinstance(updates, dict) and "strict_model" in updates:
                    model = (overrides.get("fields") or {}).get("model")
                    if not model:
                        model, = new.execute(
                            "SELECT model FROM sessions WHERE id=(SELECT session FROM inbox WHERE arrival=?)",
                            (arrival,),
                        ).fetchone()
                    changed |= update_model_pin(updates, model)
                for authority in paths.inbox_authority(payload):
                    changed |= update_authority(authority)
                if changed:
                    new.execute("UPDATE inbox SET payload = ? WHERE arrival = ?",
                                (json.dumps(payload), arrival))
        if "message_replies" in names:
            for rowid, message, encoded in new.execute(
                "SELECT rowid, message, reply FROM message_replies WHERE reply IS NOT NULL"
            ):
                reply = json.loads(encoded)
                if update_receipt(message, reply):
                    new.execute("UPDATE message_replies SET reply=? WHERE rowid=?", (json.dumps(reply), rowid))
        new.execute("DELETE FROM sqlite_sequence")
        new.executemany("INSERT INTO sqlite_sequence SELECT ?, ?", old.execute(
            "SELECT name, seq FROM sqlite_sequence"))
        check_integrity(new, target)


def rebuild_state(top, staged):
    source = top / "state" / "state.sqlite"
    target = staged / "state" / "state.sqlite"
    if not source.exists() and not target.parent.exists():
        return
    services = assembly.services(lambda: settings.DEFAULTS)
    schemas = [service.schema for service in services if service.schema]
    with closing(store.Store(target, schemas)):
        pass
    if source.exists():
        copy_rows(source, target)
    with closing(store.Store(target, schemas)) as current:
        known = current.session_ids()
        for path in paths.session_files(staged):
            if path.suffix != ".jsonl":
                continue
            records = read_session(path)
            sid = path.stem
            if sid not in known:
                row = rebuild.adopted_row(sid, records, title)
                if not row:
                    raise paths.incompatible(path, "missing session header")
                current.add_session(sid, row)
            rows = rebuild.kernel_rows(records)
            saved, = current.query("SELECT log_seq, end_seq FROM sessions WHERE id = ?", sid)
            if saved["log_seq"] > rows.log_seq:
                raise paths.incompatible(path, "log trails committed state")
            # Only the running server can project ahead-of-SQLite records:
            # advancing log_seq also commits component writes and turn receipts.
            if saved["end_seq"] != rows.end_seq:
                current.write(lambda db: db.execute(
                    "UPDATE sessions SET end_seq = ? WHERE id = ?", (rows.end_seq, sid),
                ))
        logs = {path.stem: path for path in paths.session_files(staged) if path.suffix == ".jsonl"}
        for service in services:
            service.check_update(current, lambda sid: read_session(logs[sid]) if sid in logs else ())


def verify(top, *, live_custody_dir=None):
    if not paths.check_home(top):
        raise paths.incompatible(top, "missing format.json")
    read_projects_state(paths.projects_file(top), strict=True)
    folder = paths.live_custody(top)
    if folder.exists() or folder.is_symlink():
        custody.CustodyStore(folder, live_custody_dir=live_custody_dir or folder)._snapshot(secrets=True)
    database = top / "state" / "state.sqlite"
    sessions = {}
    if database.exists():
        with paths.readonly_database(database) as db:
            check_integrity(db, database)
            sessions = dict(db.execute("SELECT id, log_seq FROM sessions"))
    for path in paths.session_files(top):
        records = read_session(path)
        if path.suffix == ".jsonl" and sessions.pop(path.stem, 0) > records[-1].seq:
            raise paths.incompatible(path, "log trails committed state")
    for sid, sequence in sessions.items():
        if sequence and not (top / "state" / "sessions" / f".{sid}.fork.tmp").is_file():
            raise paths.incompatible(database, "committed session log is missing")


def run_doctor(staged, live_custody_dir):
    env = {**os.environ, paths.HOME_ENV: str(staged), LIVE_CUSTODY_ENV: str(live_custody_dir)}
    env.pop(paths.CUSTODY_DIR_ENV, None)
    subprocess.run([*paths.own_python(), str(ROOT / "home_update.py"),
                    "verify", str(staged)], env=env, check=True)


def destinations(top):
    directory = paths.live_custody(top)
    if directory != top / "custody":
        if (directory.is_relative_to(top) or top.is_relative_to(directory)
                or (top / "custody").exists()):
            raise paths.incompatible(directory, "overlapping custody directories")
    return {"state": top / "state", "projects.json": paths.projects_file(top),
            "custody": directory, "config.toml": top / "config.toml",
            "permissions.toml": top / "permissions.toml",
            "format.json": paths.format_file(top)}


def needs_config_update(top):
    config = top / "config.toml"
    if not config.is_file():
        return False
    paths.check_config(top, validate=check_source_settings)
    values = tomllib.loads(config.read_text(encoding="utf-8"))
    return (values.get("network") == "web" or values.get("mode") == "ask"
            or bool(paths.retired_door_fields(values))
            or any(values.get(key) == paths.RETIRED_UTILITY_DEFAULT for key in paths.UTILITY_FIELDS)
            or any(old in values for old, _ in settings.COMMAND_RENAMES))


def check_source(top, targets, source_store):
    paths.check_config(top, validate=check_source_settings)
    for path in targets.values():
        if path.is_symlink():
            raise paths.incompatible(path, "linked update target")
        if path.is_dir() and any(item.is_symlink() for item in path.rglob("*")):
            raise paths.incompatible(path, "linked content inside update target")
    for path in (top / "store.db", targets["state"] / "store.db"):
        if path.exists():
            raise paths.incompatible(path, "unexpected database location")
    db = targets["state"] / "state.sqlite"
    paths.check_database(db, source_store, validate=check_source_settings)
    paths.check_worktree_journal(
        targets["state"] / "worktrees-journal.json", validate=check_source_settings,
    )
    credentials = targets["custody"] / custody.REGISTRY
    if credentials.exists():
        version = paths.read_document(credentials).get("file_format")
        if type(version) is not int or version != custody.FILE_FORMAT:
            raise paths.incompatible(credentials, "unexpected credential format")
    project = targets["projects.json"]
    if project.exists():
        # Validate project rows on the staged copy after adding their order.
        version = paths.read_document(project).get("file_format")
        if type(version) is not int or version != 1:
            raise paths.incompatible(project, "unexpected projects format")
    logs = list(paths.session_files(top))
    for path in logs:
        read_session(path, source_store=source_store)
    if not paths.format_file(top).exists() and not (
        db.exists() or credentials.exists() or logs or project.exists()
        or needs_config_update(top) or paths.has_saved_permissions(top)
    ):
        raise paths.incompatible(top, "no supported home state found")


def stage_home(top, staged, targets, source_store):
    def omit_database(folder, names):
        if Path(folder) == targets["state"]:
            return {"state.sqlite", "state.sqlite-shm", "state.sqlite-wal"}
        return set()

    for name, path in targets.items():
        if path.is_dir():
            paths.copy_tree(path, staged / name, ignore=omit_database)
        elif path.exists():
            paths.write_whole(staged / name, path.read_bytes(), mode=path.stat().st_mode & 0o777)
    update_config(staged / "config.toml")
    update_worktree_journal(staged / "state" / "worktrees-journal.json", source_store)
    update_permissions(staged / "permissions.toml")
    update_projects(staged / "projects.json")
    for path in paths.session_files(staged):
        read_session(path, source_store=source_store, write=True)
    folder = staged / "custody"
    registry = folder / custody.REGISTRY
    original = staged / ".original-custody"
    if not registry.exists():
        # Publish a first registry only under the shared writer lock.
        original.mkdir(mode=0o700)
        folder.mkdir(mode=0o700, exist_ok=True)
        credentials = custody.CustodyStore(folder, live_custody_dir=targets["custody"])
        initial = custody.empty_registry(credentials.storage_backend())
        paths.write_whole(registry, custody._encode(initial), mode=0o600)
    # A shared store already at the current version is verified but never republished.
    paths.stamp_home(staged)
    rebuild_state(top, staged)
    run_doctor(staged, targets["custody"])


CREDENTIAL_FILES = (*custody.SECRET_FILES.values(), custody.REGISTRY)


def custody_update_lock(live, original):
    # Even a first login may already have sent its request. The provider
    # record is durable before the exchange learns its registration ID.
    if not (original / custody.REGISTRY).exists():
        return custody.CustodyStore(live).update_lock((), initializing=True)
    registry = paths.read_document(original / custody.REGISTRY)
    registrations = {row["portable_identity"]["registration_id"]
                     for row in registry["entries"].values() if row["kind"] == "oauth"}
    registrations.update(oauth.unbound_lock_id_for(provider) for provider in registry["providers"])
    return custody.CustodyStore(live).update_lock(registrations)


def check_unchanged_credentials(original, live):
    for name in CREDENTIAL_FILES:
        saved = original / name
        current = live / name
        if saved.exists() != current.exists() or (saved.exists() and saved.read_bytes() != current.read_bytes()):
            raise paths.incompatible(live, "credentials changed during update, retry")


def sync_swap(top, staged, backup, targets):
    for folder in {top, staged, backup, targets["custody"].parent}:
        if folder.exists():
            paths.sync_folder(folder, required=True)


def restore(top, staged, backup, targets, *, recovering=False):
    if not recovering and (staged / ".new-custody").exists():
        live = targets["custody"]
        (live / custody.REGISTRY).unlink(missing_ok=True)
        paths.sync_folder(live, required=True)
    for name, path in reversed(targets.items()):
        if name == "custody":
            continue
        original = backup / name
        if original.exists() or name == "format.json":
            if path.exists() and not (staged / name).exists():
                paths.promote_file(path, staged / name)
            if original.exists():
                paths.promote_file(original, path)
    sync_swap(top, staged, backup, targets)
    (staged / "swap.json").unlink(missing_ok=True)
    backup.rmdir()


def publish(top, staged, targets):
    stamp = datetime.now().astimezone().strftime("%Y%m%dT%H%M%S.%f%z")
    backup = top / f".backup-{stamp}"
    backup.mkdir(mode=0o700)
    marker = staged / "swap.json"
    try:
        paths.write_whole(marker, json.dumps({"backup": backup.name,
                                              "custody": str(targets["custody"])}), mode=0o600)
        sync_swap(top, staged, backup, targets)
        for name, path in targets.items():
            if name != "custody" and (staged / name).exists():
                if path.exists():
                    paths.promote_file(path, backup / name)
                paths.promote_file(staged / name, path)
        original = staged / ".original-custody"
        if original.exists():
            # Mark the start of the last step even if there was no registry
            # to back up. A crash before this point must undo the home swap.
            paths.promote_file(original, staged / ".new-custody")
            registry = staged / "custody" / custody.REGISTRY
            paths.write_whole_inside(targets["custody"], custody.REGISTRY, registry.read_bytes(), mode=0o600)
        sync_swap(top, staged, backup, targets)
    except BaseException:
        restore(top, staged, backup, targets)
        raise
    # All destinations are durable. Failure retiring the intent can leave a
    # recoverable marker or a complete new home, never an unjournaled rollback.
    marker.unlink()
    paths.sync_folder(staged, required=True)
    return backup


def tracked_stage(top):
    intent = top / STAGING
    if not intent.exists():
        return None
    data = paths.read_document(intent)
    name = data.get("directory")
    if not isinstance(name, str) or not re.fullmatch(r"\.update-staging-[A-Za-z0-9_-]+", name):
        raise paths.incompatible(intent, "invalid update staging name")
    staged = top / name
    if staged.is_symlink() or staged.is_junction():
        raise paths.incompatible(intent, "redirected update staging folder")
    if staged.exists():
        info = staged.stat()
        if not staged.is_dir() or [info.st_dev, info.st_ino] != data.get("identity"):
            raise paths.incompatible(intent, "replaced update staging folder")
        return staged
    intent.unlink()
    return None


def reclaim_stage(top):
    staged = tracked_stage(top)
    if staged and not (staged / "swap.json").exists():
        shutil.rmtree(staged)
        (top / STAGING).unlink()
        paths.sync_folder(top, required=True)


def recover(top, targets):
    staged = tracked_stage(top)
    for marker in top.glob(".update-staging-*/swap.json"):
        if marker.parent != staged:
            raise paths.incompatible(marker, "cannot identify interrupted update")
        data = paths.read_document(marker)
        name = data["backup"]
        if (not name.startswith(".backup-") or Path(name).name != name
                or data["custody"] != str(targets["custody"])
                or marker.parent.is_symlink() or (top / name).is_symlink()
                or not (top / name).is_dir()):
            raise paths.incompatible(marker, "cannot identify interrupted update")
        backup = top / name
        original = marker.parent / ".new-custody"
        live = targets["custody"]
        with custody_update_lock(live, original) if original.exists() else nullcontext():
            registry = live / custody.REGISTRY
            if (original.exists() and registry.exists()
                    and paths.read_document(registry)["file_format"] == custody.FILE_FORMAT):
                # The final registry commit survived. Another home may already
                # have saved newer credentials under this same lock.
                marker.unlink()
                reclaim_stage(top)
                return backup
            restore(top, marker.parent, backup, targets, recovering=True)
    reclaim_stage(top)
    return None


def update(top):
    with home_lock.acquire_maintenance_lock(paths.Paths(top)):
        return update_locked(top)


def update_locked(top):
    """The offline command or detached coordinator owns exclusive admission."""
    targets = destinations(top)
    recovered = recover(top, targets)
    marker = paths.format_file(top)
    stamped = marker.exists() or marker.is_symlink()
    source_store = PREVIOUS_STORES[0]
    if stamped:
        previous = [{**paths.home_formats(), "store_format": version}
                    for version in PREVIOUS_STORES]
        found = paths.read_document(marker)
        repair_config = found == paths.home_formats() and needs_config_update(top)
        if (not repair_config and found not in previous) or any(type(value) is not int for value in found.values()):
            verify(top)
            return recovered
        source_store = found["store_format"]
    if not stamped and paths.virgin_home(top) and not needs_config_update(top):
        paths.prepare_home(top)
        return None
    check_source(top, targets, source_store)
    staged = Path(tempfile.mkdtemp(prefix=".update-staging-", dir=top))
    # Persist ownership before any private data enters the scratch copy.
    info = staged.stat()
    paths.write_whole(top / STAGING, json.dumps({
        "directory": staged.name, "identity": [info.st_dev, info.st_ino],
    }), mode=0o600)
    paths.sync_folder(top, required=True)
    try:
        stage_home(top, staged, targets, source_store)
        original = staged / ".original-custody"
        if not original.exists():
            original = staged / "custody"
        live = targets["custody"]
        with custody_update_lock(live, original):
            check_unchanged_credentials(original, live)
            return publish(top, staged, targets)
    finally:
        reclaim_stage(top)


def main(action, path):
    top = Path(path).expanduser().resolve()
    os.environ[paths.HOME_ENV] = str(top)
    try:
        if action == "verify":
            verify(top, live_custody_dir=os.environ.get(LIVE_CUSTODY_ENV))
            print(f"Verified {top}")
        elif action == "update":
            backup = update(top)
            print(f"Updated {top}. Backup in {backup}" if backup else f"Current home at {top}")
        else:
            return 2
    except (ValueError, TypeError, KeyError, AttributeError, OSError, RuntimeError,
            sqlite3.Error, custody.CustodyError, subprocess.CalledProcessError) as error:
        print(f"ZERO could not {action} {top}. {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
