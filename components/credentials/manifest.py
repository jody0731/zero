"""Credentials component manifest: credential metadata and private asks."""

from core.components import ComponentManifest, Diagnostic
from components.credentials.service import CredentialsService
from custody import CustodyError, CustodyStore


def _service(build):
    make_store = build.options.get("make_custody")
    return CredentialsService() if make_store is None else CredentialsService(make_store)


def _doctor(workspace=None):
    try:
        CustodyStore().summary(check_storage=True)
        return []
    except CustodyError as error:
        return [Diagnostic("home", "note", str(error), "unlock")]


MANIFEST = ComponentManifest(
    name="credentials",
    order=5,
    service=_service,
    doctor=_doctor,
)
