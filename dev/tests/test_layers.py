"""The rules the code base keeps, as tests: which way imports point, what a
file of each role may import, where the kernels stop, that the faces reach
ZERO only through the socket, that Textual stays in the full screen, and that no file
names another component's tool or its arguments (principle 9)."""

import ast
from io import StringIO
import re
import shutil
import subprocess
import sys
import tokenize
from pathlib import Path

import pytest

from dev.release_parity import source_paths
from protocol.version import shipped_files

HERE = Path(__file__).resolve().parents[2]
# The components: what plugs into the kernels, each in its own folder
COMPONENTS = {"model", "sandbox", "limits", "context", "jobs", "shell", "files",
              "web", "media", "permissions", "projects", "prompt", "memory",
              "session_search", "subagents", "usage", "wait", "skills",
              "mcp_servers", "found_tools", "questions", "credentials",
              "attachments", "computer_use", "worktrees", "boards", "agents", "terminals", "updates"}
# Files that are a box of their own: the server's entry point, and the
# components' services, which may import the server kernel
OWN = {
    "home_update.py": "home_update",
    "server/main.py": "main",
    # The kernel's front door: its own settings, which the assembly adds
    "server/__init__.py": "server_settings",
    "components/__init__.py": "components",
    "components/jobs/service.py": "jobs_service",
    "components/agents/service.py": "agents_service",
    "components/agents/receipts.py": "agents_service",
    "components/wait/service.py": "wait_service",
    "components/boards/service.py": "boards_service",
    "components/jobs/store.py": "jobs_service",
    "components/permissions/service.py": "permissions_service",
    "components/projects/service.py": "projects_service",
    "components/model/service.py": "model_service",
    "components/context/service.py": "context_service",
    "components/session_search/service.py": "session_search_service",
    "components/subagents/service.py": "subagents_service",
    "components/subagents/store.py": "subagents_service",
    "components/mcp_servers/service.py": "mcp_servers_service",
    "components/sandbox/service.py": "sandbox_service",
    "components/files/service.py": "files_service",
    "components/credentials/service.py": "credentials_service",
    "components/usage/service.py": "usage_service",
    "components/attachments/service.py": "attachments_service",
    "components/media/service.py": "media_service",
    "components/computer_use/service.py": "computer_use_service",
    "components/prompt/service.py": "prompt_service",
    "components/skills/service.py": "skills_service",
    "components/updates/service.py": "updates_service",
    "components/terminals/service.py": "terminals_service",
    "components/worktrees/service.py": "worktrees_service",
    **{f"components/{name}/manifest.py": f"{name}_manifest" for name in COMPONENTS},
}
# Each box and what it may import besides itself, the standard library and
# third-party packages. A file's box is its own (OWN), else its app's under
# apps/ (cli, tui, mcp, http_door), else its folder or its own name
MAY_IMPORT = {
    # The kernels: core imports nothing of ZERO's, the server kernel no
    # component and no assembly
    "core": set(),
    "server": {"installation", "core", "confinement", "sessions", "protocol", "settings", "paths",
               "server_settings", "operating_system"},
    "server_settings": {"settings"},
    "sessions": {"core", "operating_system"},
    "protocol": set(),
    "settings": {"paths"},
    "paths": {"operating_system"},
    "installation": {"paths", "operating_system"},
    "build_release": {"installation", "protocol", "paths", "operating_system"},
    "confinement": {"operating_system"},
    "custody": {"paths", "operating_system"},
    "components": set(),
    "model": {"core", "settings", "paths", "attachments", "custody", "confinement", "operating_system"},
    "operating_system": set(),
    "sandbox": {"confinement", "model", "paths", "operating_system"},
    "limits": {"core", "settings"},
    # The note of its size says what a step counts for reading it again,
    # in weighted tokens (usage/)
    "context": {"core", "settings", "usage", "paths", "operating_system"},
    "jobs": {"core", "settings", "operating_system"},
    # The variable a command finds its session's id in, the protocol's
    "jobs_service": {"server", "jobs", "protocol", "operating_system"},
    "shell": {"core", "settings", "jobs", "sandbox", "operating_system"},
    "files": {"core", "settings", "sandbox", "paths", "attachments", "operating_system"},
    "files_service": {"server", "files"},
    "web": {"core", "settings", "model"},
    "media": {"core", "settings", "paths", "sandbox", "model", "attachments"},
    "media_service": {
        "server", "media", "model", "attachments", "attachments_service",
        "sandbox", "core", "paths", "settings",
    },
    # The user's saved permissions, written through the home's one writer
    "questions": {"core"},
    "permissions": {"core", "settings", "paths"},
    "permissions_service": {"server", "permissions", "core"},
    "projects": {"core", "paths"},
    "projects_service": {"server", "projects", "core", "paths"},
    "agents": {"core"},
    "agents_service": {"server", "agents", "core"},
    "agents_manifest": {"core", "agents", "agents_service"},
    "boards": {"core"},
    "boards_service": {"server", "boards", "core"},
    "boards_manifest": {"core", "boards", "boards_service"},
    "worktrees": {"core", "paths", "operating_system", "confinement"},
    "terminals": set(),
    "updates": {"settings"},
    "updates_service": {"server", "installation", "protocol", "core"},
    "updates_manifest": {"core", "updates", "updates_service"},
    "terminals_service": {"server", "core"},
    "worktrees_service": {"server", "worktrees", "core", "paths"},
    "model_service": {"server", "model", "custody", "protocol"},
    "context_service": {"server", "context"},
    # Its setting, declared at its front door
    "prompt": {"core", "settings", "paths", "operating_system"},
    "memory": {"core", "paths", "prompt", "operating_system"},
    # The project a workspace is in, as the walk for ZERO.md finds it
    # (prompt/); the shared skills folder (paths)
    "skills": {"core", "paths", "prompt"},
    "prompt_service": {"server", "prompt", "core", "paths"},
    "skills_service": {"server", "skills", "core", "protocol", "paths"},
    # The list in ZERO's home, written through its one writer; ZERO's
    # version, which a server reads as its client's (paths)
    "mcp_servers": {"core", "settings", "paths", "sandbox", "custody", "operating_system"},
    "mcp_servers_service": {"server", "mcp_servers", "custody"},
    "sandbox_service": {"server", "sandbox"},
    # Core's registry alone: the found tools' entries carry what the search
    # reads (whose each is, its name there), not their components' code
    "found_tools": {"core"},
    "credentials": {"core", "model", "custody", "mcp_servers", "paths"},
    "credentials_service": {
        "credentials", "server", "core", "custody", "model", "mcp_servers",
        "paths", "protocol",
    },
    # Attachments never import model (model -> attachments is one-way).
    "attachments": {"core", "settings", "paths", "operating_system"},
    "attachments_service": {"attachments", "server", "core", "paths"},
    # Browser authority follows live grants, and desktop tree teardown pins PIDs.
    "computer_use": {"attachments", "core", "paths", "permissions", "operating_system",
                     "sandbox", "settings", "web"},
    "computer_use_service": {"attachments", "computer_use", "core", "server", "operating_system"},
    # Its settings, declared at its front door
    "session_search": {"core", "settings"},
    "session_search_service": {"server", "session_search"},
    # A call's weighted tokens at the model's own price (a fallback's)
    "usage": {"core", "settings", "model"},
    "usage_service": {"server", "usage"},
    # A subagent's use against its estimate (usage/)
    "subagents": {"confinement", "core", "settings", "usage"},
    "subagents_service": {"confinement", "server", "subagents", "usage", "core"},
    # A turn held until something comes for it: the loop's own
    # list of what waits, nothing of another component's
    "wait": {"core"},
    # Isolated manifest boxes: each component's manifest.py may wire its own
    # component (and its own service) into core.components, keeping component
    # __init__.py and runtime modules isolated from services.
    "attachments_manifest": {
        "core", "attachments", "attachments_service", "paths",
    },
    "computer_use_manifest": {"computer_use", "computer_use_service", "core", "paths"},
    "context_manifest": {"core", "context", "context_service"},
    "files_manifest": {"core", "files", "files_service"},
    "found_tools_manifest": {"core"},
    "jobs_manifest": {"core", "jobs", "jobs_service"},
    "limits_manifest": {"core", "limits"},
    "mcp_servers_manifest": {"core", "mcp_servers", "mcp_servers_service", "paths"},
    "media_manifest": {"core", "media", "media_service", "model", "settings", "operating_system"},
    "memory_manifest": {"core", "memory"},
    "model_manifest": {"core", "model", "model_service"},
    "permissions_manifest": {"core", "permissions", "permissions_service", "paths"},
    "projects_manifest": {"core", "projects", "projects_service", "paths"},
    "prompt_manifest": {"core", "prompt", "settings", "prompt_service"},
    "questions_manifest": {"core", "questions"},
    "sandbox_manifest": {"confinement", "core", "sandbox", "sandbox_service"},
    "session_search_manifest": {"core", "session_search", "session_search_service"},
    "shell_manifest": {"core", "shell"},
    "skills_manifest": {"core", "skills", "paths", "skills_service"},
    "subagents_manifest": {"core", "subagents", "subagents_service"},
    "usage_manifest": {"core", "usage", "usage_service"},
    "credentials_manifest": {"core", "credentials", "credentials_service", "custody"},
    "wait_manifest": {"core", "wait_service"},
    "wait_service": {"wait", "server", "core"},
    "web_manifest": {"core", "web", "model", "settings"},
    "terminals_manifest": {"core", "terminals_service"},
    "worktrees_manifest": {"core", "worktrees", "worktrees_service"},
    # Declarative assembly discovers manifests dynamically with zero static
    # component imports.
    "assembly": {"core", "sessions", "settings", "server_settings"},
    "main": {"installation", "server", "assembly", "settings", "paths", "operating_system"},
    # `zero doctor`: the assembly's checks of the machine, run as its own entry
    "doctor": {"assembly", "core", "paths", "settings", "operating_system"},
    "maintenance": {"client", "paths", "installation", "home_update", "http_door"},
    "home_update": {"assembly", "paths", "settings", "operating_system", "core", "server",
                    "projects", "custody"},
    # The client knows the wire format and startup admission. Apps use the
    # shared files and OS doors. The CLI launches the other apps as scripts.
    "client": {"protocol", "operating_system", "installation"},
    "zero": {"client"},
    "cli": {"client", "paths", "operating_system", "installation"},
    "tui": {"client", "settings", "paths", "operating_system", "installation"},
    "mcp": {"client", "paths", "core", "operating_system", "installation"},
    "http_door": {"client", "paths", "protocol", "operating_system", "installation"},
}
# What a client process may never load, whatever imports it
HARNESS = ("core", "sessions", "server", "assembly", "dev", "components",
           *COMPONENTS, "openai", "websockets")
# The order the model reads the tools in, following declarative manifest
# discovery order `(manifest.order, manifest.name)` (core/tools.py keeps it).
TOOL_ORDER = ["credentials", "ask", "model", "usage", "mcp_servers", "read_mcp_resource",
              "get_mcp_prompt", "compact", "worktrees", "system_prompts", "memory",
              "skills", "run_command", "read_file", "write_file", "edit_file", "present_file",
              "job", "search_web", "fetch_url", "browser", "desktop", "transcribe_audio",
              "generate_image", "generate_speech", "generate_video", "wait", "search_sessions",
              "start_subagent", "message", "subagents", "board", "search_tools", "call_tool"]


def modules():
    for relative in sorted(source_paths(HERE)):
        if relative.suffix == ".py":
            yield relative, ast.parse((HERE / relative).read_text())


def box(relative):
    """The box a file of ZERO's belongs to."""
    path = relative.as_posix()
    if path in OWN:
        return OWN[path]
    if path.startswith("apps/"):
        # apps/__init__.py with the first app
        return relative.parts[1] if len(relative.parts) > 2 else "cli"
    if relative.parts[0] == "components":
        return relative.parts[1] if len(relative.parts) > 2 else "components"
    return relative.parts[0].removesuffix(".py")


def target(module):
    """The file of ZERO's a dotted name stands for, or None outside ZERO."""
    base = HERE / module.replace(".", "/")
    for candidate in (base.with_suffix(".py"), base / "__init__.py"):
        if candidate.is_file():
            return candidate.relative_to(HERE)
    return None


def imports(tree):
    """(the name as written, the file of ZERO's it loads) for each import,
    nested ones too; `from x import y` loads x/y.py when y is a module."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name, target(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            for alias in node.names:
                name = f"{node.module}.{alias.name}"
                yield name, target(name) or target(node.module)


def test_every_import_points_the_way_its_box_allows():
    wrong = []
    for relative, tree in modules():
        own = box(relative)
        assert own in MAY_IMPORT, f"{relative} has no box in MAY_IMPORT"
        for name, found in imports(tree):
            if name.split(".")[0] == "dev":
                wrong.append(f"{relative} imports {name}")
                continue
            # Stdio discovery and schema validation are standalone leaves.
            standalone = {Path("core/prompts.py"), Path("core/json_schema.py")}
            if relative in standalone and found is not None:
                wrong.append(f"{relative} imports {name}")
            if found is None or box(found) == own:
                continue
            if own == "mcp" and box(found) == "core" and found not in standalone:
                wrong.append(f"{relative} imports {name}")
            if box(found) not in MAY_IMPORT[own]:
                wrong.append(f"{relative} imports {name}")
    assert wrong == []


def test_shipped_code_keeps_model_provider_names_in_the_catalog_and_apis():
    from components.model.servers import catalog

    names = {*catalog(), "anthropic", "dashscope", "gemini", "llama.cpp",
             "llamacpp", "llama-server", "moonshot", "tavily", "zhipu"}
    provider = re.compile(
        r"(?<![a-z0-9])(?:" + "|".join(map(re.escape, sorted(names))) + r")(?![a-z])",
        re.IGNORECASE,
    )
    wrong = []
    for relative in shipped_files(HERE):
        if relative.parts[:3] in {
            ("components", "model", "apis"), ("components", "model", "providers"),
        } or (
            relative.as_posix() in (
                "components/model/catalog.toml",
                "components/model/auth_providers.py",
            )
        ):
            continue
        if relative.suffix not in (".py", ".js", ".html", ".css", ".toml"):
            continue
        source = (HERE / relative).read_text()
        if relative.suffix == ".py":
            # Importing the SDK is independent of a server's runtime selection.
            strings = [
                (node.lineno, node.value) for node in ast.walk(ast.parse(source))
                if isinstance(node, ast.Constant) and isinstance(node.value, str)
            ]
            strings += [(token.start[0], token.string) for token in
                        tokenize.generate_tokens(StringIO(source).readline)
                        if token.type == tokenize.COMMENT]
        else:
            strings = list(enumerate(source.splitlines(), 1))
        for line, text in strings:
            # Antigravity's config path names its app directory.
            if (relative.as_posix() == "apps/cli/connect.py"
                    and text == ".gemini/config/mcp_config.json"):
                continue
            if relative.as_posix() == "operating_system/browser.py" and text in (
                "google-chrome-stable", "google-chrome", "Google Chrome", "Google/Chrome/Application/chrome.exe",
            ):
                continue
            match = provider.search(text)
            if match:
                wrong.append(f"{relative}:{line} names {match.group()}")
    assert not wrong, "\n".join(wrong)


def test_a_components_front_door_imports_only_the_settings_engine():
    # Reading a component's SETTINGS loads nothing but the engine, and
    # another front door for a vocabulary they share.
    doors = {Path("components") / c / "__init__.py" for c in COMPONENTS} | {
        Path("server") / "__init__.py"}
    wrong = []
    for relative, tree in modules():
        if relative not in doors:
            continue
        for name, found in imports(tree):
            if found is not None and found != Path("settings.py") \
                    and found not in doors - {Path("server") / "__init__.py"}:
                wrong.append(f"{relative} imports {name}")
    assert wrong == []
    packages = ", ".join(f"components.{c}" for c in sorted(COMPONENTS))
    code = (
        f"import sys; import {packages}; "
        "print(sorted({m.split('.')[0] for m in sys.modules} & "
        "{'core', 'sessions', 'server', 'assembly', 'openai'}))"
    )
    done = subprocess.run([sys.executable, "-c", code], cwd=HERE,
                          capture_output=True, text=True, check=True)
    assert done.stdout.strip() == "[]"


def test_only_the_services_reach_into_the_server_kernel():
    # A component's tools and hooks run without a server (the evals' exam
    # room, a sandboxed tool); its service.py and store.py are its share of the server
    wrong = []
    for relative, tree in modules():
        if relative.parts[0] == "server" or relative.as_posix() in OWN:
            continue
        for name, found in imports(tree):
            # Its front door (its settings) is not the kernel
            if (found is not None and found.parts[0] == "server"
                    and box(found) != "server_settings"):
                wrong.append(f"{relative} imports {name}")
    assert wrong == []


def test_importing_the_runtime_registers_settings_before_caller_configuration(tmp_path):
    config = tmp_path / "config.toml"
    config.write_text("server_idle_minutes = 8\n", encoding="utf-8")
    code = (
        "import sys, settings; from server.main import build_runtime; "
        "config = settings.Config(sys.argv[1]); "
        "assert not config.notes and not config.error; "
        "assert config()['server_idle_minutes'] == 8; "
        "assert config()['mode'] == 'workspace'"
    )
    subprocess.run([sys.executable, "-c", code, str(config)], cwd=HERE, check=True)


def test_waking_the_server_does_not_load_unused_integrations():
    code = (
        "import sys, assembly, server.main; assembly.services(lambda: {}); "
        "print(sorted(set(sys.modules) & {'openai', 'bs4', 'markdownify', 'mcp'}))"
    )
    done = subprocess.run([sys.executable, "-c", code], cwd=HERE,
                          capture_output=True, text=True, check=True)
    assert done.stdout.strip() == "[]"


def test_textual_stays_in_the_full_screen():
    wrong = []
    for relative, tree in modules():
        if relative.as_posix().startswith("apps/tui/"):
            continue
        for name, _ in imports(tree):
            if name.split(".")[0] in ("textual", "rich"):
                wrong.append(f"{relative} imports {name}")
    assert wrong == []
    code = (
        "import sys; import server.main, assembly, client.launcher, "
        "apps.cli.main, apps.mcp.server, apps.http_door.door; "
        "print(sorted({m.split('.')[0] for m in sys.modules} & "
        "{'textual', 'rich'}))"
    )
    done = subprocess.run([sys.executable, "-c", code], cwd=HERE,
                          capture_output=True, text=True, check=True)
    assert done.stdout.strip() == "[]"


# Strings equal to a tool's name that mean something else: the jobs table's
# column `read` before 0.6.2.8.1, the job a message names, and the model
# servers' own `usage` field (the tokens a call took)
NOT_TOOLS = {
    # Literal home directory name. Prose and registry calls are still checked.
    ("paths.py", "system_prompts"),
    ("components/credentials/service.py", "mcp_servers"),
    ("components/jobs/store.py", "read_file"),
    ("components/mcp_servers/tool.py", "read_file"),
}
# Strings naming an argument only one component's tools take that mean
# something else: session/history's own `limit`, how many records
NOT_ARGUMENTS = {("protocol/messages.py", "limit")}
# Files that may name every part's tools, arguments and settings, and the
# assembly puts the parts together and reads their declarations.
NAMES_ALL = {"assembly.py"}


def texts(tree):
    """(line, string) for each string in a file's code, the parts of an
    f-string among them, and not its docstrings (words for a programmer)."""
    skipped = set()
    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        if (isinstance(body, list) and body and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)):
            skipped.add(id(body[0].value))
    for node in ast.walk(tree):
        if (isinstance(node, ast.Constant) and isinstance(node.value, str)
                and id(node) not in skipped):
            yield node.lineno, node.value


def declared():
    """Who declares what: tool → its component, an argument only one
    component's tools take → that component, a setting → the folder that
    declares it. Core's session fields (timeline.SWITCHABLE: what a switch
    changes, which the protocol's session/set takes) are shared, as an
    argument more than one component's tools take is: the settings of the
    same names are their defaults for a new session."""
    __import__("assembly")
    import importlib
    from core import timeline, tools

    owner = {
        name: (
            parts[1] if parts[0] == "components" else parts[0]
        )
        for name, entry in tools.TOOLS.items()
        for parts in (entry["fn"].__module__.split("."),)
    }
    taken = {}
    for name, entry in tools.TOOLS.items():
        schema = entry["schema"]["function"]["parameters"]
        for argument in schema.get("properties", {}):
            taken.setdefault(argument, set()).add(owner[name])
    arguments = {a: next(iter(o)) for a, o in taken.items() if len(o) == 1}
    setting_owner = {}
    for door in sorted(COMPONENTS):
        for setting in getattr(
            importlib.import_module(f"components.{door}"), "SETTINGS", ()
        ):
            setting_owner[setting.name] = door
    for setting in getattr(importlib.import_module("server"), "SETTINGS", ()):
        setting_owner[setting.name] = "server"
    for name in timeline.SWITCHABLE:
        setting_owner.pop(name, None)
    return owner, arguments, setting_owner


def tool_name_literals(tree):
    def is_name(node):
        return (isinstance(node, ast.Attribute) and node.attr == "name"
                and isinstance(node.value, ast.Name) and node.value.id == "call")

    def literals(node):
        if isinstance(node, ast.Constant):
            yield node
        elif isinstance(node, (ast.Tuple, ast.List, ast.Set)):
            for item in node.elts:
                yield from literals(item)

    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr in ("entry_of", "has_trait", "metadata_of") and node.args):
            yield from literals(node.args[0])
        elif isinstance(node, ast.Compare):
            left = node.left
            for op, right in zip(node.ops, node.comparators):
                if is_name(left):
                    if isinstance(op, (ast.In, ast.NotIn)) and isinstance(right, ast.Dict):
                        for key in right.keys:
                            yield from literals(key)
                    else:
                        yield from literals(right)
                if is_name(right):
                    yield from literals(left)
                left = right


@pytest.mark.parametrize("source, flagged", [
    ('call.name == "wait"', True),
    ('call.name in ("wait", "usage")', True),
    ('"wait" == call.name', True),
    ('data = {"wait": value}', False),
    ('tools.entry_of("wait")', True),
    ('text = "Use `wait` here."', True),
    ('call.name not in ["wait", "usage"]', True),
    ('call.name in {"wait", "usage"}', True),
    ('call.name in {"wait": a, "usage": b}', True),
    ('call.name not in {"wait": a}', True),
    ('call.name in {"wire": "wait"}', False),
    ('wire = {"wait": a}', False),
    ('reply["state"] == "wait"', False),
    ('"wait" in reply', False),
])
def test_tool_literal_scope(source, flagged):
    path = Path("components/files/example.py")
    wrong = foreign_names([(path, ast.parse(source))])
    assert bool(wrong) is flagged
    if flagged:
        assert any("wait" in problem for problem in wrong)


def test_no_file_names_another_components_tool_or_its_arguments():
    wrong = foreign_names(modules())
    assert not wrong, "\n".join(wrong)


def foreign_names(sources):
    # Design rule 4: a part's text naming another part's tool or setting
    # takes the name from that part's declaration (core's registry, a
    # setting's declaration), so no file holds the name itself: no string
    # equal to another component's tool, no text naming it (in backticks, or
    # as a word where it has an underscore) or an argument only its tools
    # take (in backticks), no code reading such an argument, no string
    # naming another box's setting. Arguments more than one component's
    # tools take (the agent's `reason`, `outside_sandbox`) are shared, and so
    # are core's session fields (timeline.SWITCHABLE); the settings engine
    # names settings it renamed or retired. The
    # faces, the client among them, still name tools and settings to show
    # them: the server sends a call's and an ask's parts at the app layer
    owner, own_arguments, setting_owner = declared()
    wrong = []
    for relative, tree in sources:
        if relative.parts[0] in ("apps", "client") or (
                relative.as_posix() in NAMES_ALL):
            continue
        here = (
            relative.parts[1]
            if relative.parts[0] == "components" and len(relative.parts) > 2
            else relative.parts[0]
        )
        mine = box(relative)
        tool_literals = set(tool_name_literals(tree))
        for node in ast.walk(tree):
            value = getattr(node, "value", None)
            # Single nouns double as wire fields. For them check explicit tool references
            # in prose below, and literals in registry calls or comparisons with call.name.
            if (isinstance(node, ast.Constant) and value in owner
                    and ("_" in value or node in tool_literals)
                    and owner[value] != here
                    and (node in tool_literals or (relative.as_posix(), value) not in NOT_TOOLS)):
                wrong.append(f"{relative}:{node.lineno}: {value!r}")
            key = read_argument(node)
            if key in own_arguments and own_arguments[key] != here:
                wrong.append(f"{relative}:{node.lineno}: args[{key!r}]")
        for line, text in texts(tree):
            for name, part in owner.items():
                if part == here or text == name:
                    continue
                if relative.as_posix() == "paths.py" and text == "mcp_servers.toml":
                    continue
                named = rf"`{name}`" + (rf"|\b{name}\b" if "_" in name else "")
                if re.search(named, text):
                    wrong.append(f"{relative}:{line}: names {name}")
            for name, part in own_arguments.items():
                if (part != here and f"`{name}`" in text
                        and (relative.as_posix(), name) not in NOT_ARGUMENTS):
                    wrong.append(f"{relative}:{line}: names `{name}`")
            for name, part in setting_owner.items():
                if (part != here and mine != "settings" and "_" in name
                        and re.search(rf"\b{name}\b", text)):
                    wrong.append(f"{relative}:{line}: names setting {name}")
    return wrong


# How a part reads text: a string compared to, looked for in or cut by
MATCHING = {"startswith", "endswith", "partition", "rpartition", "split",
            "rsplit", "removeprefix", "removesuffix", "find", "rfind",
            "index", "rindex", "count", "compile", "search", "match",
            "fullmatch", "sub", "findall", "finditer"}


# Wording, not a name: a word followed by a space or a colon (a record's
# type, a message's name or a status is one token)
PHRASE = re.compile(r"[A-Za-z]{2,}[ :]")
# Phrases looked for in what an outside program says, never ZERO's own:
# a model server's "too long" for a request past its context
OUTSIDE_WORDING = {
    ("components/context/hooks.py", "too long"),
    ("components/context/hooks.py", "input token count"),
}


def matched_strings(tree):
    """(line, phrase, its string) for each phrase (PHRASE) a file reads text
    by: compared with ==, !=, in or not in, or handed to a method that looks
    for it or cuts by it (MATCHING); a pattern's phrases are its literal
    runs."""
    for node in ast.walk(tree):
        found, pattern = [], False
        if isinstance(node, ast.Compare):
            found = [node.left, *node.comparators]
        elif isinstance(node, ast.Call):
            name = getattr(node.func, "attr", getattr(node.func, "id", ""))
            if name in MATCHING:
                found = list(node.args)
                pattern = getattr(node.func, "value", None) is not None and (
                    getattr(node.func.value, "id", "") == "re")
        for part in found:
            if not (isinstance(part, ast.Constant)
                    and isinstance(part.value, str)):
                continue
            # A pattern's wording is its literal runs
            pieces = (re.split(r"[()|\[\]{}*+?.\\^$]", part.value)
                      if pattern else [part.value])
            for piece in pieces:
                if PHRASE.search(piece):
                    yield part.lineno, piece, part.value


# The string methods that look for, cut or compare a piece of text
CUTS = {"startswith", "endswith", "removeprefix", "removesuffix", "replace",
        "split", "partition", "find", "index", "count"}


def compared_lists(tree):
    """The names of a file's lists it holds text against: an item compared,
    looked for or cut (`for prefix in LIST: text.startswith(prefix)`), the
    list itself handed to startswith or endswith, or tested with `in`."""
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.For) and isinstance(node.iter, ast.Name):
            item = getattr(node.target, "id", None)
            for inner in ast.walk(node):
                uses = []
                if (isinstance(inner, ast.Call)
                        and getattr(inner.func, "attr", "") in CUTS):
                    uses = [*inner.args, inner.func.value]
                elif isinstance(inner, ast.Compare):
                    uses = [inner.left, *inner.comparators]
                if any(getattr(use, "id", None) == item for use in uses):
                    found.add(node.iter.id)
        elif (isinstance(node, ast.Call)
                and getattr(node.func, "attr", "") in CUTS):
            found.update(arg.id for arg in node.args
                         if isinstance(arg, ast.Name))
        elif isinstance(node, ast.Compare):
            found.update(side.id for side in node.comparators
                         if isinstance(side, ast.Name))
    return found


def listed_strings(tree):
    """(line, phrase, its list's name) for each phrase in a list of strings a
    file names at its top and holds text against (compared_lists)."""
    compared = compared_lists(tree)
    for node in tree.body:
        if not (isinstance(node, ast.Assign)
                and isinstance(node.value, (ast.Tuple, ast.List))):
            continue
        name = getattr(node.targets[0], "id", "")
        if name not in compared:
            continue
        for part in node.value.elts:
            if (isinstance(part, ast.Constant) and isinstance(part.value, str)
                    and PHRASE.search(part.value)):
                yield part.lineno, part.value, name


# Reads of another part's wording a later checkpoint ends, each with it:
# (file, the list or phrase) → why it waits
LATER = {}


def declared_values():
    """The values the protocol declares for its fields (a choice's, such as
    session/search's `matched_by`): data, whatever words they hold."""
    from protocol.messages import MESSAGES

    found = set()

    def walk(schema):
        if isinstance(schema, dict):
            found.update(v for v in schema.get("enum", ()) if isinstance(v, str))
            for value in schema.values():
                walk(value)
        elif isinstance(schema, (list, tuple)):
            for value in schema:
                walk(value)

    walk(MESSAGES)
    return found


def test_no_part_reads_another_parts_wording():
    # Design rule 4: inside ZERO, parts pass data, not words: no file reads
    # text by a phrase (compares it, looks for it, cuts by it) that is
    # another box's wording, a string of its code, and not its own. A value
    # the protocol declares is data.
    data = declared_values()
    written, looked_for = {}, {}
    for relative, tree in modules():
        for _, text in texts(tree):
            written.setdefault(text, set()).add(box(relative))
        for _, _, source in matched_strings(tree):
            looked_for.setdefault(box(relative), set()).add(source)
    wrong = []
    for relative, tree in modules():
        if relative.as_posix() in NAMES_ALL:
            continue
        mine = box(relative)
        # Its own wording: its strings, less those it looks for
        own = [text for text, boxes in written.items() if mine in boxes
               and text not in looked_for.get(mine, ())]
        listed = [(line, wanted, name) for line, wanted, name
                  in listed_strings(tree)
                  if (relative.as_posix(), name) not in LATER]
        for line, wanted, _ in [*matched_strings(tree), *listed]:
            if wanted in data or (
                    (relative.as_posix(), wanted) in OUTSIDE_WORDING):
                continue
            others = {b for text, boxes in written.items() if wanted in text
                      for b in boxes if b != mine}
            if others and not any(wanted in text and text != wanted
                                  for text in own):
                wrong.append(f"{relative}:{line}: {wanted!r} is "
                             f"{', '.join(sorted(others))}'s wording")
    assert not wrong, "\n".join(wrong)


def read_argument(node):
    """The key of `args[...]` or `args.get(...)` (a call's arguments), or
    None."""
    if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant):
        base, key = node.value, node.slice.value
    elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
          and node.func.attr == "get" and node.args
          and isinstance(node.args[0], ast.Constant)):
        base, key = node.func.value, node.args[0].value
    else:
        return None
    name = base.attr if isinstance(base, ast.Attribute) else getattr(base, "id", "")
    return key if name in ("args", "arguments") else None


def test_the_tools_load_in_the_order_the_model_reads_them():
    # The assembly adds the components' tools in this order, and the system
    # prompt lists the tools so
    __import__("assembly")
    from core import tools

    assert list(tools.TOOLS) == TOOL_ORDER


# What puts ZERO together, and so fills its lists: the assembly and the
# entries that import it
ASSEMBLERS = {"assembly.py", "server/main.py", "doctor.py", "home_update.py"}


def test_importing_a_part_registers_nothing():
    # Design rule 3: what a component offers (its tools, notices, settings)
    # is declared once, to the assembly; importing every other file of
    # ZERO's fills no list, and the assembly fills each, every entry once
    import operating_system

    names = [
        ".".join(relative.with_suffix("").parts).removesuffix(".__init__")
        for relative, _ in modules()
        if relative.as_posix() not in ASSEMBLERS and operating_system.loadable(relative)
    ]
    code = (
        "import importlib, json, sys\n"
        f"for name in {names!r}:\n"
        "    importlib.import_module(name)\n"
        "import settings\n"
        "from core import attribution, entries, tools\n"
        "before = [sorted(tools.TOOLS), sorted(attribution.NOTICES),\n"
        "          [s.name for s in settings.SETTINGS], sorted(entries.SPECS)]\n"
        "import assembly\n"
        "after = [list(tools.TOOLS), sorted(attribution.NOTICES),\n"
        "         [s.name for s in settings.SETTINGS], sorted(entries.SPECS)]\n"
        "print(json.dumps([before, after]))\n"
    )
    done = subprocess.run([sys.executable, "-c", code], cwd=HERE,
                          capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    import json

    before, after = json.loads(done.stdout)
    assert before == [[], [], [], []]
    tools_added, senders, settings_added, entries_added = after
    assert tools_added == TOOL_ORDER
    assert senders == ["job", "session", "subagent"]
    assert len(settings_added) == len(set(settings_added))
    assert {"server_idle_minutes",
            "compact_at_tokens", "max_jobs"} <= set(settings_added)
    from components.attachments.entries import ENTRY_SPECS as attachment_specs
    from components.context.entries import ENTRY_SPECS as context_specs
    from components.media.entries import ENTRY_SPECS as media_specs
    from components.model.entries import ENTRY_SPECS as model_specs
    from components.projects.entries import ENTRY_SPECS as project_specs
    from components.skills.entries import ENTRY_SPECS as skill_specs
    from components.worktrees.entries import ENTRY_SPECS as worktree_specs
    from sessions.entries import ENTRY_SPECS as session_specs

    assert entries_added == sorted(
        spec.type for spec in (
            *attachment_specs, *context_specs, *media_specs,
            *model_specs, *project_specs, *skill_specs,
            *worktree_specs, *session_specs,
        )
    )


def test_core_never_names_a_registered_entry_type():
    from core.entries import SPECS

    found = []
    for file in sorted((HERE / "core").glob("*.py")):
        for node in ast.walk(ast.parse(file.read_text())):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                for type_name in SPECS:
                    if type_name in node.value:
                        found.append(f"{file.name}:{node.lineno}: {type_name}")
    assert not found, "\n".join(found)


def test_a_tool_declares_only_arguments_its_function_takes():
    # A call runs as the function with its arguments by name, so a
    # declared argument the function doesn't take fails when declared
    from core.prompts import Prompts
    from core.tools import tool

    def lookup(path: str):
        return path

    doc = Prompts("""# Tools
## lookup
Look
- `path` (string, required): A path.
- `depth` (integer, required): How deep.
""")
    try:
        tool(doc)(lookup)
    except ValueError as error:
        assert "depth" in str(error)
    else:
        raise AssertionError("an argument the function doesn't take")


def test_the_client_loads_no_part_of_the_harness_or_the_server():
    code = (
        "import sys; import apps.cli.main, apps.tui.app, client.launcher, "
        "zero.client, apps.mcp.server, apps.http_door.door, apps.http_door.main; "
        f"print(sorted({{m.split('.')[0] for m in sys.modules if m not in ('core', 'core.prompts')}} "
        f"& {set(HARNESS)!r}))"
    )
    done = subprocess.run([sys.executable, "-c", code], cwd=HERE, capture_output=True,
                          text=True, check=True)
    assert done.stdout.strip() == "[]"


def test_only_the_evals_server_loads_the_evals_own_code():
    # A ZERO shipped without dev/ still starts its server and its client
    code = (
        "import sys; import apps.cli.main, server.main, apps.tui.app, server.server; "
        "print('dev' in {m.split('.')[0] for m in sys.modules})"
    )
    done = subprocess.run([sys.executable, "-c", code], cwd=HERE, capture_output=True,
                          text=True, check=True)
    assert done.stdout.strip() == "False"


def test_a_zero_without_its_evals_and_tests_still_starts(tmp_path):
    # Start from the exact shipping inventory, without any checkout tools.
    shipped = tmp_path / "zero"
    for relative in shipped_files(HERE):
        (shipped / relative).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(HERE / relative, shipped / relative)
    code = (
        "import sys, apps.cli.main, server.main, assembly, server.server, "
        "apps.tui.app; "
        "help = server.main.parser().format_help(); "
        "print('dev' in {m.split('.')[0] for m in sys.modules}, "
        "'--eval' in help)"
    )
    done = subprocess.run([sys.executable, "-c", code], cwd=shipped,
                          capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "False False"


def test_nothing_outside_evalkit_names_the_evals_own_parts():
    # The exam room, the evals' profile and server live in dev/evalkit/ alone
    names = ("evalkit", "eval_options", "EVAL_MODES", "keep_sandbox",
             "out_of_view", "eval_runtime", "ScriptedModel")
    found = []
    for relative, tree in modules():
        for node in ast.walk(tree):
            name = named(node)
            if name and name.split(".")[0] in names:
                found.append(f"{relative}: {name}")
    assert found == []


def named(node):
    """The name a node of the source gives, if any: a variable, an
    attribute, an import, an argument or a keyword."""
    for field in ("id", "attr", "name", "arg"):
        value = getattr(node, field, None)
        if isinstance(value, str):
            return value
    return None


# A turn's outcomes only an older ZERO's logs hold, which a reader of logs
# still knows (format 1's cut-off turns)
OLDER_OUTCOMES = {"cut_off", "judge_refusals"}


def produced_outcomes():
    """The turn outcomes ZERO's parts produce, read from the code: a `Stop`'s
    (a hook's, the loop's), what the loop sets `outcome` to, and the
    server's repair of a turn cut off."""
    found = set()
    for _, tree in modules():
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and named(node.func) in (
                    "Stop", "repair_end")):
                strings = [a.value for a in node.args
                           if isinstance(a, ast.Constant)
                           and isinstance(a.value, str)]
                found.update(strings[:1])
            elif isinstance(node, ast.Assign):
                for target_node in node.targets:
                    names = (target_node.elts if isinstance(
                        target_node, ast.Tuple) else [target_node])
                    values = (node.value.elts if isinstance(
                        node.value, ast.Tuple) else [node.value])
                    for name, value in zip(names, values):
                        if (getattr(name, "attr", None) == "outcome"
                                and isinstance(value, ast.Constant)
                                and isinstance(value.value, str)):
                            found.add(value.value)
    return found


def test_every_turn_outcome_a_part_names_is_one_a_part_produces():
    from server import runtime
    named_outcomes = set(runtime.FAILED)
    produced = produced_outcomes()
    assert {"answered", "crashed", "broken_replies", "failed"} <= produced
    assert named_outcomes - produced - OLDER_OUTCOMES == set()


def test_only_connection_components_reach_custody():
    auth_boxes = {
        "home_update",
        "model", "model_service", "model_manifest",
        "mcp_servers", "mcp_servers_service",
        "credentials", "credentials_manifest", "credentials_service",
    }
    for name, allowed in MAY_IMPORT.items():
        if name not in auth_boxes:
            assert not allowed & {"custody", "credentials"}, name


def test_custody_uses_only_its_declared_dependencies():
    allowed = sys.stdlib_module_names | MAY_IMPORT["custody"] | {"cryptography", "httpx2"}
    for relative, tree in modules():
        if box(relative) != "custody":
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                assert all(alias.name.split(".")[0] in allowed for alias in node.names), relative
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    assert node.level == 1 and node.module in {"store", "oauth"}, relative
                else:
                    assert node.module.split(".")[0] in allowed, relative


def test_shipped_code_has_no_secret_substitution_or_scrubbing():
    from protocol.version import shipped_files

    retired = (
        "tool_boundary", "keep_stand_ins", "keeps_vault_stand_ins", "redact_entry",
        "stream_filters", "redact_key", "_key_pattern", "contains_key", "_request_bearer",
        "safe_model_details", "safe_error_text", "transform_text", "[redacted]", "⟦vault:", "keys.toml",
    )
    found = []
    for path in shipped_files():
        if path.suffix in (".py", ".js"):
            source = (HERE / path).read_text()
            found.extend((path, name) for name in retired if name in source)
    assert not found


def inline_prompt_lines(tree, *, tool_owner=True):
    """Check the syntax where model copy enters prompts and tool declarations."""
    def words(node):
        return [part for part in ast.walk(node)
                if isinstance(part, ast.Constant) and isinstance(part.value, str)
                and len(part.value.split()) > 1 and any(letter.isalpha() for letter in part.value)]

    def prompt_name(name):
        return any(word in name.lower().split("_") for word in ("system", "instructions", "prompt"))

    def check(node, *, multiline=False):
        for literal in words(node):
            # An XML envelope with fields alone has no prose.
            prose = re.sub(r"</?[\w:-]+(?:\s[^<>]*)?>|\{\w+\}", "", literal.value)
            if not any(letter.isalpha() for letter in prose):
                continue
            if not multiline or "\n" in literal.value or literal.end_lineno > literal.lineno:
                yield literal.lineno

    def returned_values(function):
        assignments = {}
        for item in ast.walk(function):
            if isinstance(item, (ast.Assign, ast.AnnAssign)) and item.value:
                targets = item.targets if isinstance(item, ast.Assign) else [item.target]
                for target in targets:
                    if isinstance(target, ast.Name):
                        assignments.setdefault(target.id, []).append(item.value)
        pending = [item.value for item in ast.walk(function)
                   if isinstance(item, ast.Return) and item.value]
        while pending:
            value = pending.pop()
            yield value
            for use in ast.walk(value):
                if isinstance(use, ast.Name) and isinstance(use.ctx, ast.Load):
                    pending.extend(assignments.pop(use.id, ()))

    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                name = ast.unparse(target).split(".")[-1]
                if prompt_name(name):
                    yield from check(node.value, multiline=True)
                if tool_owner and name.lower().endswith("description"):
                    yield from check(node.value)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if prompt_name(node.name):
                for value in returned_values(node):
                    yield from check(value, multiline=True)
            if tool_owner and (node.name.startswith("describe") or node.name == "description"):
                for value in returned_values(node):
                    yield from check(value)
        if isinstance(node, ast.Dict) and tool_owner:
            for key, value in zip(node.keys, node.values):
                if isinstance(key, ast.Constant) and key.value == "description":
                    yield from check(value)
        if isinstance(node, ast.Call):
            name = ast.unparse(node.func).split(".")[-1]
            is_tool = name in ("tool", "bind_tool", "found_tool")
            if is_tool:
                for argument in node.args:
                    yield from check(argument)
            for arg in node.keywords:
                if (is_tool and arg.arg not in ("summary", "traits", "metadata", "validate", "ready")
                        or arg.arg == "description" and name != "ArgumentParser"):
                    yield from check(arg.value)
                if arg.arg and prompt_name(arg.arg):
                    yield from check(arg.value, multiline=True)
            if name in ("root", "make", "write") and node.args and isinstance(node.args[0], ast.Constant):
                if node.args[0].value in ("system", "system_prompt"):
                    yield from check(node, multiline=True)


def test_system_and_tool_prose_belongs_in_prompt_documents():
    violations = set()
    for path, tree in modules():
        tool_owner = (path.stem in ("tool", "tools", "adapter", "connections", "transcribe")
                      or path.parts[:2] == ("apps", "mcp") or "apis" in path.parts
                      or path.stem == "features")
        for line in inline_prompt_lines(tree, tool_owner=tool_owner):
            violations.add(f"{path}:{line}")
    assert not violations, sorted(violations)


def test_prompt_prose_detection_covers_literals_and_parameter_descriptions():
    for source in (
        'SYSTEM_PROMPT = "First line.\\nSecond line."',
        'SYSTEM_BODY = "Read these facts.\\nThen choose."',
        'def system_prompt():\n    value = "First line.\\nSecond line."\n    return value',
        'def system_prompt():\n    data: str = "Use facts.\\nStay clear."\n    return data.strip()',
        'def describe_tool():\n    text = "Read a file."\n    return text',
        'def system_prompt(): return f"One {value}\\nTwo lines."',
        'entries.root("system_prompt", "system", text="Hello there.\\nMore text.")',
        '@tool("Runs a command.")\ndef run(): pass',
        '@tool(PROMPTS, path=("string", "Where to write"))\ndef put(): pass',
        'schema = {"description": "Start a new job."}',
        'def describe_tool(context): return "Run this command."',
    ):
        assert list(inline_prompt_lines(ast.parse(source))), source
    assert not list(inline_prompt_lines(ast.parse('def system_prompt(): return PROMPTS.text("identity")')))


HOST_MODULES = frozenset({
    "ctypes", "fcntl", "grp", "msvcrt", "platform", "psutil", "pty", "pwd", "resource",
    "termios", "winreg", "win32api", "win32process", "win32security", "win32gui",
})
HOST_ATTRIBUTES = frozenset({
    "sys.platform", "os.name", "sys.getwindowsversion", "socket.AF_UNIX", "socket.SO_PEERCRED",
    "socket.LOCAL_PEERCRED", "socket.LOCAL_PEERPID", "signal.SIGKILL", "signal.SIGWINCH",
    "signal.pidfd_send_signal", "select.poll", "select.epoll", "select.kqueue",
    "subprocess.CREATE_NEW_PROCESS_GROUP", "subprocess.STARTUPINFO", "subprocess.CREATE_NO_WINDOW",
    *(f"os.{name}" for name in """
        fchmod fchown getuid getgid geteuid getegid setuid setgid killpg setpgid fork
        posix_spawn posix_spawnp pidfd_open setsid waitid waitpid uname O_CLOEXEC O_NOFOLLOW
        O_DIRECTORY O_NONBLOCK add_dll_directory startfile getxattr setxattr
    """.split()),
})
HOST_TEXT = re.compile(r"(?<![A-Za-z0-9_])(?:/proc(?:/|\b)|/etc/os-release\b|systemctl\b|"
                       r"systemd-run\b|launchctl\b|AF_UNIX\b|SO_PEERCRED\b|ctypes\.windll\b)")


def host_operations(tree):
    aliases = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for item in node.names:
                aliases[item.asname or item.name.split(".")[0]] = item.name
        if isinstance(node, ast.ImportFrom) and node.module:
            for item in node.names:
                aliases[item.asname or item.name] = node.module + "." + item.name

    def forbidden(name):
        return name.partition(".")[0] in HOST_MODULES or name in HOST_ATTRIBUTES

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for item in node.names:
                if forbidden(item.name):
                    yield node.lineno, item.name
        elif isinstance(node, ast.ImportFrom):
            for item in node.names:
                name = f"{node.module}.{item.name}"
                if forbidden(name) or (item.name == "*" and node.module in {"os", "sys", "socket", "select"}):
                    yield node.lineno, name
        elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            owner = node.value.id
            name = f"{aliases.get(owner, owner)}.{node.attr}"
            if name in HOST_ATTRIBUTES or (owner in aliases and forbidden(name)):
                yield node.lineno, name
        elif isinstance(node, ast.Call) and node.args:
            if (isinstance(node.func, ast.Name) and node.func.id in {"getattr", "hasattr"}
                    and len(node.args) >= 2 and isinstance(node.args[0], ast.Name)
                    and isinstance(node.args[1], ast.Constant)):
                owner = node.args[0].id
                name = f"{aliases.get(owner, owner)}.{node.args[1].value}"
                if name in HOST_ATTRIBUTES or (owner in aliases and forbidden(name)):
                    yield node.lineno, name
            if isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                name = node.args[0].value
                endpoint = node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", "")
                if aliases.get(endpoint, endpoint).split(".")[-1] in {"__import__", "import_module"} and forbidden(name):
                    yield node.lineno, name
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if match := HOST_TEXT.search(node.value):
                yield node.lineno, match.group()


def test_only_operating_system_touches_the_os():
    wrong = [
        f"{relative}:{line} uses {operation}"
        for relative, tree in modules() if relative.parts[0] != "operating_system"
        for line, operation in host_operations(tree)
    ]
    assert not wrong, "\n".join(wrong)


def test_host_boundary_finds_disguised_imports_probes_and_paths():
    for source in (
        "import sys as machine\nprint(machine.platform)", "import os as host\nhost.name",
        "from platform import system as probe", "from socket import AF_UNIX as local",
        "getattr(os, 'O_NOFOLLOW', 0)", "import ctypes as c\nc.windll", "from fcntl import flock",
        "import importlib as imp\nimp.import_module('winreg')", "from importlib import import_module as load\nload('pwd')",
        "import msvcrt", "import grp", "import termios", "import pty", "socket.SO_PEERCRED",
        "open(f'/proc/{pid}/status')", "Path('/etc/os-release')", "run(['systemctl', '--user'])",
    ):
        assert list(host_operations(ast.parse(source))), source
    assert not list(host_operations(ast.parse("os.environ['PATH']\npath = '/processes'\nfiles.O_NOFOLLOW\nresource.text\ngetattr(resource, 'blob')")))
