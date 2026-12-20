"""Park credential setup and bind approvals to the configured recipient."""

import paths
from core import tools
from core.hooks import Deny, Hook, Question
from components.mcp_servers import listed as mcp_listed
from components.model import connect, servers
from components.credentials.store import (
    connection_binding, expected_entry, oauth_delete_refusal,
)
from components.credentials.prompts import PROMPTS
from components.credentials.tool import NAME
from custody import CustodyError, STORAGE_LABELS, storage_notice_for


class CredentialInput(Hook):
    def __init__(self, store, on_change):
        self.store = store
        self.on_change = on_change

    def system_prompt(self, session):
        if (session.tool_context.get("credentials") is None
                or not tools.allowed_in_context(tools.entry_of(NAME), session.tool_context)):
            return None
        try:
            summary = self.store.summary()
        except CustodyError as error:
            return f"\n{error}\n\n"
        count = summary["count"]
        storage_label = STORAGE_LABELS[summary["storage_backend"]]
        if pending_disconnects := summary["pending_disconnects"]:
            storage_label += f"; {pending_disconnects} disconnect pending remote confirmation"
        return "\n" + PROMPTS.text("credentials_summary", count=count, storage=storage_label) + "\n\n"

    def approve(self, call):
        if call.name != NAME:
            return None
        action = call.args["action"]
        try:
            if action == "delete":
                self._bind_deletion(call)
            elif action in ("add", "update"):
                return self._masked_form(call, action)
        except (CustodyError, servers.ModelServerError) as error:
            return Deny(str(error))

    def _bind_deletion(self, call):
        ref_id = call.args["ref_id"]
        row = self.store.entries().get(ref_id)
        if row is None:
            raise CustodyError(f"Credential {ref_id} is not saved.")
        if row["kind"] == "oauth":
            raise CustodyError(oauth_delete_refusal(row))
        call.notes["credential_delete"] = {"ref_id": ref_id, **expected_entry(row)}
        if rule := call.notes.get("rule"):
            where = f" at {row['url']}" if row["url"] else ""
            rule["about"] = f"Delete {row['label']} ({ref_id}), for {row['target']}{where}."

    def _masked_form(self, call, action):
        labels = call.args["labels"]
        guard = (
            paths.changing(paths.mcp_servers_file())
            if labels.get("owner") == "mcp"
            else connect.changing_models()
        )
        with guard:
            owner, name, url = connection_binding(labels)
            bound_labels = {**labels, "url": url} if owner == "mcp" else labels
            mcp_entry = (
                mcp_listed.read(paths.mcp_servers_file()).named(name)
                if owner == "mcp"
                else None
            )
            with self.store.changing() as change:
                previous = change.check(action, bound_labels)
                backend = change.prepare()
        call.notes["private_input"] = {
            "action": action, "ref_id": bound_labels["ref_id"], "target": name,
            "canonical_endpoint_url": url, **expected_entry(previous),
            "allowed_parts": bound_labels["parts"], "labels": bound_labels,
        }
        form = call.args["input_form"]
        fields = {field["part"]: field["label"] + "\n" + field["instructions"]
                  for field in form["fields"]}
        question = Question(form["instructions"], fields, kind="secret",
                            storage_notice=storage_notice_for(backend))
        if owner == "mcp":
            if mcp_entry is not None and not mcp_entry.url:
                boundary = "read-only sandbox" if mcp_entry.sandboxed else "outside sandbox"
                question.about = f"MCP server {name} ({mcp_entry.where()}, {boundary})"
            else:
                question.about = f"MCP server {name} at {url}"
        else:
            question.about = f"Model server {name} at {url}"
        return question

    def after_tool(self, call):
        if call.name == NAME and call.notes.get("credential_deleted"):
            ref_id = call.args["ref_id"]
            if ref_id.startswith("mcp:"):
                self.on_change(ref_id.removeprefix("mcp:"), owner="mcp")
            else:
                self.on_change(ref_id.removeprefix("model:"))
