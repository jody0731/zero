"""Shared boards on the server's one writer."""

from core.components import ComponentManifest
from components.boards.service import Boards


MANIFEST = ComponentManifest(name="boards", order=86, service=lambda build: Boards())
