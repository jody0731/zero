"""Health checks run in this process alone, for the CLI or a local app request."""

import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))

import assembly
from core.components import Diagnostic
import operating_system
import paths
import settings


MARK = {"ok": "✓", "blocked": "✗", "note": "!"}
TITLES = {
    "python": "Python runtime",
    "host": "Operating system",
    "sandbox": "Sandbox",
    "home": "ZERO_HOME storage",
}
REMEDIES = {
    "free_threading": "Use the bundled free-threaded runtime for concurrent sessions.",
    "sandbox": "Check the host isolation requirements and run zero doctor again.",
    "user_namespaces": (
        "On Ubuntu 24.04 and later, ask your administrator to check the AppArmor denial "
        "and the userns permission in the application profile for the installed bwrap binary. "
        "Reload that profile and retry zero doctor."
    ),
    "offline": "Use an available network setting or check the host’s network isolation support.",
    "home": "Check that your account can write to the selected ZERO home.",
    "settings": "Check config.toml with zero doctor.",
    "unlock": "Unlock your system credential store and retry.",
    "optional_binary": "Run zero doctor to see which optional program supplies this feature.",
    "review_projects": "Check the project list with zero doctor.",
    "review_permissions": "Check the saved permissions with zero doctor.",
}
# Closed sets, including values. New fields and all human-readable detail stay local.
MEASUREMENTS = {
    "python": {"gil": bool, "major": int, "minor": int, "patch": int},
    "host": {"system": ("linux", "macos", "windows")},
    "sandbox": {"modes": int, "blocks_network": bool},
    "home": {"writable": bool},
}


def portable(record):
    """Project a record into the complete allowlist for Copy Diagnostics."""
    if record.capability_id not in TITLES or record.status not in MARK:
        raise ValueError("Unknown diagnostic record.")
    if record.remedy_id is not None and record.remedy_id not in REMEDIES:
        raise ValueError("Unknown diagnostic remedy.")
    safe = {}
    for key, allowed in MEASUREMENTS.get(record.capability_id, {}).items():
        value = record.measurements.get(key)
        if allowed is bool and type(value) is bool:
            safe[key] = value
        elif allowed is int and type(value) is int and 0 <= value <= 999:
            safe[key] = value
        elif isinstance(allowed, tuple) and isinstance(value, str) and value in allowed:
            safe[key] = value
    return {"capability_id": record.capability_id, "status": record.status,
            "remedy_id": record.remedy_id, "measurements": safe}


def bundle(checks):
    return json.dumps([portable(check) for check in checks], indent=2, sort_keys=True)


def health(checks):
    # Only a user can request the local details. The clipboard gets exactly bundle().
    return {"checks": [{**portable(check), "title": TITLES[check.capability_id],
                        "detail": check.detail, "remedy": REMEDIES.get(check.remedy_id)}
                       for check in checks], "diagnostics": bundle(checks)}


def home_check():
    home = paths.home()
    there = home if home.exists() else home.parent
    if not os.access(there, os.W_OK):
        return Diagnostic("home", "blocked", f"ZERO's home, {home}: ZERO can't write there",
                          "home", {"writable": False})
    return Diagnostic("home", "ok", f"ZERO's home: {home}", measurements={"writable": True})


def python_check():
    version = ".".join(str(n) for n in sys.version_info[:3])
    whose = ", ZERO's own" if paths.release_folder() else ""
    gil = getattr(sys, "_is_gil_enabled", lambda: True)()
    threading = "GIL enabled" if gil else "free-threaded"
    return Diagnostic("python", "note" if gil else "ok", f"Python {version}{whose}, {threading}",
                      "free_threading" if gil else None,
                      {"gil": gil, "major": sys.version_info.major,
                       "minor": sys.version_info.minor, "patch": sys.version_info.micro})


def config_notes():
    notes = []
    try:
        settings.load(notes=notes)
    except settings.SettingsError as error:
        notes.append(f"{error}. ZERO runs on the defaults.")
    return [Diagnostic("home", "note", note, "settings") for note in notes]


def checks_for(workspace=None):
    """Check this runtime and the components registered for this build."""
    host = operating_system.probe(refresh=True)
    sandbox = host.sandbox
    checks = [
        python_check(),
        Diagnostic("host", "ok", f"{host.os_name}, {host.shell}",
                   measurements={"system": operating_system.SYSTEM}),
    ]
    summary = (f"{sandbox.engine} modes {', '.join(sandbox.modes)}, "
               f"network {', '.join(sandbox.networks)}")
    checks.append(Diagnostic(
        "sandbox", "ok" if sandbox.modes else "blocked",
        summary if sandbox.modes else sandbox.problem,
        None if sandbox.modes else operating_system.sandbox_remedy(sandbox.problem),
        {"modes": len(sandbox.modes), "blocks_network": sandbox.blocks_network},
    ))
    for problem in (sandbox.network_problem, sandbox.offline_host_problem):
        if problem:
            checks.append(Diagnostic("sandbox", "note", problem, "offline"))
    if sandbox.blocks_network and (problem := operating_system.offline_git_problem()):
        checks.append(Diagnostic("sandbox", "note", problem, "optional_binary"))
    checks += [home_check(), *config_notes(), *assembly.doctor_checks(workspace or Path.cwd())]
    return checks


def report(workspace=None):
    """One portable result per system area with its local findings kept together."""
    areas = {name: [] for name in TITLES}
    for check in checks_for(workspace):
        areas[check.capability_id].append(check)
    findings = []
    for name, parts in areas.items():
        # Missing optional OS programs are local context, never a host fault.
        required = (part for part in parts if part.remedy_id != "optional_binary")
        worst = max(required, key=lambda item: {"ok": 0, "note": 1, "blocked": 2}[item.status])
        detail = "\n".join(f"{MARK[part.status]} {part.detail}" for part in parts)
        findings.append(Diagnostic(name, worst.status, detail, worst.remedy_id, parts[0].measurements))
    return findings


def main(out=print, *, mode="text", workspace=None):
    checks = checks_for(workspace) if mode == "text" else report(workspace)
    if mode == "app":
        out(json.dumps(health(checks)))
        return 0
    if mode == "json":
        out(bundle(checks))
    else:
        handled = set()
        for check in checks:
            out(f"{MARK[check.status]} {check.detail}")
            if check.remedy_id and check.remedy_id not in handled:
                handled.add(check.remedy_id)
                out("  " + REMEDIES[check.remedy_id])
    if any(check.status == "blocked" for check in checks):
        if mode == "text":
            out("ZERO can't run here as it is. Please fix what is marked ✗ and retry zero doctor.")
        return 1
    return 0


if __name__ == "__main__":
    if sys.argv[1:2] == ["--app"]:
        sys.exit(main(mode="app", workspace=Path(sys.argv[2]) if sys.argv[2:] else None))
    sys.exit(main(mode="json" if sys.argv[1:] == ["--json"] else "text"))
