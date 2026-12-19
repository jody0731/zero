"""Canonical confinement and initial-pin validation shared across core, server, and subagents."""

import math
import os
from pathlib import Path

import operating_system


def _forbidden_roots(extra_forbidden):
    return tuple(dict.fromkeys(
        variant for item in extra_forbidden if item is not None
        for variant in (Path(item), Path(os.path.realpath(item)))
    ))


def minimal_directories(directories):
    """Deduplicate and drop directories already covered by a broader parent in the list."""
    unique = list(dict.fromkeys(directories))
    minimal = [
        folder for folder in unique
        if not any(other != folder and folder.is_relative_to(other) for other in unique)
    ]
    return tuple(str(folder) for folder in minimal)


def normalize_writable_paths(
    raw_paths, *, extra_forbidden=(), allowed_worktree=None,
):
    """Validate and canonicalize a sequence of explicit writable directory paths."""
    if raw_paths is None:
        return None
    if isinstance(raw_paths, (str, bytes)) or not isinstance(raw_paths, (list, tuple)):
        raise ValueError("writable_paths must be a list of absolute directory paths.")
    forbidden = _forbidden_roots(extra_forbidden)
    allowed_wt = None
    if allowed_worktree is not None:
        wt_candidate = Path(allowed_worktree)
        if wt_candidate.is_absolute() and ".." not in wt_candidate.parts:
            allowed_wt = Path(os.path.normpath(str(wt_candidate)))
    normalized = []
    for item in raw_paths:
        if not isinstance(item, str) or not item.strip():
            raise ValueError("Each writable path must be a non-empty string.")
        candidate = Path(item)
        if not candidate.is_absolute():
            raise ValueError(f"Writable path must be absolute: {item!r}.")
        if ".." in candidate.parts:
            raise ValueError(f"Writable path must not contain '..': {item!r}.")
        clean = Path(os.path.normpath(str(candidate)))
        if clean == clean.parent:
            raise ValueError("Writable path cannot be filesystem root '/'.")
        for root in forbidden:
            if clean == root or clean.is_relative_to(root):
                if (
                    allowed_wt is not None
                    and (clean == allowed_wt or clean.is_relative_to(allowed_wt))
                    and allowed_wt != root
                    and allowed_wt.is_relative_to(root)
                ):
                    continue
                raise ValueError(f"Writable path is inside a protected folder: {item!r}.")
        try:
            operating_system.directory_identity(clean)
        except OSError:
            raise ValueError(
                f"Writable path must be an existing real directory without symlinks: {item!r}."
            ) from None
        normalized.append(clean)
    return minimal_directories(normalized)


def validate_budget_weighted_tokens(value):
    """Validate an opt-in positive integer weighted-token ceiling."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError("budget_weighted_tokens must be a positive integer.")
    return value


def validate_timeout_seconds(value):
    """Validate an opt-in finite positive turn timeout in seconds."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("timeout_seconds must be a positive number.")
    if not math.isfinite(value) or value <= 0:
        raise ValueError("timeout_seconds must be a positive number.")
    return float(value)


def merge_pins(base, patch):
    """Merge optional pin dictionaries while merging nested `ceiling` maps."""
    if not patch:
        return dict(base) if isinstance(base, dict) else base
    if not base:
        return dict(patch)
    merged = {**base, **patch}
    if isinstance(base.get("ceiling"), dict) and isinstance(patch.get("ceiling"), dict):
        merged["ceiling"] = {**base["ceiling"], **patch["ceiling"]}
    return merged


def bound_initial_writable_paths(
    raw_paths, *, mode, confinement, workspace, extra_forbidden=(),
    allowed_worktree=None,
):
    """Validate initial writable_paths and ensure they never widen (mode, confinement, workspace)."""
    normalized = normalize_writable_paths(
        raw_paths,
        extra_forbidden=extra_forbidden,
        allowed_worktree=allowed_worktree,
    )
    if normalized is None:
        return None
    if mode == "readOnly" or confinement == "read-only":
        if normalized:
            raise ValueError("Cannot set writable_paths on a read-only session.")
        return ()
    if allowed_worktree is not None:
        wt_root = Path(os.path.normpath(str(Path(allowed_worktree))))
        for item in normalized:
            target = Path(item)
            if target != wt_root and not target.is_relative_to(wt_root):
                raise ValueError(
                    f"Writable path must stay inside managed worktree ({wt_root}): {item!r}."
                )
    if mode == "workspace" or confinement == "workspace-only":
        ws = Path(workspace)
        try:
            ws_real = ws.resolve()
        except OSError:
            ws_real = ws
        if ws_real == ws_real.parent:
            if normalized:
                raise ValueError("Cannot set writable_paths when workspace is '/'.")
            return ()
        for item in normalized:
            target = Path(item)
            if target != ws_real and not target.is_relative_to(ws_real):
                raise ValueError(
                    f"Writable path must stay inside workspace ({ws_real}): {item!r}."
                )
    return normalized


def intersect_writable_paths(
    ceiling_paths, requested_paths, *, extra_forbidden=(),
    allowed_worktree=None,
):
    """Verify `requested_paths` stays inside `ceiling_paths` (never widens)."""
    normalized_ceiling = normalize_writable_paths(
        ceiling_paths,
        extra_forbidden=extra_forbidden,
        allowed_worktree=allowed_worktree,
    )
    normalized_requested = normalize_writable_paths(
        requested_paths,
        extra_forbidden=extra_forbidden,
        allowed_worktree=allowed_worktree,
    )
    if normalized_requested is None:
        return normalized_ceiling
    if normalized_ceiling is None:
        return normalized_requested
    ceiling_roots = tuple(Path(item) for item in normalized_ceiling)
    for item in normalized_requested:
        target = Path(item)
        if not any(target == root or target.is_relative_to(root) for root in ceiling_roots):
            raise ValueError(
                f"Writable path cannot widen the session ceiling: {item!r}."
            )
    return normalized_requested


def enforce_pin_ceilings(pins, *, extra_forbidden=(), allowed_worktree=None):
    """Enforce inherited ceiling bounds on `pins` (failing closed on widening)."""
    if not isinstance(pins, dict):
        return pins
    ceiling = pins.get("ceiling")
    if not isinstance(ceiling, dict):
        return pins
    enforced = dict(pins)
    cap_budget = ceiling.get("budget_weighted_tokens")
    if cap_budget is not None:
        req_budget = enforced.get("budget_weighted_tokens")
        if req_budget is None:
            enforced["budget_weighted_tokens"] = cap_budget
        elif req_budget > cap_budget:
            raise ValueError(
                f"budget_weighted_tokens ({req_budget}) exceeds inherited ceiling ({cap_budget})."
            )
    cap_timeout = ceiling.get("timeout_seconds")
    if cap_timeout is not None:
        req_timeout = enforced.get("timeout_seconds")
        if req_timeout is None:
            enforced["timeout_seconds"] = cap_timeout
        elif req_timeout > cap_timeout:
            raise ValueError(
                f"timeout_seconds ({req_timeout}) exceeds inherited ceiling ({cap_timeout})."
            )
    cap_wp = ceiling.get("writable_paths")
    if cap_wp is not None and enforced.get("writable_paths") is not None:
        enforced["writable_paths"] = list(
            intersect_writable_paths(
                cap_wp,
                enforced["writable_paths"],
                extra_forbidden=extra_forbidden,
                allowed_worktree=allowed_worktree,
            )
        )
    return enforced


def extract_initial_pins(
    request, *, mode, confinement, workspace, extra_forbidden=(),
    allowed_worktree=None,
):
    """Validate and extract canonical initial pins from a session/start or submit request."""
    pins = {}
    if request.get("writable_paths") is not None:
        bounded = bound_initial_writable_paths(
            request["writable_paths"],
            mode=mode,
            confinement=confinement,
            workspace=workspace,
            extra_forbidden=extra_forbidden,
            allowed_worktree=allowed_worktree,
        )
        pins["writable_paths"] = list(bounded)
    if request.get("budget_weighted_tokens") is not None:
        pins["budget_weighted_tokens"] = validate_budget_weighted_tokens(
            request["budget_weighted_tokens"],
        )
    if request.get("timeout_seconds") is not None:
        pins["timeout_seconds"] = validate_timeout_seconds(
            request["timeout_seconds"],
        )
    return pins or None
