"""Permissions component manifest: modes, grants, and approvers."""

from dataclasses import replace

import paths
from core.components import ComponentManifest, Diagnostic
from components.permissions import SETTINGS
from components.permissions.approval import (
    READ_ONLY,
    WORKSPACE_ONLY,
    AskApproval,
    Refuse,
    ask_user,
)
from components.permissions.asks import Asks
from components.permissions.consent import Consent
from components.permissions.grants import GrantCheck, read_saved
from components.permissions.modes import (
    NETWORKS,
    answers_line,
    canonical,
    canonical_network,
    mode_rows,
    network_line,
    network_rows,
    mode_spec,
)
from components.permissions.service import PermissionsService


def _validate_mode(value):
    try:
        canonical(value)
    except ValueError:
        return f"mode: unknown mode {value!r}"
    return None


def _settings():
    overrides = {"mode": {"validate": _validate_mode}, "network": {"choices": NETWORKS}}
    return tuple(
        replace(setting, **overrides[setting.name]) if setting.name in overrides else setting
        for setting in SETTINGS
    )


def _unattended_check(build):
    unattended = bool(build.options.get("unattended"))

    def check(turn):
        return unattended

    return check


def _prepare_session(build):
    mode = canonical(build.mode)
    unattended = build.options.get("unattended", False)
    confinement = build.options.get("confinement")
    if confinement is None:
        runs_as = mode
    else:
        modes_by_confinement = {"read-only": "readOnly", "workspace-only": "workspace"}
        if not isinstance(confinement, str) or confinement not in modes_by_confinement:
            raise ValueError(f"Unknown offline confinement {confinement!r}.")
        runs_as = modes_by_confinement[confinement]
    network = canonical_network(build.network)
    if confinement is not None and network != "off":
        raise ValueError("A confined session requires network off.")
    build.runs_as = runs_as
    unattended = unattended or confinement is not None
    build.state["runs_as_spec"] = mode_spec(runs_as, unattended=unattended)
    build.state["network"] = network
    build.state["answers_line"] = lambda: answers_line(
        mode, runs_as, unattended=unattended,
    )
    build.state["network_line"] = lambda: network_line(network)
    build.settings.update(mode=mode, network=network)
    build.tool_context.update(mode=runs_as, network=network)
    if runs_as != mode:
        build.settings["runs_as"] = runs_as


def _session_hooks(build):
    spec = build.state["runs_as_spec"]
    unattended = _unattended_check(build)
    build.tool_context["unattended"] = unattended
    asks = Asks(every_mode=not spec.asks, tool_context=build.tool_context)
    refusal = READ_ONLY if build.runs_as == "readOnly" else WORKSPACE_ONLY
    if build.options.get("confinement") is not None:
        return [asks, Refuse(refusal)]
    hooks = [asks]
    if spec.decides == "nobody":
        hooks.append(Refuse(refusal))
    else:
        if spec.decides == "user":
            saved = build.options.get("saved_permissions")
            if "saved_permissions" not in build.options and build.options.get("on_a_server"):
                saved = paths.permissions_file()
            # RepeatGuard can look up a grant when an otherwise allowed call repeats.
            hooks.append(GrantCheck(saved, unattended))
        hooks.append(AskApproval(build.ask, unattended))
    return hooks


def _after_session(session, build):
    # A fork's log opens with its parent's header; keep this session's own approver.
    if "runs_as" in build.settings:
        session.settings = {**session.settings, "runs_as": build.runs_as}
    else:
        updated = dict(session.settings)
        updated.pop("runs_as", None)
        session.settings = updated


def _service(build):
    saved = build.options.get("saved_permissions", paths.permissions_file)
    make_consent = build.options.get("make_consent")
    if make_consent is None:
        def silence():
            return build.limits["consent_silence_seconds"]

        def make_consent(model):
            models = build.services.get("models") or build.services.get("model")
            return Consent(models.make_model(model, timeout=silence))

    return PermissionsService(make_consent, saved)


def _doctor(workspace=None):
    notes = []
    read_saved(paths.permissions_file(), notes=notes)
    return [Diagnostic("home", "note", note, "review_permissions") for note in notes]


MANIFEST = ComponentManifest(
    name="permissions",
    order=10,
    settings=_settings(),
    prepare_session=_prepare_session,
    session_hooks=_session_hooks,
    after_session=_after_session,
    service=_service,
    doctor=_doctor,
)
