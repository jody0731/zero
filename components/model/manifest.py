"""Model component manifest: servers, retries, entries, and ModelService."""

from dataclasses import replace

from core import entries
from core.components import ComponentManifest
from core.llm import read_replies_with
from components.model import SETTINGS, features
from components.model import servers as model_servers
from components.model.entries import ENTRY_SPECS, reply_from_stream
from components.model.retry import ModelRetry
from components.model import tool
from components.model.servers import (
    Model, ModelServerError, fallback_route, resolve,
)
from components.model.service import ModelService


def register():
    """Install the model component's stream-to-entry reader."""
    read_replies_with(reply_from_stream)


def _prepare_session(build):
    read_replies_with(reply_from_stream)
    session_id = build.options.get("session_id") or (
        build.log.path.stem if getattr(build.log, "path", None) else None
    )
    resuming = build.options.get("_resuming", False)
    model_name = build.options.get("_turn_model") or build.model
    restoring_fallback = resuming and model_name != build.model
    if "thinking_effort" in build.options:
        thinking_effort = build.options["thinking_effort"]
    else:
        thinking_effort = build.settings.get("thinking_effort")
    fallback_model = build.options.get("fallback_model")
    fallback_client = build.options.get("fallback_client")

    def fallback_name():
        return fallback_model or build.limits["fallback_model"]

    def silence():
        return build.limits["model_silence_seconds"]

    model_pin = build.options.get("model_pin")
    thinking_effort = thinking_effort or "default"
    if restoring_fallback:
        if model_pin:
            raise entries.UnsupportedCondition(
                f"Cannot restore fallback model {model_name!r} for a turn pinned to {model_pin!r}."
            )
        client = fallback_client
        try:
            billing = build.log.settings_now().get("billing") or model_servers.model_billing(build.model)
            route = (None if build.options.get("confinement") else
                     fallback_route(model_name, billing, check_endpoint=False, refresh=False))
        except ModelServerError as error:
            raise entries.UnsupportedCondition(str(error)) from None
        if route is None:
            raise entries.UnsupportedCondition(f"I can't resume this turn with {model_name}.")
        build.resolved = route
        effort = thinking_effort if features.effort_support(
            model_name, route[0], thinking_effort, tools=True,
        ) is True else None
    else:
        client = build.options.get("client")
        if build.resolved is None:
            build.resolved = resolve(
                model_name, check_endpoint=client is None and not resuming, refresh=not resuming,
            )
        if model_pin:
            try:
                model_servers.check_selection(
                    model_name, build.resolved[0], thinking_effort, client=client, authorize=not resuming,
                )
            except (model_servers.SubscriptionNotReady, model_servers.ModelCredentialError):
                raise
            except ModelServerError as error:
                raise entries.UnsupportedCondition(str(error)) from None
        effort = thinking_effort
    if build.server is None:
        build.server = build.resolved[0]
    server = build.server
    llm = Model(
        model_name,
        client,
        timeout=silence,
        effort=effort,
        resolved=build.resolved,
        defer_authorization=resuming,
        session_id=session_id,
    )
    spares = {}

    def fallback(name=None):
        restoring = name is not None
        name = name or fallback_name()
        if not name or name == build.model:
            return None
        if name not in spares:
            try:
                route = fallback_route(
                    name, server.billing, check_endpoint=fallback_client is None and not restoring,
                    refresh=not restoring,
                )
                if route is None:
                    return None
                effort = thinking_effort if features.effort_support(
                    name, route[0], thinking_effort, tools=True,
                ) is True else None
                spares[name] = Model(
                    name,
                    fallback_client,
                    timeout=silence,
                    effort=effort,
                    resolved=route,
                    defer_authorization=restoring,
                    session_id=session_id,
                )
            except ModelServerError:
                return None
        return spares[name]

    build.state["llm"] = llm
    build.state["fallback_name"] = fallback_name
    build.state["fallback"] = (
        None if (model_pin or build.options.get("confinement")) else fallback
    )
    build.state["tool_namespace_for"] = model_servers.tool_namespace_for
    build.settings["server"] = server.name
    build.settings["context_limit"] = server.context_window
    build.settings["price"] = server.price
    build.settings["reference_price"] = server.reference_price
    build.settings["billing"] = server.billing
    build.settings["thinking_effort"] = thinking_effort


def _after_session(session, build):
    def prepare(target, route, effort):
        options = {**build.options, "_turn_model": target, "_resuming": False, "thinking_effort": effort}
        fresh = replace(build, model=target, resolved=route, server=route[0],
                        settings={**session.settings, "model": target}, state={}, options=options)
        _prepare_session(fresh)
        return fresh

    def active_route(model, effort):
        if model is not None or effort is not None:
            tool.switch(session, build, prepare, model, effort)
        return tool.describe(session, build.options)

    session.tool_context["active_route"] = active_route


def _session_hooks(build):
    return [ModelRetry(build.limits)]


def _service(build):
    read_replies_with(reply_from_stream)
    return ModelService()


MANIFEST = ComponentManifest(
    name="model",
    order=12,
    entries=ENTRY_SPECS,
    settings=SETTINGS,
    prepare_session=_prepare_session,
    session_hooks=_session_hooks,
    after_session=_after_session,
    service=_service,
)
