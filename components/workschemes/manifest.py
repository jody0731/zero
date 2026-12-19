"""Confined programs with durable receipts and agent tools."""

from core.components import ComponentManifest
from components.workschemes.entries import ENTRY_SPECS
from components.workschemes.service import WorkschemesService


def _service(build):
    return WorkschemesService()


MANIFEST = ComponentManifest(
    name="workschemes",
    order=26,
    entries=ENTRY_SPECS,
    service=_service,
)
