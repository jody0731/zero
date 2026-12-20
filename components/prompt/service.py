"""One human-only Studio for server clients. No model calls or new turns."""

import json
from pathlib import Path

import paths
from core import attribution, entries, prompts
from components.prompt import studio
from server.services import Refused, Service


class PromptService(Service):
    name = "system_prompts"
    principal_messages = tuple(f"prompts/{action}" for action in (
        "list", "show", "validate", "set", "reset", "render",
    ))

    def messages(self):
        return dict.fromkeys(self.principal_messages, self.handle)

    def handle(self, request, principal):
        if (not attribution.is_user_actor(principal.actor)
                or principal.max_mode is not None or principal.max_network is not None):
            raise Refused("System Prompts requires a local human client.")
        action = request["message"].split("/")[1]
        sid = request.get("session")
        row = self.runtime.store.session(sid) if sid else None
        if sid and not row:
            raise Refused("Choose an existing session.")
        try:
            workspace = Path(row["workspace"] if row else request.get("workspace") or paths.default_workspace())
            if not workspace.is_absolute():
                raise ValueError("Choose an absolute workspace.")
            if action == "list":
                return {"ok": True, "blocks": studio.listing(workspace)}
            if action == "render":
                return {"ok": True, "preview": self.render(row, workspace, request)}
            item = studio.inspect_or_change(workspace, action, request["prompt"],
                                            text=request.get("text"), revision=request.get("revision"))
            if action in ("set", "reset"):
                return {"ok": True}
            return {"ok": True, "item": item}
        except (KeyError, TypeError, ValueError, OSError, RuntimeError) as error:
            if action == "validate":
                return {"ok": True, "item": {"problem": str(error)}}
            raise Refused(str(error)) from None

    def render(self, row, workspace, request):
        if not workspace.is_dir():
            raise ValueError("Choose an existing workspace.")
        runtime = self.runtime
        if row is None:
            model = request.get("model") or runtime.model
            if not model:
                raise Refused("Choose a model to preview its opening.")
            row = {"id": "prompt-preview", "model": model, "workspace": str(workspace),
                   "mode": request.get("mode") or runtime.mode, "source": "user",
                   "network": request.get("network") or runtime.network}
        with prompts.using(prompts.snapshot()):
            session = runtime.preview_session(row)
            refresh = session.needs_opening(session.log.branch())
            text = session.system_text() if refresh else session.opening_text
            schemas = session.tool_schemas()
            model = session.model
            opening = entries.root("system_prompt", "system", text=text)
            wire = model.api.request(model.served_name, [opening], tools=schemas,
                                     capabilities=model.capabilities, **model.request_options(encrypted=True))
            tools = wire.get("tools", [])
            text = wire.get("instructions") or wire.get("system_instruction") or text
            # Local estimate, deliberately independent of provider token-count endpoints.
            def estimate(value):
                return (len(value.encode("utf-8")) + 3) // 4

            return {
                "model": model.name, "api": model.api.NAME, "workspace": str(workspace),
                "system": text, "tools": tools, "system_tokens": estimate(text),
                "tool_tokens": estimate(json.dumps(tools, ensure_ascii=False)) if tools else 0,
                "count_method": "estimated at four UTF-8 bytes per token",
            }
