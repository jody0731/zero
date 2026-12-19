"""The CLI's meaning of lines and keys; no terminal needed to drive it.

`SessionInput` is the session in view: what a line, Ctrl+C or Ctrl+D does
there, over the session's state (client/session_state.py). The functions below
it decide what the CLI shows around it: the slash commands and help, an ask's
box, the status and progress lines, the mode Shift+Tab steps to, /model's
choices, and the settings view's text. The session list's pieces are
client/session_list.py's, the plain texts client/render.py's.
"""

import os
import shlex
import time
from pathlib import Path

import settings
from apps.tui import keybindings
from client import render
from client.session_list import short_path, workspace_root
from client.session_state import SessionState
from client.commands import COMMANDS, INIT

# Typed alone, these leave the session as Ctrl+D does
LEAVE = ("exit", "quit", "/bye")
WAITING = "Nothing is running: a question is waiting. Answer it, or type a message."
# How long after the last keystroke an ask's box may take the input's place
BOX_DELAY_SECONDS = 1.0


def help_topics(overrides=None):
    """The current shortcuts and command catalog, next to the workbench guide."""
    bound = keybindings.current_keys(overrides)
    return {
        "Guide": (
            ("Send or steer",
             "Send a message to start a turn or steer the active one. "
             "A follow-up waits for the answer. Turn on Queue messages in Settings → Defaults "
             "to wait every time. A backslash just before the send key starts a new line."),
            ("Sessions",
             "Switch sessions to move between conversations. Your draft stays with its session "
             "in this window. Turns and background jobs continue when you close the terminal."),
            ("Inspect work",
             "Open /agents for this session’s tree, /boards for shared posts and /jobs for task output. "
             "Use 1, 2 and 3 to switch. /orchestration opens the library of Python workflows."),
            ("Review",
             "Scroll up for earlier messages. Click a command to open its output. "
             "Select text to copy it. PgUp and PgDn scroll long approval details."),
            ("Settings",
             "/mode, /model and /cd take effect next turn. /settings has session and default "
             "options, terminal appearance, model connections, key bindings and limits."),
        ),
        "Shortcuts": [(keybindings.shown(keys), keybindings.ACTIONS[key].what) for key, keys in bound.items()],
        "Commands": list(COMMANDS.items()),
    }


def merge_attachments(*groups):
    """Stage one copy of each attachment, keeping the first occurrence."""
    staged = {}
    for group in groups:
        for item in group:
            staged.setdefault(item["attachment_id"], item)
    return list(staged.values())


class ComposerSends:
    """The outstanding sends of one composer and the drafts returned so far."""

    def __init__(self):
        self.pending_count = 0
        self.submission_count = 0
        self.restored = {}
        # Only the normal requests thread reads or writes this flag.
        self.creation_failed = False

    def add(self, *, owns_text):
        self.pending_count += 1
        self.submission_count += 1
        if owns_text:
            self.restored.clear()
        return self.submission_count

    def restore(self, number, text, attachments, draft, staged):
        # A full request queue can reject a later send before earlier ones return.
        prior = [self.restored[key] for key in sorted(self.restored)]
        prefix = "\n\n".join(words for words, _ in prior if words)
        keeps_prefix = draft == prefix or draft.startswith(prefix + "\n\n")
        if prefix and keeps_prefix:
            draft = draft[len(prefix) + 2:]
        staged_ids = {item["attachment_id"] for item in staged}
        for key, (words, items) in self.restored.items():
            self.restored[key] = (
                words if keeps_prefix else "",
                [item for item in items if item["attachment_id"] in staged_ids],
            )
        self.restored[number] = text, attachments
        restored = [self.restored[key] for key in sorted(self.restored)]
        texts = [words for words, _ in restored]
        draft = "\n\n".join(filter(None, [*texts, draft]))
        staged = merge_attachments(*(items for _, items in restored), staged)
        return draft, staged


class SessionInput(SessionState):
    """The session in view: what a line, Ctrl+C or Ctrl+D does there."""

    def __init__(self, connection, session=None, mode=None, model=None,
                 workspace=None, network=None, project_id=None):
        super().__init__(
            connection, session, mode, model, workspace,
            network=network, project_id=project_id,
        )
        # A line for the terminal to print once, then clear
        self.notice = None
        self.interrupt_armed = False
        self.leaving = False
        self.composer_sends = None

    def leaves(self, text):
        """Whether this line means leave, as Ctrl+D does."""
        return text.strip().lower() in LEAVE

    def line(self, text, follow_up=False, choice=None, reply_to=None, *,
             check=None, attachments=None):
        """A line typed disarms Ctrl+C's second press (SessionState.line)."""
        with self.lock:
            self.interrupt_armed = False
        return super().line(
            text, follow_up, choice, reply_to,
            check=check, attachments=attachments,
        )

    def ctrl_c(self, empty=True, stop=None):
        """Stop a moving turn; a parked one isn't moving, so only say so.
        `stop(session)` sends the stop (the full screen's: on its requests
        thread); the connection's own call by default, never under the lock."""
        stopping = None
        with self.lock:
            if self.running:
                self.interrupt_armed = False
                stopping = self.session
            elif self.ask is not None:
                self.interrupt_armed = False
                self.notice = WAITING
            elif empty and self.interrupt_armed:
                self.leaving = True
            else:
                self.interrupt_armed = True
            leaving = self.leaving
        if stopping is not None:
            (stop or self.connection.stop)(stopping)
        return leaving

    def eof(self):
        with self.lock:
            self.leaving = True
            if self.running:
                return "The turn goes on in ZERO; `zero` brings you back to it."
            if self.ask is not None:
                return "The question waits in ZERO; `zero` brings you back to it."
            return ""

    def box_open(self, last_key, now=None):
        """Whether the ask's box shows: an ask is open and the user hasn't
        typed for a second, so typing can't fall into it (Codex)."""
        now = time.monotonic() if now is None else now
        return self.ask is not None and now - last_key >= BOX_DELAY_SECONDS


# The one question every ask ends with (Claude Code's); what it is about and
# why stand above it
PROCEED = "Do you want to proceed?"


def choices(ask):
    """The answers an ask's box offers, as (choice, its words), picked with
    ↑/↓ and Enter or their number; words typed instead go to the consent
    check. The server names them (the ask's `choice_labels`)."""
    data = render.entries.fields_of(ask) if "entry" in ask else ask
    return list((data.get("choice_labels") or {}).items())


def command(text):
    """(name, rest) when a line is a slash command; None for a message. A
    path such as "/usr/share is big?" is a message: only the names count."""
    words = text.split(None, 1)
    if words and words[0] != "/skill" and (
        words[0] in COMMANDS or words[0] == "/bye"
    ):
        return words[0], words[1].strip() if len(words) == 2 else ""
    return None


def completions(text, skills=()):
    """Local commands and skill starts that complete this prefix."""
    command, separator, argument = text.partition(" ")
    if (not text.startswith("/") or (separator and command != "/skill")
            or any(char.isspace() for char in command + argument)):
        return []
    rows = [(name, about) for name, about in COMMANDS.items() if name != "/skill"]
    for skill in skills:
        name, description = skill["name"], skill["description"]
        direct = f"/{name}"
        if direct not in COMMANDS and direct not in ("/skill", "/bye") and not skill["collides_with_command"]:
            rows.append((direct, description))
        rows.append((f"/skill {name}", description))
    return sorted((row for row in rows if row[0].startswith(text)),
                  key=lambda row: row[0] != text)


def status_pieces(client, row, defaults, home=None, older=False, now=None, *, split_header=False):
    """The status line's pieces, most important first: mode, model,
    workspace, state, context meter and server version."""
    now = time.monotonic() if now is None else now
    if getattr(client, "is_python_run", False):
        run = (row or {}).get("workscheme") or {}
        status = "waiting for you" if client.ask else run.get("status") or state_text(client, row)
        return ["Python run", status, "/agents", "/boards", "/archive", "/orchestration"]
    mode = (row or {}).get("mode") or client.mode or defaults.get("mode") or "?"
    model = (row or {}).get("model") or client.model or defaults.get("model") or "No model"
    if "/" in model:
        model = model.rsplit("/", 1)[-1]
    workspace = short_path((row or {}).get("workspace") or client.workspace or workspace_root(), 30,
                           home)
    # What a running or waiting turn still holds from before: its next turn
    pending = (row or {}).get("pending") or ()
    pieces = [
        f"{value} (next turn)" if name in pending else value
        for name, value in (("mode", mode), ("model", model),
                            ("workspace", workspace))
        if not split_header or name != "workspace" or name in pending
    ]
    if not split_header:
        pieces.append(state_text(client, row))
    meter = render.meter_text(getattr(client, "context", None))
    if meter:
        pieces.append(meter)
    if older:
        pieces.append("the server runs older code")
    return pieces


def state_text(client, row):
    """The session's state in a word or two; the progress line says more."""
    if client.session is None:
        return "new session"
    if client.ask is not None:
        return "waiting for you"
    if client.running:
        return "working"
    return (row or {}).get("state", "idle")


def progress(client, row, now=None):
    """What ZERO is doing, for the line above the input: thinking, writing (a
    reply streams in) or a command, with how long, a retry of the model
    call, then its running jobs. Empty when it does nothing, or waits for an
    answer (its box says so)."""
    now = time.monotonic() if now is None else now
    pieces = []
    if client.session is not None and client.ask is None and client.running:
        seconds = int(now - (client.since or now))
        if getattr(client, "is_python_run", False):
            pieces.append(f"Running Python · {seconds} s")
        elif isinstance(client.activity, tuple):
            command = " ".join(str(client.activity[1]).split())
            pieces.append(f"running {seconds} s: $ {command}")
        elif client.activity == "writing":
            pieces.append(f"writing {seconds} s")
        else:
            pieces.append(f"thinking {seconds} s")
        if client.retry is not None and not render.entries.model_failure(client.retry):
            retry_fields = render.entries.fields_of(client.retry)
            error = " ".join(str(retry_fields.get("error", "")).split())
            if len(error) > 60:
                error = error[:59] + "…"
            pieces.append(f"retry {retry_fields.get('retry')}: {error}")
    jobs = (row or {}).get("jobs", 0)
    if jobs:
        pieces.append(f"{jobs} job{'' if jobs == 1 else 's'} running")
    return pieces


def mode_line(row):
    """A mode as /mode lists it: its name, then the server's line for it."""
    about = row.get("about") or ""
    return f"{row['name']:<18} {about}".rstrip()


def next_mode(mode, modes):
    """The mode Shift+Tab (Claude Code's key) goes to from `mode`: the next
    of the server's modes (its hello's rows) that a key steps to, after the
    end the first; `mode` itself where there is none."""
    names = [row["name"] for row in modes]
    stepped = [row["name"] for row in modes if row.get("in_cycle")]
    if not stepped:
        return mode
    at = names.index(mode) if mode in names else -1
    for name in names[at + 1:] + names[:at + 1]:
        if name in stepped:
            return name
    return mode


def mode_named(name, modes):
    """The server's spelling of a mode typed in any case; as typed if unknown,
    for the server to refuse."""
    for mode in modes:
        if mode.lower() == name.lower():
            return mode
    return name


def network_line(row):
    """A network choice as Settings lists it, with the server's description."""
    return f"{row['name']:<18} {row.get('about') or ''}".rstrip()


def network_named(name, networks):
    """The server's spelling of a network name, or the name as typed."""
    return next((network for network in networks if network.lower() == name.lower()), name)


def model_choices(default, sessions, served=()):
    """/model's pick list: the default, the models the sessions use, then
    the servers', each once."""
    names = [default] + [row.get("model") for row in sessions if not row.get("archived")] + list(served)
    return list(dict.fromkeys(name for name in names if name))


def served_models(reply, *, all_models=False):
    """Use the server's choices within today's roster, keeping the rest searchable."""
    if not reply.get("ok"):
        return []
    names = []
    for row in reply.get("servers", ()):
        models = row["models"]
        picker = row.get("picker", {})
        saved = picker.get("saved")
        if not all_models:
            enabled = saved if saved is not None else picker.get("suggested")
            if enabled is not None:
                listed = set(models)
                models = [name for name in enabled if name in listed]
        names.extend(models)
    return list(dict.fromkeys(names))


def fit(pieces, width, separator=" · "):
    """Drop pieces from the right until the line fits (Hermes)."""
    pieces = list(pieces)
    while len(pieces) > 1 and len(separator.join(pieces)) > width:
        pieces.pop()
    line = separator.join(pieces)
    return line if len(line) <= width else line[: max(0, width - 1)] + "…"


def resolve_workspace(text, cwd):
    """An empty path chooses the root of the current volume. Relative paths start at cwd."""
    text = text.strip()
    if not text:
        return workspace_root(cwd)
    path = Path(os.path.expanduser(text))
    if not path.is_absolute():
        path = Path(cwd) / path
    return str(path.resolve())


# What the settings views say under each section: when a change counts
WHEN_IT_APPLIES = {
    "Current session": "Applies from this session's next turn.",
    "Default": (
        "Applies to new sessions."
    ),
    "TUI": "Applies immediately. Auto follows your desktop theme.",
    "Limits": (
        "Applies at once, to every session, open ones too, at its next use; "
        "a call already running keeps its number. Evals keep their own."
    ),
    "Server": "Counts at the server's next look, within a second.",
}
# A line more for a setting whose effect depends on the server
SETTING_NOTES = {
    "mode": "Choose how file writes and permission requests work. Network access is set separately.",
    "network": "Controls network access for commands.",
    "queue_messages": "Queue new messages until the turn ends. With this off, a message steers the active turn.",
    "subagent_model": "Uses the session model until you choose a model for new subagents.",
    "subagent_effort": "Inherit follows the session. Default uses the selected model’s own effort.",
    "max_subagent_depth": "0 is unlimited.",
    "max_jobs": "0 is unlimited.",
    "context_note_every_tokens": "0 is off.",
    "fallback_model": "Applies at once, to every session, at a call that fails.",
    "time_or_tokens": (
        "What ZERO reads of you where two ways of doing a task would reach "
        "the same result. Applies to every session, open ones too, from its "
        "next turn."
    ),
    "thinking_effort": "Sent in the session model's API format where supported.",
}
# How a switch names what it changed, in a notice
SWITCHED = {
    "thinking_effort": "thinking effort",
    "search_service": "web search",
    "stt_service": "speech to text",
    "tts_service": "text to speech",
    "image_service": "image generation",
    "video_service": "video generation",
    "auto_speak": "auto-speak replies",
    "subagents": "subagents",
    "subagent_model": "subagent model",
    "subagent_effort": "subagent effort",
}


def parse_attach_args(rest):
    """Parse `/attach` arguments: returns `(action, value, force)`.

    `action` is one of `"add"`, `"clear"`, `"remove"`, `"empty"`.
    """
    text = (rest or "").strip()
    if not text:
        return "empty", "", False
    try:
        tokens = shlex.split(text)
    except ValueError:
        tokens = text.split()
    force = False
    clean = []
    for token in tokens:
        if token in ("--force", "-f"):
            force = True
        else:
            clean.append(token)
    if not clean:
        return "empty", "", force
    if clean[0] == "clear" and len(clean) == 1:
        return "clear", "", False
    if clean[0] == "remove" and len(clean) == 2:
        return "remove", clean[1], False
    return "add", " ".join(clean), force


def switched_text(changes):
    """What a switch set, as a notice for the user."""
    said = []
    for name, value in changes.items():
        if name in settings.BY_NAME:
            value = setting_text(settings.BY_NAME[name], value)
        said.append(f"{SWITCHED.get(name, name)} {value}")
    text = ", ".join(said)
    return text[:1].upper() + text[1:]


def setting_text(setting, value, default_model=None):
    """A setting's value as the settings view shows it."""
    if value is None:
        if setting.kind == "mode":
            return "unset (choose mode)"
        if setting.name == "model" and default_model:
            return f"{setting.unset_means} ({default_model})"
        # An effort the session was made without: none was sent
        return setting.unset_means or "the API's default"
    if value == "default" and getattr(setting, "kind", None) == "effort":
        return "Default"
    if getattr(setting, "kind", None) == "service":
        if value == "auto":
            return "Auto"
        if value == "off":
            return "Off"
    if getattr(setting, "kind", None) == "boolean" or isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        return f"{value:g}"
    return str(value)


def thinking_problem(reply, effort):
    """Explain which saved choice must change before beginning a turn."""
    if error := reply.get("tools_error"):
        return error
    if render.effort_support(reply, effort) is False:
        label = render.effort_label(reply, effort)
        return (f"{label} is unavailable on this route. Choose a supported "
                "thinking effort in /model.")
    return ""


def parse_setting(setting, text):
    """(value, None) from what was typed, or (None, why not).
    Empty: the setting's default (unset, where it can be)."""
    import settings

    text = text.strip()
    if not text:
        return setting.default, None
    if setting.kind == "boolean":
        lowered = text.lower()
        if lowered == "true":
            return True, None
        if lowered == "false":
            return False, None
        return None, f"{setting.label}: true or false, please"
    if setting.kind == "string":
        return text, settings.check(setting, text)
    try:
        value = float(text) if setting.kind == "number" else int(text)
    except ValueError:
        kind = "a number" if setting.kind == "number" else "a whole number"
        return None, f"{setting.label}: {kind}, please"
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    problem = settings.check(setting, value)
    if problem:
        return None, problem
    return value, None
