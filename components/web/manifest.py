"""Component manifest for web."""

from core.components import ComponentManifest, SessionBuild
from core.hooks import Deny, Hook
from components.model import SERVICE_AUTO
from components.web import SETTINGS
from components.web import tool as web_tool


def prepare_session(build: SessionBuild):
    web = build.options.get("web")
    build.tool_context["web"] = web if web is not None else web_tool.Web()
    if "search_service" in build.options:
        chosen = build.options["search_service"]
    elif "search_service" in build.settings:
        chosen = build.settings["search_service"]
    else:
        chosen = build.limits["search_service"]
    if chosen is None:
        chosen = SERVICE_AUTO
    build.settings["search_service"] = chosen


def after_session(session, build: SessionBuild):
    build.tool_context["web_session"] = session
    web = session.tool_context.get("web")
    if web is not None:
        web.bind_session(session)


class WebAccess(Hook):
    def before_tool(self, call):
        if (call.name in (web_tool.web_fetch.__name__, web_tool.web_search.__name__)
                and call.turn.session.tool_context["network"] == "off"):
            return Deny(web_tool.NETWORK_OFF)
        return None


def session_hooks(build):
    return [WebAccess()]


MANIFEST = ComponentManifest(
    name="web",
    order=75,
    settings=SETTINGS,
    prepare_session=prepare_session,
    session_hooks=session_hooks,
    after_session=after_session,
)
