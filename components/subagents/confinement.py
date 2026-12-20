"""Monotonic confinement intersection and durable ceiling checks for subagents.

Every spawned child subagent computes its effective bounds as
`intersect(parent_effective, child_requested)` so confinement only stays the
same or narrows across arbitrary nesting depth, forks, handoffs, and restarts.
"""

from pathlib import Path

from confinement import (
    minimal_directories as _minimal_directories,
    normalize_writable_paths,
    validate_budget_weighted_tokens,
    validate_timeout_seconds,
)

MODE_ORDER = ("readOnly", "workspace", "full")
MODE_RANK = {name: index for index, name in enumerate(MODE_ORDER)}
NETWORK_ORDER = ("off", "on")
NETWORK_RANK = {name: index for index, name in enumerate(NETWORK_ORDER)}


def intersect_mode(parent_mode, child_mode):
    """Return the narrower of `parent_mode` and optional `child_mode`."""
    if parent_mode not in MODE_RANK:
        raise ValueError(f"Unknown mode {parent_mode!r}.")
    if child_mode is None:
        return parent_mode
    if not isinstance(child_mode, str) or child_mode not in MODE_RANK:
        raise ValueError(f"Unknown mode {child_mode!r}.")
    return MODE_ORDER[min(MODE_RANK[parent_mode], MODE_RANK[child_mode])]


def intersect_network(parent_network, child_network):
    """Return the narrower of `parent_network` and optional `child_network`."""
    if parent_network not in NETWORK_RANK:
        raise ValueError(f"Unknown network {parent_network!r}.")
    if child_network is None:
        return parent_network
    if not isinstance(child_network, str) or child_network not in NETWORK_RANK:
        raise ValueError(f"Unknown network {child_network!r}.")
    return NETWORK_ORDER[min(NETWORK_RANK[parent_network], NETWORK_RANK[child_network])]


def _intersect_directory_sets(parent_dirs, child_dirs):
    matched = []
    for child in child_dirs:
        if any(child == parent or child.is_relative_to(parent) for parent in parent_dirs):
            matched.append(child)
    for parent in parent_dirs:
        if any(parent == child or parent.is_relative_to(child) for child in child_dirs):
            matched.append(parent)
    return _minimal_directories(matched)


def _clip_to_workspace(paths, workspace):
    ws = Path(workspace)
    try:
        ws_real = ws.resolve()
    except OSError:
        ws_real = ws
    if ws_real == ws_real.parent:
        return ()
    return _intersect_directory_sets([ws_real], paths)


def intersect_writable_paths(
    parent_paths, child_paths, *, parent_workspace=None, parent_mode=None,
    effective_mode=None, workspace=None, extra_forbidden=(), allowed_worktree=None,
):
    """Return the monotonic intersection of parent and child writable paths."""
    active_workspace = workspace if workspace is not None else parent_workspace
    active_mode = effective_mode if effective_mode is not None else parent_mode
    parent_bound_mode = parent_mode if parent_mode is not None else effective_mode
    if active_mode == "readOnly" or parent_bound_mode == "readOnly":
        if parent_paths is None and child_paths is None:
            return None
        if child_paths is not None:
            normalize_writable_paths(
                child_paths,
                extra_forbidden=extra_forbidden,
                allowed_worktree=allowed_worktree,
            )
        return ()
    if parent_paths is None:
        if child_paths is None:
            return None
        normalized_child = [
            Path(p)
            for p in normalize_writable_paths(
                child_paths,
                extra_forbidden=extra_forbidden,
                allowed_worktree=allowed_worktree,
            )
        ]
        if (
            (parent_bound_mode == "workspace" or active_mode == "workspace")
            and active_workspace is not None
        ):
            return _clip_to_workspace(normalized_child, active_workspace)
        return _minimal_directories(normalized_child)
    normalized_parent = [Path(p) for p in parent_paths]
    if child_paths is None:
        result = _minimal_directories(normalized_parent)
    else:
        normalized_child = [
            Path(p)
            for p in normalize_writable_paths(
                child_paths,
                extra_forbidden=extra_forbidden,
                allowed_worktree=allowed_worktree,
            )
        ]
        result = _intersect_directory_sets(normalized_parent, normalized_child)
    if active_mode == "workspace" and active_workspace is not None:
        result = _clip_to_workspace([Path(p) for p in result], active_workspace)
    # A full parent may hold a pin inside the instance that a confined child cannot use.
    return normalize_writable_paths(
        result, extra_forbidden=extra_forbidden, allowed_worktree=allowed_worktree,
    )


def intersect_budget_weighted_tokens(parent_remaining, child_requested):
    """Return the narrower of `parent_remaining` and optional `child_requested`."""
    child_requested = validate_budget_weighted_tokens(child_requested)
    if parent_remaining is None:
        return child_requested
    remaining = int(parent_remaining)
    if remaining <= 0:
        return 0
    if child_requested is None:
        return remaining
    return min(remaining, child_requested)


def intersect_timeout_seconds(parent_remaining, child_requested):
    """Return the narrower of `parent_remaining` and optional `child_requested`."""
    child_requested = validate_timeout_seconds(child_requested)
    if parent_remaining is None:
        return child_requested
    remaining = float(parent_remaining)
    if remaining <= 0:
        return 0.0
    if child_requested is None:
        return remaining
    return min(remaining, child_requested)


def parse_pins(raw):
    """Normalize a stored pins dict into a clean dictionary or empty dict."""
    if not isinstance(raw, dict):
        return {}
    return dict(raw)


def check_ceiling(ceiling, updates):
    """Refuse any `session/set` edit that would widen past a durable ceiling."""
    if not isinstance(ceiling, dict) or not ceiling:
        return None
    if "mode" in updates and ceiling.get("mode") in MODE_RANK:
        target = updates["mode"]
        if target in MODE_RANK and MODE_RANK[target] > MODE_RANK[ceiling["mode"]]:
            return (
                f"Cannot widen mode to {target!r}: this session's ceiling is "
                f"{ceiling['mode']!r}."
            )
    if "network" in updates and ceiling.get("network") in NETWORK_RANK:
        target = updates["network"]
        if target in NETWORK_RANK and NETWORK_RANK[target] > NETWORK_RANK[ceiling["network"]]:
            return (
                f"Cannot widen network to {target!r}: this session's ceiling is "
                f"{ceiling['network']!r}."
            )
    if "confinement" in updates and ceiling.get("confinement") == "read-only":
        if updates["confinement"] != "read-only":
            return "Cannot widen confinement beyond read-only."
    if "workspace" in updates and ceiling.get("workspace"):
        allowed = Path(ceiling["workspace"]).resolve()
        requested = Path(updates["workspace"]).resolve()
        if requested != allowed and not requested.is_relative_to(allowed):
            return (
                f"Cannot widen workspace outside this session's ceiling ({allowed})."
            )
    return None
