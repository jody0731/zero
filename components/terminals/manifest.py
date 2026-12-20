"""Interactive terminals have no model surface and write no session records."""

from components.terminals.service import Terminals
from core.components import ComponentManifest


MANIFEST = ComponentManifest(name="terminals", order=27, service=lambda build: Terminals())
