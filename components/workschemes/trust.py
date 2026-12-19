"""Content-hash-bound repo-local trust gate for `.zero/workschemes/*.py`."""

from dataclasses import dataclass

from core import attribution

WORKSCHEME_GRANT_TOOL = "workscheme"


class WorkschemeTrustError(Exception):
    """Raised when a workscheme execution or trust mutation is refused."""

    def __init__(self, message, *, code=None):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class TrustDecision:
    """Trust evaluation result for one discovered workscheme."""

    trusted: bool
    reason: str
    project_id: str | None


def _resolve_project_id(projects_service, workspace):
    if projects_service is None or not workspace:
        return None
    return projects_service.project_id_for("", workspace=workspace)


def _find_matching_grant(projects_service, project_id, name, sha256):
    if projects_service is None or not project_id:
        return None
    for entry in projects_service.project_grants(project_id):
        grant = entry.get("grant")
        if (
            isinstance(grant, dict)
            and grant.get("tool") == WORKSCHEME_GRANT_TOOL
            and grant.get("name") == name
            and grant.get("sha256") == sha256
        ):
            return entry
    return None


def evaluate_trust(discovered, *, projects_service, workspace=None):
    """Evaluate whether `discovered` is currently trusted to execute."""
    project_id = _resolve_project_id(projects_service, workspace)
    if discovered.scope in ("user", "builtin", "inline"):
        return TrustDecision(
            trusted=True,
            reason=f"{discovered.scope}_workscheme",
            project_id=project_id,
        )
    if discovered.scope == "project":
        if project_id is not None and (
            _find_matching_grant(
                projects_service, project_id, discovered.name, discovered.sha256,
            )
            is not None
        ):
            return TrustDecision(
                trusted=True,
                reason="project_grant",
                project_id=project_id,
            )
        return TrustDecision(
            trusted=False,
            reason="untrusted_project_workscheme",
            project_id=project_id,
        )
    return TrustDecision(
        trusted=False,
        reason="unknown_scope",
        project_id=project_id,
    )


def check_shadow(discovered, decision):
    if not decision.trusted and discovered.shadows:
        raise WorkschemeTrustError(
            f"Untrusted project workscheme {discovered.path} shadows {', '.join(discovered.shadows)}. "
            "Choose the project scope explicitly to request approval."
        )


def trust_project_workscheme(
    discovered,
    *,
    projects_service,
    workspace,
    principal,
    requires_user_code="requires_user",
):
    """Persist a SHA-256-bound project trust grant for a repo-local workscheme (user-only)."""
    is_user = principal is not None and attribution.is_user_actor(principal.actor)
    if not is_user:
        raise WorkschemeTrustError(
            "Trusting a project workscheme requires a user client.",
            code=requires_user_code,
        )
    if discovered.scope != "project":
        raise WorkschemeTrustError(
            f"Workscheme {discovered.name!r} is a user workscheme and is already trusted."
        )
    if projects_service is None:
        raise WorkschemeTrustError("Projects service is unavailable.")
    project_id = _resolve_project_id(projects_service, workspace)
    if project_id is None:
        raise WorkschemeTrustError(
            "Workspace does not belong to a registered Project; add it with project/add first."
        )
    existing = _find_matching_grant(
        projects_service, project_id, discovered.name, discovered.sha256,
    )
    if existing is not None:
        return {
            "name": discovered.name,
            "scope": discovered.scope,
            "path": discovered.path,
            "sha256": discovered.sha256,
            "project_id": project_id,
            "grant_id": existing["id"],
            "trusted": True,
            "trust_reason": "project_grant",
        }
    grant = {
        "tool": WORKSCHEME_GRANT_TOOL,
        "name": discovered.name,
        "sha256": discovered.sha256,
    }
    grant_id = projects_service.save_grant(project_id, grant)
    if grant_id is None:
        raise WorkschemeTrustError(
            f"Could not save workscheme trust grant for project {project_id!r}."
        )
    return {
        "name": discovered.name,
        "scope": discovered.scope,
        "path": discovered.path,
        "sha256": discovered.sha256,
        "project_id": project_id,
        "grant_id": grant_id,
        "trusted": True,
        "trust_reason": "project_grant",
    }
