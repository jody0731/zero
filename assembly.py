"""The assembly: declarative component discovery and session/service composition.

Each component declares its manifest once (`components/*/manifest.py`), and the
assembly discovers every manifest in `(manifest.order, manifest.name)` order
without hardcoding component tables. Importing a component registers nothing
(design rule 3); importing this module fills the core registries (`entries`,
`settings`, `timeline`, `tools`, `attribution`) once from the discovered
manifests.
"""

import hashlib
import importlib
import json
from collections.abc import Mapping
from functools import wraps
from pathlib import Path

import settings
from core import attribution, entries, prompts, timeline, tools
from core.asking import PARK
from core.components import ComponentManifest, ServiceBuild, SessionBuild
from core.loop import Session
from server import SETTINGS as SERVER_SETTINGS
from sessions.entries import ENTRY_SPECS as SESSION_ENTRIES
from sessions.log import Log, fresh_log
from settings import LiveSettings

HERE = Path(__file__).resolve().parent


def check_integrations():
    """During installation only, load the libraries deferred until first use."""
    import bs4
    import markdownify
    import mcp.client.stdio
    import mcp.client.sse
    import mcp.client.streamable_http
    import openai.types.chat
    import openai.types.responses


def _discover(root=HERE):
    """Discover `(manifest, module, folder, package)` sorted by `(order, name)`."""
    parent = Path(root) / "components"
    found = []
    if parent.is_dir():
        for path in sorted(parent.glob("*/manifest.py")):
            folder = path.parent
            if folder.name.startswith((".", "_")):
                continue
            package = f"components.{folder.name}"
            module = importlib.import_module(f"{package}.manifest")
            manifest = getattr(module, "MANIFEST", None)
            if not isinstance(manifest, ComponentManifest):
                raise TypeError(f"{path} must export MANIFEST: ComponentManifest")
            found.append((manifest, module, folder, package))
    found.sort(key=lambda item: (item[0].order, item[0].name))
    return tuple(found)


_DISCOVERED = _discover()
MANIFESTS = tuple(manifest for manifest, _, _, _ in _DISCOVERED)

entries.add(
    *SESSION_ENTRIES,
    *(spec for manifest in MANIFESTS for spec in manifest.entries),
)
settings.add(
    *(setting for manifest in MANIFESTS for setting in manifest.settings),
    *SERVER_SETTINGS,
)
for _setting in settings.SETTINGS:
    if _setting.switchable:
        timeline.add_switchable(
            _setting.name,
            _setting.aliases,
            model_visible=_setting.model_visible,
            none_default=_setting.default if _setting.none_means_default else None,
        )

PROMPT_DOCUMENTS = {"core": prompts.PROMPTS}
for _manifest, _module, _folder, _package in _DISCOVERED:
    if (_folder / "prompts.md").is_file():
        _document = importlib.import_module(f"{_package}.prompts").PROMPTS
        PROMPT_DOCUMENTS[_document.owner] = _document
    _register = getattr(_module, "register", None)
    if callable(_register):
        _register()
    if (_folder / "tool.py").is_file():
        _tool_mod = importlib.import_module(f"{_package}.tool")
        _declared_tools = getattr(_tool_mod, "TOOLS", ())
        if _declared_tools:
            tools.add(*_declared_tools)
        _senders = getattr(_tool_mod, "NOTICE_SENDERS", None)
        if _senders:
            attribution.add_notice_senders(_senders)

prompts.register(PROMPT_DOCUMENTS.values())
for _owner, _document in PROMPT_DOCUMENTS.items():
    for _name in _document.tools:
        if tools.TOOLS.get(_name, {}).get("prompts") is not _document:
            raise ValueError(f"Unbound tool {_owner}/{_name}")

# Only the offline home updater consumes this map. Call lookup uses current names.
GRANT_TOOL_RENAMES = {
    "bash": "run_command", "write": "write_file", "edit": "edit_file",
    "read_file_part": "read_file", "inspect_file": "read_file",
    "read_skill": "skills", "glob_skills": "skills", "grep_skills": "skills", "write_skill": "skills",
    "grep_tools": "search_tools", "read_tool_schema": "search_tools", "query_tools": "search_tools",
    "board_read": "board", "board_post": "board",
    "add_mcp_server": "mcp_servers", "mcp_resource": "read_mcp_resource", "mcp_prompt": "get_mcp_prompt",
    "manage_subagents": "subagents", "send_message": "message",
    "web_search": "search_web", "web_fetch": "fetch_url", "session_search": "search_sessions",
    "ask_user": "ask",
}
# A pin authorizes a whole tool. Incomplete sets of former actions cannot grant the new one.
REQUIRED_TOOL_PINS = {
    "skills": {"read_skill", "write_skill", "glob_skills", "grep_skills"},
    "read_file": {"read_file", "read_file_part", "inspect_file"},
    "board": {"board"},
    "search_tools": {"grep_tools", "read_tool_schema"},
}
RETIRED_TOOL_PINS = {"propose_plan", "add_mcp_server"}


DEFAULT_LIMITS = settings.default_limits()


def _manifest_attr(name):
    """Return the first attribute named `name` exported by a discovered manifest."""
    for _, module, _, _ in _DISCOVERED:
        if hasattr(module, name):
            return getattr(module, name)
    return None


DEFAULT_ASK = _manifest_attr("ask_user")


def mode_rows():
    """Return the declared permission mode rows for apps and the server."""
    rows = _manifest_attr("mode_rows")
    return rows() if callable(rows) else []


def network_rows():
    """Return the declared network rows for apps and the server."""
    rows = _manifest_attr("network_rows")
    return rows() if callable(rows) else []


def doctor_checks(workspace=None):
    """Run each manifest check in order, within the isolated doctor process."""
    return [record for manifest in MANIFESTS if manifest.doctor is not None
            for record in manifest.doctor(workspace)]


@prompts.for_session
def prefix_mark(session):
    """Fingerprint the active system templates, pinned opening and exposed tool schemas."""
    context = session.tool_context
    initial = session.prefix_tools or tools.prefix_inputs(context)
    system = [PROMPT_DOCUMENTS[owner].effective(name).system.get(name) if owner in PROMPT_DOCUMENTS else None
              for owner, name in (*session.system_blocks, *initial["system_blocks"])]
    declarations = [
        tools.TOOLS[name]["prompts"].effective(name).templates.get(name) if name in tools.TOOLS else None
        for name in initial["names"]
    ]
    values = [render(session) for render in context.get("prefix_values", ())]
    # The rendered opening stays pinned. A changed notice template affects
    # the next timeline projection even if all system and tool text agrees.
    notices = {(doc.key + "." + name): edit.notices[name]
               for doc in PROMPT_DOCUMENTS.values()
               for name, edit in doc.edits().selected.items()
               if name in edit.notices and edit.notices[name] != doc.notices[name]}
    prefix = (system, session.opening_text, declarations, initial["values"], values, notices)
    return hashlib.sha256(json.dumps(prefix, sort_keys=True).encode()).hexdigest()


def session_prompts(build):
    @wraps(build)
    def assemble(*args, **options):
        shipped = getattr(options.get("instructions"), "shipped_soul", False)
        if options.get("_preview") and prompts.active_documents.get() is not None:
            return build(*args, **options)
        with prompts.using(prompts.snapshot(shipped=shipped)):
            return build(*args, **options)
    return assemble


@session_prompts
def make_session(
    model,
    folder=None,
    mode=None,
    ask=DEFAULT_ASK,
    limits=None,
    workspace=None,
    log=None,
    *,
    network=None,
    **options,
):
    """Build a session by running component prepare, hook, and after phases."""
    if workspace is None:
        raise ValueError("a session needs a workspace")
    if not isinstance(limits, LiveSettings):
        limits = LiveSettings(fixed=limits)
    if log is None and folder is None:
        raise ValueError("a session needs its log, or a folder to start one in")
    session_log = log if log is not None else fresh_log(folder, model)
    initial_settings = dict(options.pop("_initial_settings", {}))
    if mode is None:
        mode = settings.DEFAULTS["mode"]
    if network is None:
        network = initial_settings.get("network")
    if network is None:
        network = "off" if options.get("confinement") else settings.DEFAULTS["network"]
    for setting in settings.SETTINGS:
        if setting.switchable and setting.name in options:
            initial_settings[setting.name] = options[setting.name]
    ask_policy = options.get("ask_policy") or "park_for_user"
    initial_settings["ask_policy"] = ask_policy
    build = SessionBuild(
        model=model,
        mode=mode,
        network=network,
        runs_as=mode,
        server=None,
        resolved=None,
        limits=limits,
        log=session_log,
        workspace=workspace,
        ask=ask,
        options=dict(options),
        settings=initial_settings,
        tool_context={"limits": limits, "ask_policy": ask_policy},
    )
    if options.get("tools") is not None:
        build.tool_context["allowed_tools"] = frozenset(options["tools"])
        build.settings["tools"] = list(options["tools"])
    for manifest in MANIFESTS:
        if manifest.prepare_session is not None:
            manifest.prepare_session(build)
    for manifest in MANIFESTS:
        if manifest.session_hooks is not None:
            build.hooks.extend(manifest.session_hooks(build))
    session = Session(
        build.state["llm"],
        build.hooks,
        build.state.get("system_prompt", ""),
        session_log,
        build.settings,
        tool_context=build.tool_context,
        rebuild=build.state.get("rebuild_system_prompt"),
        prefix_mark=lambda: prefix_mark(session),
        fallback=build.state.get("fallback"),
        tool_namespace_for=build.state.get("tool_namespace_for"),
        primary_name=build.model,
    )
    for manifest in MANIFESTS:
        if manifest.after_session is not None:
            manifest.after_session(session, build)
    return session


def _logged_switches(log):
    head = log.first_record()
    if head is None or not entries.has(head.entry, "header"):
        return {}
    return log.running_with()


def server_session(paths, sid, info, log=None, ask=PARK, config=None, **options):
    """Build a server-hosted session with live limits and logged switches."""
    log = log if log is not None else Log(paths.sessions / f"{sid}.jsonl")
    config = config or (lambda: settings.DEFAULTS)
    now = config()
    logged = _logged_switches(log)
    raw_pins = info.get("pins")
    if isinstance(raw_pins, str):
        try:
            pins_data = json.loads(raw_pins)
        except ValueError:
            pins_data = {}
    elif isinstance(raw_pins, dict):
        pins_data = raw_pins
    else:
        pins_data = {}
    actor = info.get("commissioned_by")
    if isinstance(actor, str):
        actor = json.loads(actor)
    if actor is None:
        actor = attribution.actor_from_source(info.get("source", "user"))
    autonomous = info.get("started_by") == "zero" or not attribution.is_user_actor(actor)
    route = options.get("ask_policy") or pins_data.get("ask_policy")
    unattended = options.get("unattended", autonomous and not route)
    switch_pins = pins_data.get("switches")
    if not isinstance(switch_pins, Mapping):
        switch_pins = {}
    raw_pending = info.get("switch")
    if isinstance(raw_pending, str):
        try:
            pending_switches = json.loads(raw_pending)
        except ValueError:
            pending_switches = {}
    elif isinstance(raw_pending, Mapping):
        pending_switches = raw_pending
    else:
        pending_switches = {}
    if not isinstance(pending_switches, Mapping):
        pending_switches = {}
    logged_explicit = {}
    for record in log.branch():
        if timeline.is_switch(record):
            to_map = record.entry.get("to")
            if isinstance(to_map, Mapping):
                for key, val in to_map.items():
                    logged_explicit[key] = val
    initial_settings = {}
    explicit_settings = {}
    for setting in settings.SETTINGS:
        if not setting.switchable:
            continue
        is_explicit = False
        if setting.name in options:
            value = options[setting.name]
            is_explicit = True
        elif setting.name in info and (
            info[setting.name] is not None or setting.unset_means is not None
        ):
            value = info[setting.name]
            is_explicit = True
        elif setting.name in pending_switches and (
            pending_switches[setting.name] is not None or setting.unset_means is not None
        ):
            value = pending_switches[setting.name]
            is_explicit = True
        elif setting.name in logged_explicit and (
            logged_explicit[setting.name] is not None or setting.unset_means is not None
        ):
            value = logged_explicit[setting.name]
            is_explicit = True
        elif setting.name in switch_pins and (
            switch_pins[setting.name] is not None or setting.unset_means is not None
        ):
            value = switch_pins[setting.name]
            is_explicit = True
        elif setting.name in logged:
            value = logged[setting.name]
        elif setting.name == "network" and unattended:
            value = setting.default
        else:
            value = now.get(setting.name, setting.default)
        if value is None and setting.none_means_default:
            value = setting.default
        initial_settings[setting.name] = value
        if is_explicit:
            explicit_settings[setting.name] = value
    limits = LiveSettings(config, fixed=options.pop("limits", {}))
    pin_options = {
        key: pins_data[key]
        for key in (
            "writable_paths", "budget_weighted_tokens", "timeout_seconds",
            "managed_worktree", "model_pin", "effort_pin", "ask_policy", "frame", "tools", "agent_workspace",
        )
        if key in pins_data and key not in options
    }
    if isinstance(pins_data.get("skills"), list) and "declarative_skills" not in options:
        pin_options["declarative_skills"] = tuple(pins_data["skills"])
    merged = {
        "workspace": Path(info["workspace"]),
        "network": initial_settings.get("network"),
        "unattended": unattended,
        "autonomous": autonomous,
        "_preview": info.get("_preview", False),
        "on_a_server": True,
        "confinement": info.get("confinement"),
        "_resuming": info.get("_resuming", False),
        "_turn_model": info.get("_turn_model"),
        "_info": info,
        "_initial_settings": initial_settings,
        **pin_options,
        **options,
        "control_paths": paths.control,
        "session_id": sid,
    }
    session = make_session(
        info["model"],
        log=log,
        mode=info.get("mode"),
        ask=ask,
        limits=limits,
        **merged,
    )
    session.tool_context["explicit_settings"] = explicit_settings
    # A server carries it: notices and messages reach its running turn.
    session.tool_context["on_a_server"] = True
    return session


def server_session_maker(paths, config, limits=None):
    """How the server makes a session over `config()`, with optional `limits`."""
    return ServerSessionMaker(paths, config, {"limits": limits} if limits else {})


class ServerSessionMaker:
    """Session maker that keeps each session's scratch folder while running."""

    def __init__(self, paths, config, options):
        self.paths = paths
        self.config = config
        self.options = options
        self.scratches = {}

    def __call__(self, sid, info, log=None, ask=PARK):
        return server_session(
            self.paths,
            sid,
            info,
            log,
            ask,
            config=self.config,
            scratch=self.scratch_for(sid),
            **self.options,
        )

    def scratch_for(self, sid):
        """The session's scratch folder, marked with this server's home."""
        if sid not in self.scratches:
            make_scratch = _manifest_attr("make_scratch")
            self.scratches[sid] = (
                make_scratch(self.paths.home) if callable(make_scratch) else None
            )
        return self.scratches[sid]

    def forget(self, sid):
        """Release a deleted session's scratch folder."""
        self.scratches.pop(sid, None)


def services(config, **options):
    """Instantiate every component service declared in the discovered manifests."""
    build = ServiceBuild(
        config=config,
        limits=LiveSettings(config),
        options=dict(options),
    )
    created = []
    for manifest in MANIFESTS:
        if manifest.service is None:
            continue
        service = manifest.service(build)
        if service is None:
            continue
        created.append(service)
        build.services[service.name] = service
        build.services.setdefault(manifest.name, service)
    return created
