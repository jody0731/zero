"""Where and when the agent is, so it doesn't spend steps finding out."""

import operating_system
from datetime import datetime

from core import attribution, entries, replay, tools
from core.hooks import Hook
from paths import changelog_version

from components.prompt.prompts import PROMPTS, bullets, command_access, environment, environment_fields, means_facts

ZERO_VERSION = changelog_version()


def means_lines(context=None):
    """What each means of carrying out a task is for, a line a means, as the
    tools a session offers say it in their `prompt` metadata, in the order
    registered: only the means the session has."""
    context = context or {}
    lines = []
    for _, meta in tools.tools_with_metadata("prompt", context):
        line = meta.get("means")
        if line is None:
            continue
        if callable(line):
            line = line(context)
        if line:
            lines.append(line)
    return lines


class Means(Hook):
    def __init__(self, limits):
        self.limits = limits

    def system_prompt(self, session):
        return means_facts(means_lines(session.tool_context), self.limits["time_or_tokens"])


class Environment(Hook):
    def __init__(self, sandbox, mode=None, network=None):
        self.sandbox = sandbox
        self.mode = mode
        self.network = network

    def _access(self):
        box = self.sandbox
        if not box.sandboxed:
            return PROMPTS.text("full_access")
        paths = getattr(box, "writable_paths", None)
        if getattr(box, "no_changes", False):
            line = PROMPTS.text("confined")
            if getattr(box, "file_tools_can_write", False) and paths != ():
                allowed = "the workspace" if paths is None else ", ".join(map(str, paths))
                if allowed:
                    line += " " + PROMPTS.text("writable", paths=allowed)
            return command_access(line)
        if getattr(box, "read_only", False) or paths == ():
            line = PROMPTS.text("read_only")
        elif paths:
            line = PROMPTS.text("narrowed", paths=", ".join(map(str, paths)))
        else:
            line = PROMPTS.text("workspace_access")
        if getattr(box, "host_access", False):
            return line + " " + PROMPTS.text("host_reads")
        return command_access(line)

    def _fields(self, session):
        box = self.sandbox
        context = session.tool_context
        evidence_only = context.get("allowed_tools") == frozenset()
        host = operating_system.probe()
        fields = environment_fields(
            host.os_name, context.get("shell", host.shell), box.workspace,
            self.mode() if self.mode and not evidence_only else session.settings["mode"],
            None if evidence_only else self._access(),
            self.network() if self.network and not evidence_only else context.get("network", "on"),
            datetime.now().astimezone().date().isoformat(), ZERO_VERSION,
            box.private_tmp() if box.sandboxed and hasattr(box, "private_tmp") else None,
        )
        if not evidence_only:
            if not host.sandbox.blocks_network:
                fields["network"] += " " + PROMPTS.text("offline_unavailable")
            elif host.sandbox.offline_host_problem:
                fields["network"] += " " + PROMPTS.text("offline_confined_only")
        fields.update(context.get("environment_facts", {}))
        return fields

    def system_prompt(self, session):
        fields = self._fields(session)
        session.tool_context["environment"] = fields
        return environment(fields)

    def switched(self, session, changes):
        fields = self._fields(session)
        return "\n".join(
            f"- {name}: {old} → {fields.get(name, new)}" for name, (old, new) in changes.items()
        )

    def turn_start(self, turn):
        session = turn.session
        records = session.log.branch()
        head = records[0] if records else None
        fork = head.entry.get("forked_from") if head is not None else None
        if fork and not any(record.seq > attribution.copied_through(head)
                            and entries.has(record.entry, "fork") for record in records):
            went = fork.get("went_on")
            readers = tools.tools_with_trait("reads_records", session.tool_context)
            text = PROMPTS.notice(
                "fork", kind="subagent fork" if fork.get("started_by") == "zero" else "fork",
                session=fork["session"], when=replay.when(fork["time"]),
                title="" if went else f' ("{fork["title"]}")',
                reader=f" You can read them with {readers[0][0]}." if readers else "",
                later=(" Later work in the parent may have changed shared files."
                       + went.get("effects", "")) if went else "",
            )
            session.write("note", kind="forked", text=text)
        current = self._fields(session)
        previous = reported_environment(session.entries, records, current)
        changed = {k: v for k, v in current.items() if previous.get(k) != v}
        if "$TMPDIR" in previous and "$TMPDIR" not in current:
            changed["$TMPDIR"] = "unset"
        if changed:
            session.write("note", kind="environment", environment=current,
                          text=PROMPTS.notice("environment_delta", lines=bullets(changed)))


def reported_environment(history, records, current):
    """A rebuilt opening precedes retained notices on the wire, even when logged later."""
    switches = {}
    for node in reversed(history):
        if entries.has(node, "note") and node.get("environment"):
            return {**node.get("environment"), **switches}
        if entries.has(node, "switch"):
            for key, value in (node.get("to") or {}).items():
                if key in current and key not in switches:
                    # Switches record the setting itself, without the displayed explanation.
                    if key in ("mode", "network") and value == current[key].partition(" — ")[0]:
                        value = current[key]
                    switches[key] = value
    opening = replay.system_now(records)
    snapshot = opening.entry.get("environment") if opening else None
    return {**(snapshot or {}), **switches}
