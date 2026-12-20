"""Projects component manifest: timeline entry and server service."""

import paths
from core.components import ComponentManifest, Diagnostic
from components.projects import SETTINGS
from components.projects.entries import ENTRY_SPECS
from components.projects.service import ProjectsService
from components.projects.store import read_projects


def _service(build):
    projects_path = build.options.get("projects_file")
    return ProjectsService(projects_path=projects_path)


def _doctor(workspace=None):
    notes = []
    read_projects(paths.projects_file(), notes=notes)
    return [Diagnostic("home", "note", note, "review_projects") for note in notes]


MANIFEST = ComponentManifest(
    name="projects",
    order=15,
    entries=ENTRY_SPECS,
    settings=SETTINGS,
    service=_service,
    doctor=_doctor,
)
