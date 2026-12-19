"""Subagents component manifest: helper sessions."""

from core.components import ComponentManifest
from components.subagents import SETTINGS
from components.subagents.service import SubagentsService


def _service(build):
    return SubagentsService()


MANIFEST = ComponentManifest(
    name="subagents",
    order=85,
    settings=SETTINGS,
    service=_service,
)
