"""Computer use wiring for a server or a standalone harness."""

import paths
from components.computer_use import SETTINGS
from components.computer_use.controller import ComputerUse
from components.computer_use.hooks import ComputerUseHook
from components.computer_use.service import ComputerUseService
from core.components import ComponentManifest


def prepare_session(build):
    if not build.options.get("on_a_server"):
        build.tool_context.update(
            computer_use=ComputerUse(lambda: paths.home() / "state" / "computer_use"),
            computer_session=build.log.path.stem,
        )


def session_hooks(build):
    return [ComputerUseHook()]


def service(build):
    options = {}
    for key in ("browser_factory", "desktop_factory"):
        if f"computer_{key}" in build.options:
            options[key] = build.options[f"computer_{key}"]
    return ComputerUseService(**options)


MANIFEST = ComponentManifest(
    name="computer_use", order=76, settings=SETTINGS, prepare_session=prepare_session,
    session_hooks=session_hooks, service=service,
)
