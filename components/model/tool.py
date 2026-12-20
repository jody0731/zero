"""Inspect a session route or replace it between two model requests."""

import json

from components.model import MODALITIES, UTILITY_SETTING_NAMES, features, servers
from components.model.apis import select_utility_service
from components.model.prompts import PROMPTS
from core import attribution
from core.tools import tool
from settings import is_effort


def describe(session, pins):
    active = session.model
    server = active.server
    levels = features.effort_capability(
        active.name, server, tools=True, connection=server.connection_key(active.client),
    )
    utilities = {}
    for setting in UTILITY_SETTING_NAMES:
        kind = setting.removesuffix("_service")
        service = None
        if kind != "search" or session.settings.get("network") != "off":
            try:
                service, _ = select_utility_service(
                    servers.utility_services(kind, refresh=False), server.name,
                    session.settings.get(setting),
                )
            except servers.ModelServerError:
                pass
        utilities[kind] = service.name if service else None
    caps = active.capabilities
    return {
        "server": server.name, "model": active.name, "model_id": active.served_name,
        "context_window": server.context_window, "max_output_tokens": server.max_output_tokens,
        "input_modalities": [kind for kind in MODALITIES if caps.supports_input(kind)],
        "effort": active.effort or "default", "supported_efforts": levels["values"],
        "effort_support": levels["status"], "thinking_toggle": levels["thinking_toggle"],
        "model_pinned": bool(pins.get("model_pin")), "effort_pinned": bool(pins.get("effort_pin")),
        "utilities": utilities,
    }


def switch(session, build, prepare, model, effort):
    """Prepare the client before committing under the server's session lock."""
    if session.model is not session.main_model:
        raise ValueError("A fallback is serving this turn. The primary route resumes next turn.")
    previous = session.primary_name
    target = previous if model is None else model.strip()
    if not target or effort is not None and not is_effort(effort):
        raise ValueError("Give a model name or a single effort value.")
    current = session.model.effort or "default"
    pins = build.options
    if target != previous and pins.get("model_pin"):
        raise ValueError(f"The model is pinned to {previous}.")
    if effort and effort != current and pins.get("effort_pin"):
        raise ValueError(f"The effort is pinned to {current}.")
    if target == previous and (effort is None or effort == current):
        return
    client = pins.get("client")
    route = (session.model.server, session.model.served_name) if target == previous else (
        servers.resolve(target, check_endpoint=client is None)
    )
    if target != previous and effort is None and not pins.get("effort_pin"):
        if features.effort_support(target, route[0], current, tools=True) is False:
            effort = "default"
    effort = effort or current
    servers.check_selection(target, route[0], effort, client=client)
    next_build = prepare(target, route, effort)
    before = {"model": previous, "thinking_effort": current}
    changes = {k: v for k, v in dict(model=target, thinking_effort=effort).items() if before[k] != v}
    actor = attribution.Actor("agent", pins.get("session_id") or session.log.path.stem, "Z.E.R.O.")

    def record():
        session.write("switch", actor=actor.to_dict(), settings=next_build.settings, **{
            "from": {k: before[k] for k in changes}, "to": changes,
        })
        session.log.sync()

    commit = session.tool_context.get("commit_route")
    if commit:
        commit(previous, changes, record)
    else:
        record()
    build.model, build.server, build.resolved = target, route[0], route
    build.state.update(next_build.state)
    session.settings = session.fresh_settings = build.settings = next_build.settings
    session.tool_context.setdefault("explicit_settings", {}).update(changes)
    session.primary_name = target
    session.model = session.main_model = build.state["llm"]
    session.fallback = build.state["fallback"]
    if target != previous:
        session.rebuild_system("model")


@tool(
    PROMPTS, injected=("active_route",),
    read_only=lambda args: not args,
    summary=lambda args: "active model" if not args else "set " + ", ".join(
        f"{key} {value}" for key, value in args.items()
    ),
    metadata={"permissions": {"needs_permission": lambda args: False}},
)
def model(model: str = None, effort: str = None, active_route=None):
    if not active_route:
        raise ValueError("This session has no active model.")
    return json.dumps(active_route(model, effort), ensure_ascii=False)


TOOLS = (model,)
