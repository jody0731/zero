"""Inspect, design and run workschemes from the terminal."""

import json

from textual.binding import Binding
from textual.widgets import Static

from apps.tui import controller, design
from apps.tui.dialogs import PromptView, TextView
from apps.tui.panels import Picker
from apps.tui.widgets import Plain, shortcut_rows
from client import session_list
from client.zero_client import ZeroClient


def parse_workscheme_args(raw):
    """Parse optional workscheme args from JSON object text or key=value lines."""
    trimmed = (raw or "").strip()
    if not trimmed:
        return {}
    if trimmed.startswith("{"):
        parsed = json.loads(trimmed)
        if not isinstance(parsed, dict):
            raise ValueError("Arguments must be a JSON object.")
        return parsed
    args = {}
    for line in trimmed.splitlines():
        part = line.strip()
        if not part:
            continue
        if "=" not in part:
            raise ValueError(f"Expected JSON object or key=value lines, got: {part}")
        key, val = part.split("=", 1)
        args[key.strip()] = val.strip()
    return args


class WorkschemePickerView(Picker):
    """Discover workschemes, approve untrusted repo-local ones, and run live."""

    BINDINGS = [
        Binding("escape", "app.pop_screen", show=False),
        Binding("up", "move(-1)", show=False, priority=True),
        Binding("down", "move(1)", show=False, priority=True),
        Binding("enter", "activate", show=False, priority=True),
        Binding("a", "arguments", show=False, priority=True),
        Binding("n", "new_design", show=False, priority=True),
        Binding("e", "adapt", show=False, priority=True),
        Binding("i", "inspect", show=False, priority=True),
        Binding("w", "change_workspace", show=False, priority=True),
        Binding("r", "refresh", show=False, priority=True),
    ]

    def __init__(self, zero, workspace=None, filter_name=""):
        super().__init__()
        self.zero = zero
        self.agents = ZeroClient(connection=zero.connection)
        self.workspace = workspace or self._default_workspace()
        self.filter_name = (filter_name or "").strip()
        self.fetching = True
        self.items = []
        self.selected = 0
        self.error_text = ""
        self._fetch_gen = 0
        self.loaded_workspace = None

    def _default_workspace(self):
        row = self.zero.row()
        if row and row.get("workspace"):
            return row["workspace"]
        if getattr(self.zero.client, "workspace", None):
            return self.zero.client.workspace
        if getattr(self.zero, "projects", None):
            return self.zero.projects[0]["root"]
        return self.zero.cwd

    def compose(self):
        yield Plain("Orchestration", classes="view-title", id="workscheme-title")
        yield self.body()
        yield Plain(id="library-keys", classes="view-keys")

    def on_mount(self):
        self.fetch()
        self.draw()

    def fetch(self):
        """Fetch the workscheme catalog asynchronously on the Requests thread."""
        self._fetch_gen += 1
        gen = self._fetch_gen
        ws = self.workspace
        # Clear stale rows immediately so Allow/Run cannot act on another workspace's rows.
        self.fetching = True
        self.items = []
        self.selected = 0
        self.loaded_workspace = None
        self.error_text = ""

        def work():
            return self.agents.workschemes("list", workspace=ws)

        self.request(
            work,
            then=lambda reply, _gen=gen, _ws=ws: self._fetched(_gen, _ws, reply),
            failed=lambda error, _gen=gen, _ws=ws: self._failed(_gen, _ws, error),
        )

    def _fetched(self, gen, ws, reply):
        if gen != self._fetch_gen or ws != self.workspace:
            return
        self.fetching = False
        self.loaded_workspace = ws
        raw = reply["workschemes"]
        items = [{**item, "_workspace": ws} for item in (raw or ())]
        if self.filter_name:
            needle = self.filter_name.lower()
            items = [item for item in items if needle in item.get("name", "").lower()]
        self.items = items
        self.selected = max(0, min(self.selected, max(0, len(self.items) - 1)))
        if self.query("#rows"):
            self.draw()

    def _failed(self, gen, ws, error):
        if gen != self._fetch_gen or ws != self.workspace:
            return
        self.fetching = False
        self.loaded_workspace = None
        self.items = []
        self.error_text = str(error)
        self.notify(str(error), severity="warning")
        if self.query("#rows"):
            self.draw()

    def draw(self):
        self.query_one("#library-keys", Plain).update(shortcut_rows(
            self.size.width, "n new", "i inspect", "e adapt", "Enter run",
            "a args", "w folder", "r refresh", "Esc back",
        ))
        title = f"Orchestration · {session_list.tilde_path(self.workspace)}"
        self.query_one("#workscheme-title", Static).update(title)
        menu = self.menu()
        if self.error_text:
            menu.note(f"Error: {self.error_text}", "$error")
        elif self.fetching and not self.items:
            menu.note("Loading orchestrations…")
        elif not self.items:
            menu.note("No orchestrations found in this workspace.")
        else:
            for item in self.items:
                scope = session_list.scope_name(item["scope"])
                trust = "Trusted" if item.get("trusted") else "Approval required"
                tone = "$text-muted" if item.get("trusted") else "$warning"
                menu.item(item["name"], f"{scope:<10} {trust}", width=max(15, menu.width - 33),
                          mark=(design.ORCHESTRATION, tone), tone=tone)
        active = self.current()
        self.present(menu, self.preview(), category="Orchestration library",
                     value=session_list.scope_name(active["scope"]) if active else "")

    def current(self):
        if self.fetching or self.loaded_workspace is None or self.loaded_workspace != self.workspace:
            return None
        if not self.items:
            return None
        return self.items[max(0, min(self.selected, len(self.items) - 1))]

    def preview(self):
        item = self.current()
        if item is None:
            return "Press N to design a workflow for the global library."
        path = session_list.tilde_path(item.get("path") or "")
        if item["scope"] == "builtin":
            path = "Built-in"
        description = (item.get("description") or "").strip()
        if not item.get("trusted") and item.get("scope") == "project":
            action_hint = "Press Enter to review the source and SHA-256 before running."
        else:
            action_hint = "Trusted · press Enter to run and watch live."
        return "\n".join(part for part in (f"{item['name']} · {path}", description, action_hint) if part)

    def action_move(self, step):
        if self.items:
            self.selected = (self.selected + step) % len(self.items)
            self.draw()

    def action_refresh(self):
        self.fetch()
        self.draw()

    def set_workspace(self, workspace):
        """Switch discovery workspace, immediately clearing stale rows and reloading."""
        self.workspace = workspace
        self.fetch()
        if self.query("#rows"):
            self.draw()

    def action_change_workspace(self):
        def chosen(text):
            if text is None:
                return
            self.set_workspace(controller.resolve_workspace(text, self.zero.cwd))

        self.app.push_screen(
            PromptView("Workspace for orchestration:", text=self.workspace),
            chosen,
        )

    def action_inspect(self):
        item = self.current()
        if item is None:
            return

        def loaded(reply):
            if self.app.screen is not self or item is not self.current():
                return
            read = reply["workscheme"]
            if item["sha256"] != read["sha256"]:
                self.notify("The file changed. Press r to refresh.", severity="warning")
                return
            self.app.push_screen(TextView(
                f"{read['name']} · {read['scope']} · SHA-256 {read['sha256']}", read["source"],
            ))

        self.request(
            lambda: self.agents.workschemes(
                "read", name=item["name"], workspace=item["_workspace"], scope=item["scope"],
            ),
            then=loaded,
        )

    def action_new_design(self):
        self.design()

    def action_adapt(self):
        if item := self.current():
            self.design(item)

    def design(self, item=None):
        workspace = self.workspace
        example = {"name": item["name"], "scope": item["scope"]} if item else {}
        label = f"Adapt {item['name']}" if item else "New orchestration"

        def opened(reply):
            if self.app.screen is self:
                self.app.pop_screen()
                self.zero.open(reply["session"])

        def chosen(text):
            if not text or not text.strip() or self.workspace != workspace:
                return
            if item is not None and self.current() is not item:
                return

            session = self.zero.client.session
            draft = self.zero.runs_with() if session is None else None
            connection = self.zero.connection

            def launch():
                settings = draft if session is None else connection.runs_with(session)
                values = {k: settings[k] for k in ("model", "network") if settings.get(k)}
                if effort := settings.get("thinking_effort"):
                    values["effort"] = effort
                return connection.design_workscheme(
                    text.strip(), workspace=workspace, **example, **values,
                )

            self.request(launch, then=opened)

        self.app.push_screen(PromptView(
            f"{label} · What should the agents do?\nReview the source before saving in the global library.",
        ), chosen)

    def action_arguments(self):
        item = self.current()
        if item is None:
            return

        def chosen(text):
            if text is None or self.current() is not item:
                return
            try:
                values = parse_workscheme_args(text)
            except ValueError as error:
                self.notify(str(error), severity="error")
                return
            self.run_selected(values)

        properties = (item.get("args_schema") or {}).get("properties") or {}
        hint = f" ({', '.join(properties)})" if properties else ""
        self.app.push_screen(PromptView(f"Arguments as JSON or key=value{hint}"), chosen)

    def action_activate(self):
        item = self.current()
        if item is None:
            return
        if (item.get("args_schema") or {}).get("required"):
            self.action_arguments()
        else:
            self.run_selected()

    def run_selected(self, args=None):
        """Launch the selected workscheme asynchronously and open its live session."""
        item = self.current()
        if item is None:
            return
        name = item["name"]
        # Bind run strictly to the workspace recorded on the loaded row.
        row_workspace = item.get("_workspace") or self.loaded_workspace
        if not row_workspace:
            return
        run_args = {} if args is None else args

        def launched(reply):
            sid = reply["agent_id"]
            if self.app.screen is self:
                self.app.pop_screen()
            if sid:
                self.zero.open(sid)

        self.request(
            lambda: self.agents.run_workscheme(
                name, workspace=row_workspace, scope=item["scope"], args=run_args,
                expected_sha256=item.get("sha256"), wait_seconds=0,
            ),
            then=launched,
        )
