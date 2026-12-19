"""Component manifest for wait."""

from core.components import ComponentManifest
from components.wait.service import Waits

MANIFEST = ComponentManifest(
    name="wait",
    order=80,
    service=lambda build: Waits(),
)
