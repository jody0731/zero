"""Browse and edit the same System Prompts as the Workbench."""

import json

from textual.binding import Binding
from textual.containers import Horizontal, VerticalScroll
from textual.widgets import OptionList, TextArea

from apps.tui.dialogs import TextView
from apps.tui.panels import Panel, Sections
from apps.tui.widgets import Plain, shortcut_rows


ZONES = ("Files", "System", "Tools", "Notices", "Live Preview")
FILES = {"soul": "SOUL.md", "user": "User ZERO.md", "project": "Project ZERO.md"}


def label(row):
    name = FILES[row["block"]] if row["zone"] == "Files" else row["id"]
    if row.get("purpose"):
        name += " · first-use template"
    if row.get("problem"):
        return name + "  !"
    if row.get("drift"):
        return name + "  · Shipped text changed"
    return name + ("  · Customized" if row.get("customized") else "")


def fields(item):
    return item.get("purpose") or item.get("path") or "  ".join("{" + key + "}" for key in item["placeholders"])


class EditPrompt(Panel):
    BINDINGS = [
        Binding("escape", "back", show=False, priority=True),
        Binding("ctrl+s", "save", show=False, priority=True),
        Binding("f6", "diff", show=False, priority=True),
    ]
    DEFAULT_CSS = """
    EditPrompt TextArea { height: 1fr; min-height: 3; }
    EditPrompt #feedback { max-height: 4; color: $text-muted; }
    EditPrompt #feedback.problem { color: $error; }
    """

    def __init__(self, parent, item):
        super().__init__()
        self.studio = parent
        self.item = item
        self.version = 0
        self.saving = False
        self.timer = None

    def compose(self):
        yield Plain(label(self.item), classes="view-title")
        yield Plain(fields(self.item))
        yield TextArea(self.item["source"], tab_behavior="focus")
        yield Plain(self.item["problem"], id="feedback")
        yield Plain("Ctrl+S save · F6 diff · Esc back", classes="view-keys")

    def on_mount(self):
        self.query_one(TextArea).focus()

    def on_text_area_changed(self):
        self.version += 1
        if self.timer:
            self.timer.stop()
        self.timer = self.set_timer(.2, self.check_text)

    def feedback(self, text, problem=False):
        box = self.query_one("#feedback")
        box.set_class(problem, "problem")
        box.update(text)

    def check_text(self, diff=False):
        if self.saving or self not in self.app.screen_stack:
            return
        generation = self.version
        text = self.query_one(TextArea).text

        def display(reply):
            if generation != self.version or self.saving:
                return
            item = reply["item"]
            error = item.get("problem")
            self.feedback(error or ("Valid template" if self.item.get("purpose") else
                                    "Valid · changes apply on the next turn"), bool(error))
            if diff and not error and self.app.screen is self:
                self.app.push_screen(TextView("Changes from default", item["diff"] or "Matches default."))

        self.request(lambda: self.studio.call("validate", prompt=self.item["id"], text=text),
                     display, lambda error: self.feedback(str(error), True))

    def action_diff(self):
        self.check_text(diff=True)

    def action_save(self):
        if self.saving:
            return
        self.saving = True
        self.version += 1
        editor = self.query_one(TextArea)
        editor.read_only = True
        text = editor.text

        def failed(error):
            self.saving = False
            editor.read_only = False
            self.feedback(str(error), True)

        self.request(lambda: self.studio.call("set", prompt=self.item["id"],
                     text=text, revision=self.item["revision"]), lambda _: self.dismiss(True), failed)

    def action_back(self):
        if self.saving:
            return
        def discard(answer):
            if answer.strip().lower() in ("y", "yes"):
                self.dismiss(False)
        if self.query_one(TextArea).text != self.item["source"]:
            self.studio.zero.ask_line("Discard this edit? y or n", "", discard)
        else:
            self.dismiss(False)


class SystemPromptsView(Panel):
    BINDINGS = [
        Binding("escape", "app.pop_screen", show=False),
        Binding("left", "cycle(-1)", show=False, priority=True),
        Binding("right", "cycle(1)", show=False, priority=True),
        Binding("d", "diff", show=False),
        Binding("b", "original", show=False),
        Binding("r", "reset(False)", show=False),
        Binding("shift+r", "reset(True)", show=False),
        Binding("p", "preview", show=False),
        Binding("slash", "find", show=False),
    ]
    DEFAULT_CSS = """
    SystemPromptsView OptionList { padding: 0 1; border: none; width: 38%; height: 1fr; }
    SystemPromptsView #prompt-scroll { width: 1fr; padding: 0 2; border-left: solid $panel; }
    SystemPromptsView.stacked Horizontal { layout: vertical; }
    SystemPromptsView.stacked OptionList { height: 34%; width: 100%; }
    SystemPromptsView.stacked #prompt-scroll {
        height: 1fr; width: 100%; border: none; border-top: solid $panel; padding: 0 1;
    }
    """

    def __init__(self, zero):
        super().__init__()
        self.zero = zero
        self.connection = zero.connection
        sid = zero.client.session
        self.where = {"session": sid} if sid else {"workspace": str(zero.client.workspace or zero.cwd)}
        self.route = {} if sid else {key: value for key, value in zero.runs_with().items()
                                    if key in ("model", "mode", "network") and value}
        self.zone = "System"
        self.rows = []
        self.blocks = []
        self.item = None
        self.version = 0
        self.loading = False
        self.filter = ""

    def compose(self):
        yield Plain("System Prompts", classes="view-title")
        yield Sections()
        with Horizontal():
            yield OptionList()
            yield VerticalScroll(Plain("Reading…", id="prompt-detail"), id="prompt-scroll")
        yield Plain(classes="view-keys")

    def on_mount(self):
        self.load()

    def on_resize(self):
        self.set_class(self.size.width < 84, "stacked")
        self.draw_tabs()

    def draw_tabs(self):
        names = {"Live Preview": "Live"} if self.size.width < 52 else {}
        self.query_one(Sections).show_groups(ZONES, self.zone, names)
        keys = ["←→ section", "Tab scroll", "Esc back"]
        if self.zone != "Live Preview":
            keys[1:1] = ["Enter edit", "/ find", "D diff", "B default", "R reset", "⇧R owner", "P preview"]
        self.query_one(".view-keys").update(shortcut_rows(self.size.width, *keys))

    def call(self, action, **fields):
        return self.connection.call({"message": "prompts/" + action, **self.where, **fields})

    def load(self, selected="prompt.identity"):
        self.version += 1
        self.loading = True
        self.item = None

        def received(reply):
            self.loading = False
            self.blocks = reply["blocks"]
            self.select_group(self.zone, selected)

        def failed(error):
            self.loading = False
            self.problem(error)

        self.request(lambda: self.call("list"), received, failed)

    def problem(self, error):
        self.detail(str(error))

    def detail(self, text):
        self.query_one("#prompt-detail").update(text)
        self.query_one("#prompt-scroll").scroll_home(animate=False)

    def action_cycle(self, direction):
        self.select_group(ZONES[(ZONES.index(self.zone) + direction) % len(ZONES)])

    def action_preview(self):
        self.select_group("Live Preview")

    def action_find(self):
        def apply(value):
            self.filter = value.strip().casefold()
            self.select_group(self.zone)
        if self.zone != "Live Preview":
            self.zero.ask_line("Find in " + self.zone + " (empty clears)", self.filter, apply)

    def select_group(self, name, selected=None):
        if self.zone != name:
            self.filter = ""
        self.zone = name
        self.draw_tabs()
        if self.loading:
            return
        self.version += 1
        self.item = None
        generation = self.version
        options = self.query_one(OptionList)
        options.clear_options()
        options.display = name != "Live Preview"
        self.detail("Reading…")
        if not options.display:
            def show(reply):
                if generation != self.version:
                    return
                p = reply["preview"]
                self.detail(
                    f"{p['model']} · {p['system_tokens']} system + {p['tool_tokens']} tool tokens"
                    f"\n{p['count_method']}\n\n{p['system']}\n\n" + json.dumps(p["tools"], indent=2, ensure_ascii=False)
                )
            self.query_one("#prompt-scroll").focus()
            self.request(lambda: self.call("render", **self.route), show,
                         lambda exc: self.problem(exc) if generation == self.version else None)
            return
        options.focus()
        self.rows = [item for item in self.blocks if item["zone"] == name and self.filter in label(item).casefold()]
        if not self.rows:
            self.detail("No matches. Press / to change your search.")
            return
        options.add_options(label(row) for row in self.rows)
        options.highlighted = next((i for i, row in enumerate(self.rows) if row["id"] == selected), 0)

    def on_option_list_option_highlighted(self, event):
        if self.zone == "Live Preview" or event.option_index != event.option_list.highlighted:
            return
        name = self.rows[event.option_index]["id"]
        self.item = None
        self.version += 1
        generation = self.version
        self.detail("Reading…")

        def show(reply):
            if generation != self.version:
                return
            row = self.item = reply["item"]
            self.detail("\n\n".join(line for line in (
                label(row), fields(row), row["problem"], row["source"],
            ) if line))

        self.request(lambda: self.call("show", prompt=name), show,
                     lambda exc: self.problem(exc) if generation == self.version else None)

    def on_option_list_option_selected(self, event):
        row = self.item
        if row and self.rows[event.option_index]["id"] == row["id"]:
            self.app.push_screen(EditPrompt(self, row), lambda saved: self.load(row["id"]) if saved else None)

    def action_diff(self):
        if self.item:
            self.app.push_screen(TextView("Changes from default", self.item["diff"] or "Matches default."))

    def action_original(self):
        if self.item:
            self.app.push_screen(TextView("Default · " + self.item["id"], self.item["default"]))

    def action_reset(self, owner):
        row = self.item
        if not row or (owner and row["zone"] == "Files"):
            return
        name = row["owner"] if owner else row["id"]

        def confirm(answer):
            if answer.lower().strip() in ("y", "yes"):
                self.request(lambda: self.call("reset", prompt=name, revision=row["revision"]),
                             lambda reply: self.load(row["id"]))
        self.zero.ask_line(f"Restore {name} to default? y or n", "", confirm)
