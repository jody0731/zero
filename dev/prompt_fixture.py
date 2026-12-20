"""Offline session inputs for the prompt inspector and eval snapshots.

Load just the production Markdown bindings and wire builders. A full Session
parity test checks the synthetic tools, order, settings and request envelope.
"""

import os
import sys
from importlib.util import module_from_spec, spec_from_file_location

from core import prompts

SRC = os.path.dirname(os.path.dirname(__file__))
HOSTS = {
    "linux": ("Linux", "bash", "/workspace", "/tmp/zero-session"),
    "windows": ("Windows", "PowerShell", r"C:\workspace", r"C:\Temp\zero-session"),
    "macos": ("macOS", "bash", "/workspace", "/tmp/zero-session"),
}
MODES = {"workspace": "user", "readOnly": "nobody", "full": "full"}
OWNERS = (
    "questions", "permissions", "model", "usage", "context", "prompt", "memory", "shell",
    "files", "jobs", "web", "computer_use", "media", "wait",
    "session_search", "subagents", "boards",
)


def load(path):
    """Read a leaf binding without starting its package or importing the SDK."""
    name = path.replace("/", ".")
    if name in sys.modules:
        return sys.modules[name]
    spec = spec_from_file_location(name, os.path.join(SRC, path + ".py"))
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def fixture(mode="workspace", network="on", os_name="linux", *, effective=False):
    with prompts.using(None if effective else prompts.snapshot(shipped=True)):
        return render(mode, network, os_name)


def render(mode, network, os_name):
    host, shell, workspace, scratch = HOSTS[os_name]
    prompt = load("components/prompt/prompts")
    docs = {owner: load(f"components/{owner}/prompts").PROMPTS for owner in OWNERS}
    permissions = docs["permissions"]
    with open(os.path.join(SRC, "CHANGELOG.md"), encoding="utf-8") as changes:
        version = next(line[3:].strip() for line in changes if line.startswith("## "))
    access = {"readOnly": "read_only", "full": "full_access"}.get(mode, "workspace_access")
    fields = prompt.environment_fields(
        host, shell, workspace, mode + " — " + permissions.text(MODES[mode]),
        prompt.command_access(prompt.PROMPTS.text(access), confined=mode != "full"),
        network + " — " + permissions.text("network_" + network),
        "2026-12-13", version, scratch if mode != "full" else None,
    )
    means = [
        docs["jobs"].text("means", started=" (`run_command` with `background`)"),
        docs["subagents"].text("means"),
    ]
    system = (
        prompt.opening("example", prompt.PROMPTS.text("soul"), ("1/10", "4"))
        + prompt.means_facts(means, "balanced") + prompt.environment(fields)
    )
    access = "outside_access" if mode == "workspace" else "outside_unavailable"
    values = {
        "memory": {"share": "15%"},
        "run_command": {"shell": shell, "foreground_seconds": 30,
                        "outside_access": docs["shell"].text(access)},
        "write_file": {"outside_access": docs["files"].text(access)},
        "edit_file": {"outside_access": docs["files"].text(access)},
        "search_web": {"maximum": 50, "default_count": 10,
                       "service_choice": docs["web"].text("service", label="Search")},
        "transcribe_audio": {"service_choice": docs["media"].text("service", label="Speech-to-text")},
        "search_sessions": {"match_count": 10, "side_count": 5},
        "start_subagent": {"depth": docs["subagents"].text("depth_limit", depth=3)},
    }
    schemas = []
    for owner, document in docs.items():
        if owner == "web" and network == "off":
            continue
        for name in document.tools:
            if owner == "boards" and name != "board":
                continue
            if owner == "media" and name != "transcribe_audio":
                continue
            schemas.append(document.schema(name, values.get(name, {})))
    return system, schemas


def request(mode="workspace", network="on", os_name="linux", surface="agent", *, effective=False):
    with prompts.using(None if effective else prompts.snapshot(shipped=True)):
        return wire_request(mode, network, os_name, surface)


def wire_request(mode, network, os_name, surface):
    if surface == "mcp":
        document = load("apps/mcp/prompts").PROMPTS
        return {"instructions": document.text("instructions"), "tools": document.mcp_tools()}
    system, schemas = render(mode, network, os_name)
    wire = load("components/model/apis/responses_request")
    return wire.request_fields("example", system, [wire.user_message("Hello")], tools=schemas)
