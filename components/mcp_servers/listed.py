"""The MCP servers the user listed, in ZERO's home (paths.mcp_servers_file),
a table each, by the name its tools are offered under:

    file_format = 1

    [rea]
    command = "/home/me/.local/bin/rea"
    args = ["mcp"]
    call_seconds = 450

    [rea.env]
    JAVA_HOME = "/usr/lib/jvm/java-21-openjdk-amd64"

    [docs]
    url = "https://example.org/mcp"

    [docs.headers]
    Authorization = "Bearer …"

A server runs as a command ZERO starts (stdio: `command`, `args`, `env`,
`cwd`) or is reached at a `url` (Streamable HTTP, with `headers`). `tools`
names the tools offered, every one without it (Codex's enabled_tools);
`start_seconds` and `call_seconds` override the settings for this server
(Codex's startup_timeout_sec and tool_timeout_sec). A command's environment
is the MCP SDK's short list (HOME, LOGNAME, PATH, SHELL, TERM, USER) and the
entry's `env`, never the whole of ZERO's (Codex's, Hermes' and OpenClaw's
way).
Commands are read-only and without connections unless `outside_sandbox` is
true. Remote HTTP servers cannot be confined by ZERO.

Read leniently: what this ZERO can't use is named in a note (`zero doctor`,
`zero mcp list`) and the rest used; an entry it can't use at all is left
out. Written by one writer at a time (paths.changing), whole (write_whole),
an entry added at the end and one removed by its tables, so the user's other
lines and comments stay as they are.

An entry may be copied from another agent's list (`zero mcp add NAME --from
claude|codex`): Claude Code's ~/.claude.json and Codex's ~/.codex/config.toml.
"""

import dataclasses
import json
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

import paths

# mcp_servers.toml's format, a line at its top (paths.FILE_FORMAT_KEY)
FILE_FORMAT = 1
# A server's name prefixes its tools and fits the model API's character set.
NAME = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
NAME_RULE = "1 to 32 letters, digits, - or _"
RESERVED_NAMES = frozenset({paths.FILE_FORMAT_KEY})
# What an entry may hold, and the kind of each
STRINGS, PAIRS, NUMBER, TEXT = "strings", "pairs", "number", "text"
BOOLEAN = "boolean"
TRANSPORTS = ("stdio", "http", "sse")
AUTH_MODES = ("oauth",)
VAR_PATTERN = re.compile(r"\$\{([A-Za-z][A-Za-z0-9_]{0,119})\}")
OPENCODE_ENV_PATTERN = re.compile(r"\{env:([A-Za-z][A-Za-z0-9_]{0,119})\}")
OPENCODE_BRACE_REF = re.compile(r"\{(env|file):[^}]*\}")
FIELDS = {
    "command": TEXT, "args": STRINGS, "env": PAIRS, "cwd": TEXT,
    "url": TEXT, "headers": PAIRS, "transport": TEXT,
    "auth": TEXT, "oauth_scopes": STRINGS, "oauth_client_id": TEXT,
    "stateful": BOOLEAN, "tools": STRINGS,
    "start_seconds": NUMBER, "call_seconds": NUMBER, "idle_seconds": NUMBER,
    "outside_sandbox": BOOLEAN,
}
WHERE = "mcp_servers.toml"


@dataclass(frozen=True)
class Entry:
    """One MCP server as listed: a command ZERO starts, or a url."""

    name: str
    command: str | None = None
    args: tuple = ()
    env: dict = field(default_factory=dict)
    cwd: str | None = None
    url: str | None = None
    headers: dict = field(default_factory=dict)
    transport: str | None = None
    auth: str | None = None
    oauth_scopes: tuple = ()
    oauth_client_id: str | None = None
    stateful: bool = False
    # The tools offered, by the server's names for them; None: every one
    tools: tuple | None = None
    start_seconds: float | None = None
    call_seconds: float | None = None
    idle_seconds: float | None = None
    outside_sandbox: bool = False

    def __post_init__(self):
        effective = self.transport
        if effective is None:
            effective = "stdio" if self.command else "http"
        object.__setattr__(self, "transport", effective)

    @property
    def sandboxed(self):
        """Only a local command can be confined by this ZERO."""
        return self.transport == "stdio" and not self.outside_sandbox

    def where(self):
        """The command and its arguments, or the url, in a line."""
        if self.command:
            return " ".join([self.command, *self.args])
        return self.url

    def table(self):
        """The entry as its table in the file holds it, unset fields left
        out."""
        found = {
            "command": self.command, "args": list(self.args) or None,
            "env": dict(self.env) or None, "cwd": self.cwd,
            "url": self.url, "headers": dict(self.headers) or None,
            "transport": "sse" if self.transport == "sse" else None,
            "auth": self.auth,
            "oauth_scopes": list(self.oauth_scopes) or None,
            "oauth_client_id": self.oauth_client_id,
            "stateful": True if self.stateful else None,
            "tools": None if self.tools is None else list(self.tools),
            "start_seconds": self.start_seconds,
            "call_seconds": self.call_seconds,
            "idle_seconds": self.idle_seconds,
            "outside_sandbox": True if self.outside_sandbox else None,
        }
        return {k: v for k, v in found.items() if v is not None}

    def shown(self):
        """The entry for a reply: its values, with those of `env` and
        `headers` left out (tokens sit there), their names kept."""
        table = self.table()
        for secret in ("env", "headers"):
            if secret in table:
                table[secret] = sorted(table[secret])
        return {"name": self.name, "transport": self.transport,
                "sandboxed": self.sandboxed, **table}


def valid_name(name):
    """Whether `name` is a valid, non-reserved MCP server name."""
    return (
        isinstance(name, str)
        and NAME.fullmatch(name) is not None
        and name not in RESERVED_NAMES
    )


def referenced_vars(entry):
    """Variable names referenced as ${VAR} in an entry's env or headers."""
    found = set()
    for mapping in (entry.env, entry.headers):
        for value in (mapping or {}).values():
            if isinstance(value, str):
                found.update(VAR_PATTERN.findall(value))
    return found


def header_referenced_vars(entry):
    """Variable names referenced as ${VAR} in an entry's HTTP headers."""
    found = set()
    for value in (entry.headers or {}).values():
        if isinstance(value, str):
            found.update(VAR_PATTERN.findall(value))
    return found


@dataclass
class Listed:
    """The entries ZERO can use, in the file's order, and what it says of
    the rest (`notes`, a line each)."""

    entries: list
    notes: list

    def named(self, name):
        return next((e for e in self.entries if e.name == name), None)


def read(path=None):
    """The list as it stands; an empty one where there is no file."""
    path = path or paths.mcp_servers_file()
    try:
        text = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return Listed([], [])
    except OSError as error:
        return Listed([], [f"{WHERE}: can't be read ({error})"])
    return parse(text)


def parse(text):
    """A Listed from the file's text."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        return Listed([], [f"{WHERE} isn't TOML ZERO can read ({error}): no "
                           "MCP server is started"])
    notes = []
    found = data.pop(paths.FILE_FORMAT_KEY, FILE_FORMAT)
    if isinstance(found, int) and found > FILE_FORMAT:
        notes.append(paths.newer_note(WHERE, found, FILE_FORMAT))
    entries = []
    for name, table in data.items():
        entry, said = entry_of(name, table)
        notes += said
        if entry is not None:
            entries.append(entry)
    return Listed(entries, notes)


def entry_of(name, table):
    """(the Entry, [notes]) for one table; None where it can't be used."""
    where = f"{WHERE}, [{name}]"
    if not isinstance(table, dict):
        return None, [f"{WHERE}: `{name}` isn't a table, left out"]
    if not valid_name(name):
        return None, [f"{where}: its name isn't {NAME_RULE}, left out"]
    notes, values = [], {}
    unknown = [key for key in table if key not in FIELDS]
    if unknown:
        notes.append(paths.unknown_note(where, unknown))
    for key, kind in FIELDS.items():
        if key not in table:
            continue
        value = checked(table[key], kind)
        if value is None:
            notes.append(f"{where}: `{key}` isn't {kind_words(kind)}, left out")
            if key in ("command", "url", "transport", "auth"):
                return None, notes
            continue
        values[key] = value
    if bool(values.get("command")) == bool(values.get("url")):
        notes.append(f"{where}: it needs a command or a url, one of them; "
                     "left out")
        return None, notes
    transport = values.get("transport")
    if transport is not None:
        if transport not in TRANSPORTS:
            notes.append(
                f"{where}: `transport` must be one of {', '.join(TRANSPORTS)}, "
                "left out"
            )
            return None, notes
        if values.get("command") and transport != "stdio":
            notes.append(
                f"{where}: `transport` must be \"stdio\" for a command, left out"
            )
            return None, notes
        if values.get("url") and transport not in ("http", "sse"):
            notes.append(
                f"{where}: `transport` must be \"http\" or \"sse\" for a url, "
                "left out"
            )
            return None, notes
    auth = values.get("auth")
    if auth is not None:
        if auth not in AUTH_MODES:
            notes.append(
                f"{where}: `auth` must be one of {', '.join(AUTH_MODES)}, left out"
            )
            return None, notes
        if values.get("command"):
            notes.append(
                f"{where}: `auth` is only valid for a url server, left out"
            )
            return None, notes
    return Entry(
        name=name, command=values.get("command"),
        args=tuple(values.get("args", ())), env=values.get("env", {}),
        cwd=values.get("cwd"), url=values.get("url"),
        headers=values.get("headers", {}),
        transport=transport,
        auth=auth,
        oauth_scopes=tuple(values.get("oauth_scopes", ())),
        oauth_client_id=values.get("oauth_client_id"),
        stateful=values.get("stateful", False),
        tools=tuple(values["tools"]) if "tools" in values else None,
        start_seconds=values.get("start_seconds"),
        call_seconds=values.get("call_seconds"),
        idle_seconds=values.get("idle_seconds"),
        outside_sandbox=values.get("outside_sandbox", False),
    ), notes


def checked(value, kind):
    """The value as its kind takes it, or None."""
    if kind == TEXT:
        return value if isinstance(value, str) and value.strip() else None
    if kind == BOOLEAN:
        return value if isinstance(value, bool) else None
    if kind == STRINGS:
        ok = isinstance(value, list) and all(isinstance(v, str) for v in value)
        return list(value) if ok else None
    if kind == PAIRS:
        ok = isinstance(value, dict) and all(
            isinstance(v, str) for v in value.values())
        return dict(value) if ok else None
    ok = isinstance(value, (int, float)) and not isinstance(value, bool)
    return float(value) if ok and value > 0 else None


def kind_words(kind):
    return {TEXT: "a string", STRINGS: "a list of strings",
            PAIRS: "a table of strings", NUMBER: "a number above 0",
            BOOLEAN: "a boolean"}[kind]


def toml_value(value):
    """A value as TOML writes it: a JSON string or list of strings is a TOML
    one, a number as itself."""
    if isinstance(value, (str, list)):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return repr(value)


def entry_text(entry):
    """The entry's tables, as add writes them."""
    table = entry.table()
    lines = [f"[{entry.name}]"]
    lines += [f"{key} = {toml_value(value)}" for key, value in table.items()
              if not isinstance(value, dict)]
    for key, pairs in table.items():
        if isinstance(pairs, dict):
            lines.append(f"\n[{entry.name}.{key}]")
            lines += [f"{json.dumps(k)} = {toml_value(v)}"
                      for k, v in pairs.items()]
    return "\n".join(lines) + "\n"


def add(entry, path=None):
    """List a new server, at the end; ValueError for a name already listed
    or a file ZERO can't read."""
    if not valid_name(entry.name):
        raise ValueError(f"an MCP server's name is {NAME_RULE}")
    path = Path(path or paths.mcp_servers_file())
    with paths.changing(path):
        text = path.read_text(encoding="utf-8") if path.exists() else ""
        try:
            data = tomllib.loads(text)
        except tomllib.TOMLDecodeError as error:
            raise ValueError(f"{WHERE} isn't TOML ZERO can read ({error}); "
                             "fix it first") from None
        if entry.name in data:
            raise ValueError(f"an MCP server named {entry.name} is listed "
                             "already; remove it first")
        if not text.strip():
            text = f"{paths.FILE_FORMAT_KEY} = {FILE_FORMAT}\n"
        new_text = text.rstrip("\n") + "\n\n" + entry_text(entry)
        try:
            tomllib.loads(new_text)
        except tomllib.TOMLDecodeError as error:
            raise ValueError(f"{WHERE} entry for {entry.name} is not valid TOML ({error})") from None
        paths.write_whole(path, new_text, mode=0o600)


def remove(name, path=None):
    """Take a server off the list, its tables only; LookupError where it
    isn't listed."""
    path = Path(path or paths.mcp_servers_file())
    with paths.changing(path):
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            raise LookupError(f"no MCP server named {name} is listed") from None
        kept, found = [], False
        for header, piece in pieces(text):
            if header is not None and table_name(header) == name:
                found = True
                continue
            kept.append(piece)
        if not found:
            raise LookupError(f"no MCP server named {name} is listed")
        paths.write_whole(path, "".join(kept).rstrip("\n") + "\n")


def pieces(text):
    """The file's text in pieces, each a table with the lines under it: the
    top-level lines first (header None)."""
    found, header, lines = [], None, []
    for line in text.splitlines(keepends=True):
        if line.lstrip().startswith("["):
            found.append((header, "".join(lines)))
            header, lines = line.strip(), []
        lines.append(line)
    found.append((header, "".join(lines)))
    return found


def table_name(header):
    """The server a table's header belongs to: `[rea]` and `[rea.env]`
    both rea's."""
    inside = header.strip("[] ")
    return inside.split(".", 1)[0].strip().strip('"')


# ------------------------------------------------------ other agents' lists


def claude_file():
    """Claude Code's own file, whose `mcpServers` are the user's servers."""
    return Path.home() / ".claude.json"


def codex_file():
    return Path.home() / ".codex" / "config.toml"


def opencode_file():
    return Path.home() / ".config" / "opencode" / "opencode.json"


def _credential_notes(entry):
    names = sorted(referenced_vars(entry))
    if not names:
        return []
    joined = ", ".join(names)
    return [
        f"needs credential {joined} saved for mcp:{entry.name} "
        f"(zero mcp secret set {entry.name} <VAR> or the credentials tool)"
    ]


def from_claude(name, path=None, *, source_name=None):
    """(the Entry, [notes]) copied from Claude Code's user list."""
    path = Path(path or claude_file())
    lookup = source_name or name
    try:
        servers = json.loads(path.read_text(encoding="utf-8")).get("mcpServers") or {}
    except (OSError, ValueError) as error:
        raise LookupError(f"Claude Code's list, {path}, can't be read "
                          f"({error})") from None
    table = servers.get(lookup)
    if not isinstance(table, dict):
        raise LookupError(not_there("Claude Code's", path, lookup, servers))
    notes = []
    copied = {key: table[key] for key in ("command", "args", "env", "url",
                                          "headers", "cwd") if key in table}
    kind = table.get("type")
    if kind == "sse":
        copied["transport"] = "sse"
    elif kind in ("http", "streamable-http", "streamableHttp"):
        copied["transport"] = "http"
    elif kind == "stdio" and "command" in copied:
        copied["transport"] = "stdio"
    entry, said = copy_of(name, copied, notes)
    return entry, said + _credential_notes(entry)


def from_codex(name, path=None, *, source_name=None):
    """(the Entry, [notes]) copied from Codex's config.toml."""
    path = Path(path or codex_file())
    lookup = source_name or name
    try:
        servers = tomllib.loads(path.read_text(encoding="utf-8")).get("mcp_servers") or {}
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise LookupError(f"Codex's list, {path}, can't be read ({error})"
                          ) from None
    table = servers.get(lookup)
    if not isinstance(table, dict):
        raise LookupError(not_there("Codex's", path, lookup, servers))
    renamed = {"http_headers": "headers", "startup_timeout_sec": "start_seconds",
               "tool_timeout_sec": "call_seconds", "enabled_tools": "tools"}
    copied = {renamed.get(key, key): value for key, value in table.items()
              if key in FIELDS or key in renamed}
    env = dict(copied.get("env") or {})
    headers = dict(copied.get("headers") or {})
    bearer_var = table.get("bearer_token_env_var")
    if isinstance(bearer_var, str) and bearer_var.strip():
        headers["Authorization"] = f"Bearer ${{{bearer_var.strip()}}}"
    env_headers = table.get("env_http_headers")
    if isinstance(env_headers, dict):
        for header, var in env_headers.items():
            if isinstance(header, str) and isinstance(var, str) and var.strip():
                headers[header] = f"${{{var.strip()}}}"
    env_vars = table.get("env_vars")
    if isinstance(env_vars, list):
        for var in env_vars:
            if isinstance(var, str) and var.strip():
                env[var.strip()] = f"${{{var.strip()}}}"
    if env:
        copied["env"] = env
    if headers:
        copied["headers"] = headers
    scopes = table.get("scopes")
    if isinstance(scopes, list) and all(isinstance(s, str) for s in scopes):
        copied["auth"] = "oauth"
        copied["oauth_scopes"] = list(scopes)
    notes = []
    if table.get("enabled") is False:
        notes.append("Codex has it turned off")
    entry, said = copy_of(name, copied, notes)
    return entry, said + _credential_notes(entry)


def _translate_opencode_refs(mapping):
    """Translate OpenCode {env:VAR} references to ${VAR} without reading host env."""
    translated = {}
    for key, value in mapping.items():
        if not isinstance(value, str):
            translated[key] = value
            continue
        replaced = OPENCODE_ENV_PATTERN.sub(r"${\1}", value)
        if OPENCODE_BRACE_REF.search(replaced):
            raise LookupError(
                "OpenCode {file:...} or unsupported {env:...} references cannot be "
                "copied directly; replace them with ${VAR} placeholders."
            )
        translated[key] = replaced
    return translated


def from_opencode(name, path=None, *, source_name=None):
    """(the Entry, [notes]) copied from OpenCode's opencode.json."""
    path = Path(path or opencode_file())
    lookup = source_name or name
    try:
        servers = json.loads(path.read_text(encoding="utf-8")).get("mcp") or {}
    except (OSError, ValueError) as error:
        raise LookupError(f"OpenCode's list, {path}, can't be read "
                          f"({error})") from None
    table = servers.get(lookup)
    if not isinstance(table, dict):
        raise LookupError(not_there("OpenCode's", path, lookup, servers))
    notes = []
    copied = {}
    kind = table.get("type")
    if kind == "local" or (kind is None and "command" in table):
        command = table.get("command")
        if isinstance(command, list) and command and all(isinstance(part, str) for part in command):
            copied["command"] = command[0]
            if len(command) > 1:
                copied["args"] = command[1:]
        elif isinstance(command, str):
            copied["command"] = command
        if isinstance(table.get("environment"), dict):
            copied["env"] = _translate_opencode_refs(table["environment"])
        if isinstance(table.get("cwd"), str):
            copied["cwd"] = table["cwd"]
    elif kind == "remote" or (kind is None and "url" in table):
        if "url" in table:
            copied["url"] = table["url"]
        if isinstance(table.get("headers"), dict):
            copied["headers"] = _translate_opencode_refs(table["headers"])
        oauth_cfg = table.get("oauth")
        if oauth_cfg is True:
            copied["auth"] = "oauth"
        elif isinstance(oauth_cfg, dict):
            copied["auth"] = "oauth"
            client_id = oauth_cfg.get("clientId") or oauth_cfg.get("client_id")
            if isinstance(client_id, str) and client_id.strip():
                copied["oauth_client_id"] = client_id.strip()
            raw_scopes = oauth_cfg.get("scope") or oauth_cfg.get("scopes")
            if isinstance(raw_scopes, str) and raw_scopes.strip():
                copied["oauth_scopes"] = raw_scopes.split()
            elif isinstance(raw_scopes, list) and all(isinstance(s, str) for s in raw_scopes):
                copied["oauth_scopes"] = list(raw_scopes)
    if table.get("enabled") is False:
        notes.append("OpenCode has it turned off")
    entry, said = copy_of(name, copied, notes)
    return entry, said + _credential_notes(entry)


AGENTS = {"claude": from_claude, "codex": from_codex, "opencode": from_opencode}


def not_there(whose, path, name, servers):
    names = ", ".join(sorted(servers)) or "none"
    return (f"{whose} list, {path}, has no MCP server named {name} (it has: "
            f"{names})")


def copy_of(name, table, notes):
    entry, said = entry_of(name, table)
    if entry is None:
        raise LookupError("; ".join(said) or f"{name} can't be copied")
    return entry, notes + said


def from_agent(agent, name, *, source_name=None):
    """(the Entry, [notes]) copied from `agent`'s list ("claude", "codex",
    "opencode"); LookupError where it isn't there or can't be read."""
    if agent not in AGENTS:
        raise LookupError(f"ZERO copies from {', '.join(AGENTS)}, not {agent!r}")
    if not valid_name(name):
        raise LookupError(f"an MCP server's name in ZERO is {NAME_RULE}")
    return AGENTS[agent](name, source_name=source_name)


def resolve_add_request(request):
    """Build and validate `(Entry, notes)` from an `mcp/add` or `add_mcp_server` payload."""
    name = request.get("name")
    if not valid_name(name):
        raise ValueError(f"an MCP server's name is {NAME_RULE}")
    idle_seconds = None
    if request.get("idle_seconds") is not None:
        idle_seconds = checked(request["idle_seconds"], NUMBER)
        if idle_seconds is None:
            raise ValueError("idle_seconds is a number above 0")
    notes = []
    agent = request.get("from")
    if agent is None:
        agent = request.get("from_agent")
    if agent is not None:
        source_name = request.get("source_name")
        if source_name is not None and not isinstance(source_name, str):
            raise ValueError("source_name is a string")
        try:
            entry, notes = from_agent(str(agent), name, source_name=source_name)
        except LookupError as error:
            raise ValueError(str(error)) from None
        narrowed = request.get("tools")
        if narrowed is not None:
            if checked(narrowed, STRINGS) is None:
                raise ValueError("tools is a list of strings")
            entry = dataclasses.replace(entry, tools=tuple(narrowed))
        if request.get("outside_sandbox") is not None:
            value = request["outside_sandbox"]
            if not isinstance(value, bool):
                raise ValueError("outside_sandbox is a boolean")
            entry = dataclasses.replace(entry, outside_sandbox=value)
        if request.get("stateful") is not None:
            value = request["stateful"]
            if not isinstance(value, bool):
                raise ValueError("stateful is a boolean")
            entry = dataclasses.replace(entry, stateful=value)
        if idle_seconds is not None:
            entry = dataclasses.replace(entry, idle_seconds=idle_seconds)
        return entry, notes
    table = {key: request[key] for key in FIELDS if request.get(key) is not None}
    entry, said = entry_of(name, table)
    if entry is None:
        raise ValueError("; ".join(said))
    return entry, notes + said
