"""The settings views, through the server's `setting/list` and `setting/set`
messages (ZERO's) and config.py (the full screen's own [tui] table), the session in
view through `session/set`, and the key bindings view."""

from dataclasses import dataclass

from rich.cells import cell_len
from textual.binding import Binding
from textual.content import Content
from textual.widgets import Static

import settings
from apps.tui import config, controller, keybindings
from apps.tui.accounts_view import AccountsView
from apps.tui.connect_view import (
    ClientsView, ServersView, parse_context_window, with_model_window,
)
from apps.tui.dialogs import KeyCaptureView, ChoiceView, PromptView
from apps.tui.panels import Picker, Sections
from apps.tui.status_view import StatusView
from apps.tui.system_prompts import SystemPromptsView
from apps.tui.widgets import ERRORS, Plain
from apps.tui.system_view import SystemView
from apps.tui.updates_view import UpdatesView
from client import render


CONNECTIONS, KEYS, ADVANCED = "connections", "keys", "advanced"
SYSTEM_PROMPTS = "system-prompts"
STATUS, HEALTH, UPDATES, ABOUT = "status", "health", "updates", "about"
LINKS = {
    STATUS: "Status…",
    SYSTEM_PROMPTS: "System Prompts…",
    HEALTH: "System Health…",
    UPDATES: "Updates…",
    ABOUT: "About ZERO…",
    CONNECTIONS: "Connections…",
    KEYS: "Key bindings…",
    ADVANCED: "Advanced…",
}
MEDIA = ("search_service", "stt_service", "tts_service", "image_service", "video_service", "auto_speak")
DELEGATION = ("subagents", "subagent_model", "subagent_effort")
SECTIONS = {MEDIA[0]: "Services & media", DELEGATION[0]: "Delegation"}
# Keep the sections together even when their default settings come from different owners.
ORDER = {"queue_messages": -1, **{key: i for i, key in enumerate((*MEDIA, *DELEGATION), 1)}}
VIEW_ROWS = {
    "main": (
        ("mode", "network", "model", "thinking_effort", *MEDIA, *DELEGATION),
        ("Default", "TUI"),
        (STATUS, HEALTH, UPDATES, ABOUT, CONNECTIONS, SYSTEM_PROMPTS, KEYS, ADVANCED),
    ),
    "advanced": ((), ("Limits", "Server"), ()),
    "model": (("model", "thinking_effort"), (), ()),
}
TITLES = {"main": "Settings · General", "advanced": "Settings · Advanced",
          "model": "This session's model"}


def status_view(zero, *, defaults=False, target=None):
    return StatusView(zero, open_setting, defaults=defaults, target=target)


def open_setting(zero, row, defaults):
    page, target = row["page"], row["target"]
    if page == "health":
        owner = SystemView(zero, health=True, focus_area=target)
    elif page == "advanced":
        owner = SettingsView(zero, "advanced", focus_setting="computer_idle_minutes")
    elif page == "mcp":
        owner = AccountsView(zero, focus_mcp=target)
    elif page == "pairing":
        owner = ClientsView(zero, target=row["id"])
    else:
        owner = SettingsView(zero, focus_setting=target, focus_defaults=defaults)
    zero.push_screen(owner)


@dataclass(frozen=True)
class SessionRow:
    """A row for the session in view: what its next turn runs with, set
    through `session/set`; `setting` says what it takes."""

    setting: settings.Setting

    @property
    def name(self):
        return self.setting.name


@dataclass(frozen=True)
class ContextWindowRow:
    """The session model's context window: edited via `model/window/set`, not
    a config.toml setting."""

    name: str = "context_window"
    label: str = "Context window"


def value_label(setting, value, default_model=None):
    if isinstance(value, bool):
        return "On" if value else "Off"
    return controller.setting_text(setting, value, default_model)


class SettingsView(Picker):
    """One of the settings views (`place`): "main", /settings (the session
    in view, new sessions' defaults, the TUI's own, and rows that open the
    model servers, the key bindings and Advanced); "advanced" (limits and
    server settings); "model",
    /model (the session's model and thinking). A setting's change is written
    at once; a session's goes to its next turn."""

    BINDINGS = [
        Binding("escape", "app.pop_screen", show=False),
        Binding("left", "group(-1)", show=False, priority=True),
        Binding("right", "group(1)", show=False, priority=True),
        Binding("up", "move(-1)", show=False, priority=True),
        Binding("down", "move(1)", show=False, priority=True),
        Binding("enter", "change", show=False, priority=True),
        Binding("delete,backspace", "reset", show=False, priority=True),
        Binding("s", "status", show=False),
        Binding("c", "connections", show=False),
    ]

    def __init__(self, zero, place="main", *, focus_setting=None, focus_defaults=False):
        super().__init__()
        self.zero = zero
        self.focus_setting = focus_setting
        self.focus_defaults = focus_defaults
        self.computer_access = ""
        self.place = place
        self.selected = 0
        # ZERO's settings as the server has them: name → value, each one's
        # Setting, and what is wrong with config.toml, if anything
        self.values = {}
        self.known = {s.name: s for s in settings.SETTINGS}
        self.error = None
        # What the session in view runs with from its next turn
        self.now = {}
        # The session model's resolved context window and the model it was for
        self.window = None
        self.window_model = None
        self.usage = None
        # Thinking effort support on the selected model route.
        self.features = {}
        self.revision = 0
        # Discovered utility services keyed by model (model/utilities)
        self.utilities_by_model = {}
        self.settings_rows = []
        self.rows = []
        # Each row's line in the list, for the scrolling
        self.lines = []

    def fetch(self):
        """ZERO's settings and their values, from the server, and what the
        session in view runs with, asked on the requests thread; the rows
        are drawn again once they come."""

        if not self.is_attached:
            return
        self.revision += 1
        revision = self.revision
        session = self.zero.client.session
        draft = self.zero.runs_with() if session is None else None
        connection = self.zero.connection

        def work():
            found = {}
            try:
                found["listed"], found["error"] = connection.settings()
            except ERRORS as error:
                found["listed"], found["failed"] = [], [str(error)]
            try:
                if session is not None and self.place in ("main", "model"):
                    reply = connection.read(session, limit=0, include_usage=True)
                    found["now"], found["usage"] = reply["runs_with"], reply.get("session_usage")
                else:
                    found["now"] = draft if session is None else connection.runs_with(session)
            except ERRORS as error:
                # The session's rows show the defaults' values meanwhile
                found["now"] = {}
                found.setdefault("failed", []).append(str(error))
            listed_values = {row["name"]: row["value"] for row in found["listed"]}
            session_model = found["now"].get("model") or listed_values.get("model")
            default_model = listed_values.get("model")
            found["window_model"] = session_model
            found["window"] = None
            found["utilities_by_model"] = {}
            if self.place in ("main", "model") and session_model:
                try:
                    found["window"] = connection.model_window(session_model)
                except ERRORS:
                    found["window"] = None
            if self.place == "main":
                models_to_query = []
                for candidate in (session_model, default_model):
                    if candidate not in models_to_query:
                        models_to_query.append(candidate)
                for candidate in models_to_query:
                    try:
                        found["utilities_by_model"][candidate] = (
                            connection.utilities(model=candidate)
                        )
                    except ERRORS:
                        found["utilities_by_model"][candidate] = {}
            return found

        def received(found):
            if revision == self.revision:
                self.fetched(found)

        self.request(work, then=received)

    def fetched(self, found):
        for said in found.get("failed", ()):
            self.notify(said, severity="error")
        listed = found["listed"]
        self.error = found.get("error", self.error)
        self.now = found["now"]
        self.window = found.get("window")
        self.window_model = found.get("window_model")
        self.usage = found.get("usage")
        self.utilities_by_model = dict(found.get("utilities_by_model") or {})
        shown = []
        for row in listed:
            fields = {k: v for k, v in row.items() if k != "value"}
            setting = settings.Setting(**{
                **fields, "choices": tuple(row["choices"]),
                "needs": tuple(tuple(pair) for pair in row.get("needs", ())),
            })
            self.values[setting.name] = row["value"]
            self.known[setting.name] = setting
            if setting.shown:
                shown.append(setting)
        current, groups, links = VIEW_ROWS[self.place]
        rows = [SessionRow(self.known[name]) for name in current
                if name in self.known]
        if self.place in ("main", "model"):
            after_model = next((i + 1 for i, row in enumerate(rows) if row.name == "thinking_effort"), len(rows))
            rows.insert(after_model, ContextWindowRow())
        rows += sorted(
            (s for s in [*config.SETTINGS, *shown] if s.group in groups),
            key=lambda s: (groups.index(s.group), ORDER.get(s.name, 0)),
        )
        self.settings_rows = [*rows, *links]
        # A view closed before the answer came has nothing to draw into
        if self.query("#rows"):
            self.draw()
            self.read_features()

    def value(self, row):
        if isinstance(row, SessionRow):
            if row.name in self.now:
                return self.now[row.name]
            return self.values.get(row.name)
        if row.name in config.BY_NAME:
            return self.zero.config[row.name]
        return self.values[row.name]

    def problem(self):
        """What is wrong with config.toml, as the CLI or the server read it."""
        return self.zero.config_error or self.error

    def compose(self):
        yield Plain(TITLES[self.place], classes="view-title")
        yield Sections(id="sections")
        yield Plain(id="session-usage")
        yield self.body()
        yield Plain(id="settings-keys", classes="view-keys")

    def action_group(self, step):
        if not self.rows:
            return
        groups = [self.heading(row) for row in self.rows]
        names = list(dict.fromkeys(groups))
        current = names.index(groups[self.selected])
        self.select_group(names[(current + step) % len(names)])

    def select_group(self, name):
        self.selected = next(i for i, row in enumerate(self.rows) if self.heading(row) == name)
        self.draw()

    def on_screen_resume(self):
        # First opening or returning from a picker with new defaults.
        self.features.clear()
        self.fetch()
        self.draw()
        if self.place == "advanced":
            connection = self.zero.connection
            self.request(lambda: connection.call({"message": "computer/status"}),
                         then=self.show_access, lane="lookup",
                         failed=lambda error: self.set_access(str(error)))

    def show_access(self, reply):
        found = reply["backends"]
        self.set_access("\n".join(f"{label} · {value or 'Unavailable'}" for label, value in (
            ("Browser", found["browser"]), ("Virtual desktop", ", ".join(found["virtual"])),
            ("Screen capture", found["live_capture"]), ("Input", found["live_input"]),
        )))

    def set_access(self, text):
        self.computer_access = text
        self.draw()

    def runs_on(self, row):
        """The model a row's value goes to (its setting's `runs_on`, the
        session's model where that is unset), or None."""
        setting = row.setting if isinstance(row, SessionRow) else row
        if not isinstance(setting, settings.Setting) or not setting.runs_on:
            return None
        if isinstance(row, SessionRow):
            selected = self.now.get(setting.runs_on, self.values.get(setting.runs_on))
            return selected or self.now.get("model") or self.values.get("model")
        return (self.values.get(setting.runs_on)
                or self.values.get("model"))

    def read_features(self):
        """Read route compatibility without an inference call."""
        wanted = {model for row in self.settings_rows
                  if (model := self.runs_on(row))}
        wanted -= set(self.features)
        if not wanted:
            return
        revision = self.revision
        connection = self.zero.connection

        def work():
            found = {}
            for model in sorted(wanted):
                try:
                    found[model] = connection.features(model, tools=True)
                except ERRORS:
                    continue
            return found

        def received(found):
            if self.revision == revision:
                self.features.update(found)
                self.draw()

        self.request(work, then=received, lane="lookup")

    def unavailable_note(self, row, value):
        """The selected effort's status, when the server has reported it."""
        setting = row.setting if isinstance(row, SessionRow) else row
        if isinstance(setting, settings.Setting) and setting.kind == "effort":
            if value is None and setting.unset_means:
                return ""
            reply = self.features.get(self.runs_on(row), {})
            available = render.effort_support(reply, value or "default")
            if available is False:
                return " (unavailable)"
            if available is None:
                return " (unverified)"
        return ""

    def effort_hidden(self, row):
        setting = row.setting if isinstance(row, SessionRow) else row
        # Inheriting the parent effort and resetting to Default are separate choices.
        if isinstance(setting, settings.Setting) and setting.unset_means:
            return False
        model = self.runs_on(row)
        if model is None or self.value(row) not in (None, "default"):
            return False
        reply = self.features.get(model, {})
        capability = reply.get("thinking_effort") or {}
        return capability.get("status") == "verified_none" and not capability.get("thinking_toggle")

    def utilities_for(self, row):
        """Discovered utility services resolved for the row's model."""
        if isinstance(row, SessionRow):
            model = self.now.get("model") or self.values.get("model")
        else:
            model = self.values.get("model")
        if model in self.utilities_by_model:
            return self.utilities_by_model[model]
        return self.utilities_by_model.get(None) or {}

    def service_status_note(self, row, value):
        """Live availability suffix for a `kind == "service"` capability row."""
        setting = row.setting if isinstance(row, SessionRow) else row
        if not isinstance(setting, settings.Setting) or setting.kind != "service":
            return ""
        cap = (self.utilities_for(row).get("capabilities") or {}).get(setting.name)
        if not isinstance(cap, dict):
            return ""
        effective = value or "auto"
        if effective == "off":
            return ""
        if effective == "auto":
            current = cap.get("auto_service")
            if current:
                title = next(
                    (s.get("title") or s["name"] for s in cap.get("services") or ()
                     if s.get("name") == current),
                    current,
                )
                return f" ({title})"
            return " (unavailable)"
        for svc in cap.get("services") or ():
            if svc.get("name") == effective:
                return "" if svc.get("available") else " (unavailable)"
        return " (unavailable)"

    def service_picker(self, row, title, now, chosen):
        """Structured ChoiceView dropdown for a 5-capability service row."""
        setting = row.setting if isinstance(row, SessionRow) else row
        cap = (self.utilities_for(row).get("capabilities") or {}).get(
            setting.name,
        ) or {}
        effective = now or "auto"
        labels, values, disabled = [], [], []

        def add_choice(val, label, is_disabled=False):
            if val in values:
                return
            values.append(val)
            labels.append(label)
            if is_disabled:
                disabled.append(label)

        current_label = "Auto" + self.service_status_note(
            row, "auto",
        )
        add_choice("auto", current_label)
        for svc in cap.get("services") or ():
            name = svc.get("name")
            if not name:
                continue
            svc_title = svc.get("title") or name
            avail = bool(svc.get("available"))
            label = svc_title if avail else f"{svc_title} (unavailable)"
            add_choice(name, label, is_disabled=not avail and name != effective)
        add_choice("off", "Off")
        if effective not in values:
            add_choice(
                effective,
                f"{effective} (unavailable)" if cap else effective,
            )
        current = labels[values.index(effective)] if effective in values else None
        self.app.push_screen(
            ChoiceView(title, labels, current, values=values, disabled=disabled),
            lambda value: value is not None and chosen(value),
        )

    def pick_choice(self, row, title, choices, now, chosen):
        setting = row.setting if isinstance(row, SessionRow) else row

        def selected(value):
            if value is not None:
                chosen(None if value == "" else value)

        if setting.name == "network" and self.zero.network_rows():
            self.zero.pick_permission("network", title, selected, now)
            return
        if setting.kind != "effort":
            self.app.push_screen(ChoiceView(title, list(choices), now), selected)
            return
        model = self.runs_on(row)
        current = now or ("" if setting.unset_means else "default")

        def offer(reply):
            self.features[model] = reply
            if self.effort_hidden(row):
                self.draw()
                return
            values = list(dict.fromkeys((*render.effort_values(reply), current)))
            labels = {"": setting.unset_means} if setting.unset_means else {}
            disabled = []
            for value in values:
                if value:
                    note = self.unavailable_note(row, value)
                    labels[value] = render.effort_label(reply, value) + note
                    if note == " (unavailable)":
                        disabled.append(labels[value])
            self.app.push_screen(
                ChoiceView(title, list(labels.values()), labels[current],
                           values=list(labels), disabled=disabled),
                selected,
            )

        if reply := self.features.get(model):
            offer(reply)
        elif model:
            self.request(lambda: self.zero.connection.features(model, tools=True), then=offer)
        else:
            offer({})

    def heading(self, row):
        if isinstance(row, (SessionRow, ContextWindowRow)):
            return "Current session"
        if row in LINKS:
            return ""
        return "Defaults" if row.group == "Default" else row.group

    def label(self, row):
        if row in LINKS:
            return LINKS[row]
        if isinstance(row, ContextWindowRow):
            return row.label
        if isinstance(row, SessionRow):
            return row.setting.label
        return row.label

    def shown_value(self, row):
        """(the row's value in words, whether it differs from the
        default)."""
        if row == SYSTEM_PROMPTS:
            return "Instructions & live preview", False
        if row == STATUS:
            return "Core & extensions", False
        if row == HEALTH:
            return "Check this computer", False
        if row == UPDATES:
            return ("Update available", True) if self.zero.update_available else ("Engine and Desktop", False)
        if row == ABOUT:
            return "Version and licenses", False
        if row == CONNECTIONS:
            return "Models, accounts & MCP", False
        if row == KEYS:
            mine = self.zero.config["keys"]
            return (f"{len(mine)} changed" if mine else "defaults"), bool(mine)
        if row == ADVANCED:
            return "Limits and server", False
        if isinstance(row, ContextWindowRow):
            info = self.window or {}
            tokens = info.get("context_window")
            source = info.get("source")
            if tokens is None:
                return "unknown", False
            if source == "saved":
                return f"{tokens:,} · custom", True
            if source in ("endpoint", "catalog"):
                return f"{tokens:,} · automatic", False
            return f"{tokens:,}", False
        if isinstance(row, SessionRow):
            setting, now = row.setting, self.value(row)
            text = value_label(setting, now)
            note = (self.service_status_note(row, now)
                    if setting.kind == "service"
                    else self.unavailable_note(row, now))
            return text + note, False
        now = self.value(row)
        default_model = self.zero.default_model()
        text = value_label(row, now, default_model)
        note = (self.service_status_note(row, now)
                if row.kind == "service"
                else self.unavailable_note(row, now))
        return text + note, now != row.default

    def draw(self):
        usage = self.query_one("#session-usage", Static)
        usage.display = self.usage is not None
        usage.update(self.usage["summary"] if self.usage else "")
        selected = self.rows[self.selected] if self.rows else None
        self.rows = [row for row in self.settings_rows if not self.effort_hidden(row)]
        if self.rows and self.focus_setting:
            kind = settings.Setting if self.focus_defaults or self.place == "advanced" else SessionRow
            self.selected = next((index for index, row in enumerate(self.rows)
                                  if isinstance(row, kind) and row.name == self.focus_setting), 0)
            self.focus_setting = None
        elif selected in self.rows:
            self.selected = self.rows.index(selected)
        self.selected = max(0, min(self.selected, len(self.rows) - 1))
        menu = self.menu()
        current = self.rows[self.selected] if self.rows else None
        groups = list(dict.fromkeys(self.heading(row) for row in self.rows))
        tabs = self.query_one("#sections", Sections)
        active = self.heading(current) if current else ""
        tabs.display = len(groups) > 1
        if tabs.display:
            tabs.show_groups(groups, active, {"Current session": "Session", "TUI": "Terminal", "": "More"})
        tips = "↑↓ move · Enter change · Esc back"
        if tabs.display:
            if active == "":
                tips = "←→ section · ↑↓ move · Enter open · Esc back"
            elif self.size.width >= 61:
                tips = "←→ section · ↑↓ move · Enter change · Del reset · Esc back"
            else:
                tips = "←→ section · ↑↓ move · Enter edit · Esc back"
        if self.place == "main":
            tips = "S status · C connections · " + tips
        self.query_one("#settings-keys", Plain).update(tips)

        label = value = ""
        full_value = ""
        if not self.rows:
            menu.note("Loading settings…")
        elif not tabs.display:
            menu.heading(active)
        width = (min(66, max(menu.width // 2, menu.width - 20)) if self.place == "advanced"
                 else min(43, max(menu.width // 2, menu.width - 33)))
        for index, row in enumerate(self.rows):
            if self.heading(row) != active:
                continue
            shown, changed = self.shown_value(row)
            name = self.label(row)
            if self.place == "main" and (heading := SECTIONS.get(getattr(row, "name", ""))):
                menu.heading(heading, separate=self.size.height >= 23)
            short = name
            if cell_len(name) > width - 2:
                short = ("Queue messages" if getattr(row, "name", "") == "queue_messages"
                         else name.removesuffix(" service"))
            brief = shown
            if cell_len(shown) > menu.width - width and shown.startswith("Auto ("):
                brief = "Auto · " + shown.removeprefix("Auto (").removesuffix(")")
            menu.item(short, brief, index=index, width=width, changed=changed)
            if index == self.selected:
                label, value = name, shown
                if not self.wide and (cell_len(name) > width - 2 or cell_len(shown) > menu.width - width):
                    full_value = f"{name} · {shown}"
        preview = self.preview()
        if full_value:
            preview = Content.assemble((full_value, "bold"), "\n", preview)
        self.present(menu, preview, title=label, value=value,
                     category="Terminal" if active == "TUI" else active or "More")

    def preview(self):
        if self.problem():
            return Content.assemble(
                (f"{self.problem()}\n", "$text-error"),
                "Fix the file by hand; until then ZERO runs on the defaults.",
            )
        if not self.rows:
            return ""
        row = self.rows[self.selected]
        if row == SYSTEM_PROMPTS:
            return "Edit SOUL.md, ZERO.md, system text, tools and notices. Preview the opening."
        if row == STATUS:
            return "Inspect the active sources. Verify checks connections without running a model."
        if row == HEALTH:
            return "Run zero doctor and copy a shareable summary of its checks."
        if row == UPDATES:
            return "Check for updates, review release notes and restart the engine."
        if row == ABOUT:
            return "See the running engine, its home and installation, and third-party notices."
        if row == CONNECTIONS:
            return "Enter opens model servers. Press A there for accounts and MCP, C for clients."
        if row == KEYS:
            return "Change shortcuts and resolve key conflicts."
        if row == ADVANCED:
            return "Limits and server settings. Enter opens them."
        if isinstance(row, ContextWindowRow):
            info = self.window or {}
            auto = info.get("automatic_window")
            lines = ["Enter edits this model's context window."]
            if info.get("source") == "saved" and auto is not None:
                lines.append(
                    f"Automatic: {auto:,} tokens. Del resets to automatic."
                )
            elif auto is not None:
                lines.append(f"Automatic: {auto:,} tokens.")
            return "\n".join(lines)
        note = controller.SETTING_NOTES.get(row.name)
        if row.name.startswith("computer_"):
            note = self.computer_access
        elif row.name.endswith("_service"):
            note = "Auto prefers your model’s server. Other connected sources may bill separately."
        if row.name == "mouse":
            return "Changes take effect next time you open the terminal. With the mouse off, the terminal handles selection."
        missing = self.missing_feature_text(row)
        if isinstance(row, SessionRow):
            when = controller.WHEN_IT_APPLIES["Current session"]
            lines = [when, note, missing]
            return "\n".join(line for line in lines if line)
        default = value_label(row, row.default, self.zero.default_model())
        reset = f"Default: {default}." if row.name == "model" else f"Del resets to {default}."
        lines = [controller.WHEN_IT_APPLIES[row.group], note, reset, missing]
        return "\n".join(line for line in lines if line)

    def missing_feature_text(self, row):
        """The preview's words for a value its model doesn't honour."""
        value = self.value(row)
        note = self.unavailable_note(row, value)
        model = self.runs_on(row)
        reply = self.features.get(model, {})
        if error := reply.get("tools_error"):
            return error
        if note == " (unavailable)":
            return "Choose a supported thinking effort before sending."
        if note == " (unverified)":
            return "The server has not confirmed support for this effort."
        return ""

    def action_move(self, step):
        if self.rows:
            self.selected = (self.selected + step) % len(self.rows)
            self.draw()

    def action_status(self):
        self.app.push_screen(status_view(self.zero))

    def action_connections(self):
        self.app.push_screen(ServersView(self.zero))

    def action_change(self):
        if not self.rows:
            return
        row = self.rows[self.selected]
        if row == SYSTEM_PROMPTS:
            self.app.push_screen(SystemPromptsView(self.zero))
            return
        if row == STATUS:
            self.action_status()
            return
        if row == UPDATES:
            self.app.push_screen(UpdatesView(self.zero))
            return
        if row in (HEALTH, ABOUT):
            self.app.push_screen(SystemView(self.zero, health=row == HEALTH))
            return
        if row == CONNECTIONS:
            self.action_connections()
            return
        if row == ADVANCED:
            self.app.push_screen(SettingsView(self.zero, place="advanced"))
            return
        if isinstance(row, SessionRow):
            self.change_session(row)
            return
        if isinstance(row, ContextWindowRow):
            self.edit_context_window()
            return
        if self.problem():
            self.notify("config.toml can't be read: fix it first", severity="error")
            return
        if row == KEYS:
            self.app.push_screen(KeyBindingsView(self.zero))
            return
        now = self.value(row)
        if row.kind == "boolean":
            self.set(row, not bool(now))
        elif row.kind == "service":
            self.service_picker(row, row.label, now,
                                lambda value: self.set(row, value))
        elif row.kind in ("choice", "effort", "mode"):
            choices = self.zero.modes() if row.kind == "mode" else row.choices
            self.pick_choice(row, row.label, choices, now,
                             lambda value: self.set(row, value))
        elif row.kind == "model":
            # New sessions need a primary model to start.
            self.pick_model(row, now, lambda value: self.set(row, value),
                            unset=row.name != "model")
        else:
            shown = "" if now is None else controller.setting_text(row, now)
            empty = row.unset_means or controller.setting_text(row, row.default)
            self.app.push_screen(
                PromptView(f"{row.label} (empty: {empty})", shown),
                lambda text: self.typed(row, text),
            )

    def change_session(self, row):
        """A row of the session in view: what its next turn runs with."""
        setting, now = row.setting, self.value(row)
        label = f"{setting.label}, from this session's next turn"
        if setting.kind == "boolean":
            self.switch(row, not bool(now))
            return
        if setting.kind == "service":
            self.service_picker(row, label, now,
                                lambda value: self.switch(row, value))
            return
        if setting.kind == "model":
            self.pick_model(setting, now, lambda value: self.switch(row, value),
                            unset=setting.name != "model")
            return
        choices = (self.zero.modes() if setting.kind == "mode"
                   else list(setting.choices))
        self.pick_choice(row, label, choices, now,
                         lambda value: self.switch(row, value))

    def switch(self, row, value):
        self.zero.switch(**{row.name: value})
        self.fetch()
        self.draw()

    def pick_model(self, setting, now, done, unset=True):
        """A model from those known, or another typed; `unset`: the
        setting's own unset choice first, which `done` gets as None."""
        none = controller.setting_text(setting, None, self.zero.default_model())
        other = "another model…"

        def offer(lists):
            enabled, directory = lists
            active = self.now.get("model")
            default = self.values.get("model") or self.zero.defaults.get("model")
            named = controller.model_choices(now, (), [active, default, *enabled])
            choices = [*([none] if unset else []), *named]
            current = now or (none if unset else None)
            self.app.push_screen(ChoiceView(setting.label, choices, current, directory=directory,
                                             actions=(other,)),
                                 chosen)

        def chosen(value):
            if value == other:
                self.app.push_screen(
                    PromptView(f"{setting.label}: its name", now or ""),
                    lambda text: text and text.strip() and choose(text.strip()),
                )
            elif value is not None:
                if unset and value == none:
                    done(None)
                else:
                    choose(value)

        def choose(model):
            with_model_window(self.zero, model, lambda: done(model), owner=self)

        # The servers' models are asked on the requests thread
        self.request(self.zero.model_lists, then=offer, lane="lookup")

    def typed(self, setting, text):
        if text is None:
            return
        value, problem = controller.parse_setting(setting, text)
        if problem:
            self.notify(problem, severity="error")
            return
        self.set(setting, value)

    def set(self, setting, value):
        problem = settings.check(setting, value)
        if problem:
            self.notify(problem, severity="error")
            return
        if setting.name in config.BY_NAME:
            self.zero.save_settings(then=self.draw, **{setting.name: value})
        else:
            self.zero.set_setting(setting.name, value, then=self.fetch)

    def edit_context_window(self):
        model = self.now.get("model") or self.values.get("model")
        if not model:
            self.notify("No model selected.", severity="warning")
            return

        def prompt(info):
            url = info.get("url")
            if not url:
                self.notify("Model endpoint is unavailable.", severity="error")
                return
            current = info.get("context_window")
            auto = info.get("automatic_window")
            label = f"{model}'s context window in tokens"
            if auto is not None:
                label += f" (automatic: {auto:,})"

            def save(text):
                if text is None:
                    return
                tokens = parse_context_window(text)
                if tokens is None:
                    self.notify(
                        "Enter a context window in whole tokens.",
                        severity="warning",
                    )
                    return

                def saved(_):
                    self.features.clear()
                    self.fetch()
                    self.notify(f"Context window set to {tokens:,} tokens.")

                self.request(
                    lambda: self.zero.connection.set_model_window(model, url, tokens),
                    then=saved,
                )

            self.app.push_screen(
                PromptView(label, "" if current is None else str(current)),
                save,
            )

        if self.window and self.window_model == model and self.window.get("url"):
            prompt(self.window)
            return
        self.request(
            lambda: self.zero.connection.model_window(model), then=prompt,
        )

    def reset_context_window(self):
        model = self.now.get("model") or self.values.get("model")
        if not model:
            return
        info = self.window or {}
        if info.get("source") != "saved":
            self.notify("Already using the automatic context window.")
            return
        auto = info.get("automatic_window")
        if auto is None:
            self.notify(
                "This model has no automatic context window.",
                severity="warning",
            )
            return
        url = info.get("url")
        if not url:
            return

        def cleared(_):
            self.features.clear()
            self.fetch()
            self.notify(f"Context window reset to automatic ({auto:,} tokens).")

        self.request(
            lambda: self.zero.connection.set_model_window(model, url, None),
            then=cleared,
        )

    def action_reset(self):
        if not self.rows:
            return
        row = self.rows[self.selected]
        if isinstance(row, ContextWindowRow):
            self.reset_context_window()
            return
        if not isinstance(row, settings.Setting) or self.problem():
            return
        if row.name == "model":
            self.notify("New sessions need a model: Enter picks another.")
            return
        self.set(row, row.default)


class KeyBindingsView(Picker):
    """Each action's keys, grouped by where they work. Enter takes the next
    key pressed for the chosen action (KeyCaptureView); Del puts its default
    back. A key one action already has where this one works is moved only
    when asked, and never from an action it would leave with none."""

    BINDINGS = [
        Binding("escape", "app.pop_screen", show=False),
        Binding("left", "group(-1)", show=False, priority=True),
        Binding("right", "group(1)", show=False, priority=True),
        Binding("up", "move(-1)", show=False, priority=True),
        Binding("down", "move(1)", show=False, priority=True),
        Binding("enter", "change", show=False, priority=True),
        Binding("delete,backspace", "reset", show=False, priority=True),
    ]

    def __init__(self, zero):
        super().__init__()
        self.zero = zero
        self.selected = 0
        self.ids = [
            id for place in keybindings.PLACES
            for id, action in keybindings.ACTIONS.items() if action.where == place
        ]
        # Each row's line in the list, for the scrolling
        self.lines = []

    def compose(self):
        yield Plain("Key bindings", classes="view-title")
        yield self.body()
        yield Plain("↑↓ move · Enter bind · Del reset · Esc back", classes="view-keys")

    def on_mount(self):
        self.draw()

    def draw(self):
        overrides = self.zero.config["keys"]
        menu = self.menu()
        place = None
        for id in self.ids:
            action = keybindings.ACTIONS[id]
            if action.where != place:
                place = action.where
                menu.heading(keybindings.PLACES[place])
            shown = keybindings.shown(self.zero.keys[id])
            menu.item(shown, action.what, width=min(25, menu.width // 2), changed=id in overrides)
        id = self.ids[self.selected]
        action = keybindings.ACTIONS[id]
        default = keybindings.shown(keybindings.split(action.keys))
        keys = keybindings.shown(self.zero.keys[id])
        detail = f"Default: {default}."
        if not self.wide:
            detail = f"{keys} · {action.what}\n" + detail
        self.present(menu, detail, title=action.what, value=keys, category=keybindings.PLACES[action.where])

    def action_group(self, step):
        groups = [keybindings.ACTIONS[key].where for key in self.ids]
        order = list(dict.fromkeys(groups))
        index = order.index(groups[self.selected])
        self.selected = groups.index(order[(index + step) % len(order)])
        self.draw()

    def action_move(self, step):
        self.selected = (self.selected + step) % len(self.ids)
        self.draw()

    def action_change(self):
        id = self.ids[self.selected]
        self.app.push_screen(
            KeyCaptureView(keybindings.ACTIONS[id].what),
            lambda key: self.captured(id, key),
        )

    def captured(self, id, key):
        if key is None:
            return
        overrides = dict(self.zero.config["keys"])
        taken = keybindings.clashes(id, key, overrides)
        if not taken:
            self.bind(id, key, overrides)
            return
        said = "; ".join(keybindings.ACTIONS[other].what for other in taken)
        stuck = [other for other in taken if len(self.zero.keys[other]) == 1]
        if stuck:
            self.notify(f"{keybindings.pretty(key)} already does: {said}. Give that "
                        "another key first.", severity="warning")
            return
        move = "Move it here"

        def answered(choice):
            if choice != move:
                return
            for other in taken:
                rest = [k for k in self.zero.keys[other] if k != key]
                overrides[other] = ",".join(rest)
            self.bind(id, key, overrides)

        self.app.push_screen(
            ChoiceView(f"{keybindings.pretty(key)} already does: {said}.",
                       [move, "Leave it there"]),
            answered,
        )

    def bind(self, id, key, overrides):
        overrides[id] = key
        self.save(overrides)

    def action_reset(self):
        id = self.ids[self.selected]
        overrides = dict(self.zero.config["keys"])
        if id not in overrides:
            return
        del overrides[id]
        for key in keybindings.split(keybindings.ACTIONS[id].keys):
            taken = keybindings.clashes(id, key, overrides)
            if taken:
                said = "; ".join(keybindings.ACTIONS[other].what for other in taken)
                self.notify(f"Its default {keybindings.pretty(key)} now does: {said}.",
                            severity="warning")
                return
        self.save(overrides)

    def save(self, overrides):
        self.zero.save_settings(keys=changed_keys(overrides), then=self.draw)


def changed_keys(overrides):
    """The key bindings to save: a key set back to its default is no change;
    an action this ZERO doesn't know (a newer one's) is kept as it is."""
    return {
        id: bound for id, bound in overrides.items()
        if id not in keybindings.ACTIONS or bound != keybindings.ACTIONS[id].keys
    }
