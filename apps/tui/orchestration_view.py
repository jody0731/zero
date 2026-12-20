"""Browse and edit orchestration skills, then start a lead session."""

from uuid import uuid4

from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.widgets import Input, OptionList, TextArea

from apps.tui.panels import Panel
from apps.tui.widgets import Plain

ORIGINS = {"builtin": "Built in", "project": "Project", "zero": "My skills", "user": "Shared skills"}


class EditOrchestrationSkill(Panel):
    BINDINGS = [
        Binding("escape", "dismiss(None)", show=False, priority=True),
        Binding("ctrl+s", "save", show=False, priority=True),
        Binding("f6", "scope", show=False, priority=True),
    ]

    DEFAULT_CSS = """
    EditOrchestrationSkill Input { height: 3; }
    EditOrchestrationSkill TextArea { height: 1fr; min-height: 3; }
    EditOrchestrationSkill.compact Input { height: 1; border: none; }
    """

    def __init__(self, connection, workspace, item):
        super().__init__()
        self.connection = connection
        self.workspace = workspace
        self.item = item
        self.project = item["found_in"] == "project"
        self.saving = False

    def compose(self):
        yield Plain(classes="view-title", id="destination")
        yield Plain("Name · change to fork")
        yield Input(value=self.item["name"], id="name")
        yield Plain("Description")
        yield Input(value=self.item["description"], id="description")
        yield Plain("Instructions")
        yield TextArea(self.item["instructions"], id="instructions", tab_behavior="focus")
        yield Plain("Ctrl+S save · F6 switch scope · Esc cancel", classes="view-keys")

    def on_mount(self):
        self.show_scope()
        self.query_one(TextArea).focus()

    def show_scope(self):
        scope = ORIGINS["project" if self.project else "zero"]
        self.query_one("#destination").update("Edit orchestration skill  /  " + scope)

    def action_scope(self):
        self.project = not self.project
        self.show_scope()

    def action_save(self):
        if self.saving:
            return
        name = self.query_one("#name", Input).value.strip()
        own = self.item["found_in"] == ("project" if self.project else "zero")
        revision = self.item["revision"] if name == self.item["name"] and own else ""
        payload = {
            "message": "skills/orchestration/save", "id": str(uuid4()), "workspace": self.workspace,
            "scope": "project" if self.project else "user", "name": name,
            "description": self.query_one("#description", Input).value,
            "instructions": self.query_one(TextArea).text, "revision": revision,
        }

        def failed(error):
            self.saving = False
            self.notify(str(error), severity="error")

        self.saving = True
        self.request(lambda: self.connection.call(payload), lambda reply: self.dismiss(reply["name"]), failed)


class OrchestrationView(Panel):
    BINDINGS = [
        Binding("escape", "app.pop_screen", show=False),
        Binding("e", "edit", show=False),
    ]
    DEFAULT_CSS = """
    OrchestrationView OptionList { height: auto; max-height: 35%; border: none; margin: 1 0; }
    OrchestrationView #skill-preview { height: 1fr; padding: 0 1; }
    """

    def __init__(self, zero):
        super().__init__()
        self.zero = zero
        self.connection = zero.connection
        self.workspace = str(zero.client.workspace or zero.cwd)
        self.project = (zero.row() or {}).get("project_id") or zero.client.project_id
        self.items = []
        self.item = None
        self.launch_ids = {}
        self.starting = False
        self.generation = 0

    def compose(self):
        yield Plain("Orchestration  /  " + self.workspace, classes="view-title")
        yield OptionList()
        yield VerticalScroll(Plain("Loading orchestration skills…", id="instructions"), id="skill-preview")
        yield Plain("Enter launch · E edit or fork · Tab scroll · Esc back", classes="view-keys")

    def on_mount(self):
        self.query_one(OptionList).focus()
        self.load()

    def load(self, name=None):
        self.generation += 1
        version = self.generation
        self.item = None
        payload = {"message": "skills/orchestration/list", "workspace": self.workspace}
        if name:
            payload["name"] = name

        def received(reply):
            if self.generation != version:
                return
            options = self.query_one(OptionList)
            items = reply["skills"]
            labels = [(row["name"], row["found_in"]) for row in items]
            index = next((i for i, row in enumerate(items) if row["name"] == name), 0)
            if labels != [(row["name"], row["found_in"]) for row in self.items] or name is None:
                self.items = items
                options.clear_options()
                options.add_options(f"/{name}    {ORIGINS[origin]}" for name, origin in labels)
                options.highlighted = index if items else None
            if not items:
                self.query_one("#instructions").update("No orchestration skills in this folder.")
            elif "instructions" not in items[index]:
                self.load(items[index]["name"])
            else:
                self.item = items[index]
                self.query_one("#instructions").update(self.item["description"] + "\n\n" + self.item["instructions"])
                self.query_one("#skill-preview").scroll_home(animate=False)

        self.request(lambda: self.connection.call(payload), received)

    def on_option_list_option_highlighted(self, event):
        if event.option_index != event.option_list.highlighted or event.option_index >= len(self.items):
            return
        name = self.items[event.option_index]["name"]
        if not self.item or name != self.item["name"]:
            self.load(name)

    def action_edit(self):
        if self.item and not self.starting:
            self.app.push_screen(EditOrchestrationSkill(self.connection, self.workspace, self.item),
                                 lambda name: self.load(name) if name else None)

    def on_option_list_option_selected(self, event):
        if self.item and not self.starting and self.item["name"] == self.items[event.option_index]["name"]:
            name = self.item["name"]
            self.zero.ask_line(f"/{name}  ·  What should the lead agent do?", "",
                               lambda task: self.launch(name, task.strip()))

    def launch(self, name, task):
        if not task or self.starting:
            return
        text = f"/{name} {task}"
        request_id = self.launch_ids.setdefault(text, str(uuid4()))
        mode, network, model = self.zero.mode, self.zero.network, self.zero.model

        def start():
            return self.connection.send(text, workspace=self.workspace, project_id=self.project,
                                        request_id=request_id, model=model, network=network, mode=mode)

        def opened(reply):
            self.zero.pop_screen()
            self.zero.open(reply["session"])

        def failed(error):
            self.starting = False
            self.notify(str(error), severity="error")

        self.starting = True
        self.request(start, opened, failed)
