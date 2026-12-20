"""Release checks add no tools or model context."""

from components.updates import SETTINGS
from components.updates.service import Updates
from core.components import ComponentManifest


MANIFEST = ComponentManifest(name="updates", order=28, settings=SETTINGS, service=lambda build: Updates())
