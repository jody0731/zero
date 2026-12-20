"""Agents share the session runtime and its one writer."""

from components.agents.service import Agents
from core.components import ComponentManifest


MANIFEST = ComponentManifest(name="agents", order=24, service=lambda build: Agents())
