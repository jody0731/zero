"""Model search and per-server display choices for Connections."""

from rich.cells import cell_len, chop_cells
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.content import Content
from textual.widgets import Button, Input, OptionList
from textual.widgets.option_list import Option

from apps.tui.panels import Panel, Sections
from apps.tui.widgets import Plain


def model_label(name, width, indent, *, pad=False):
    """Wrap an ID at a separator where possible, keeping its mark on the first line."""
    lines = []
    while cell_len(name) > width:
        head = chop_cells(name, width)[0]
        cut = max(head.rfind(mark) for mark in "/-_:") + 1
        if cut > len(head) // 2:
            head = head[:cut]
        lines.append(head)
        name = name[len(head):]
    if pad:
        name += " " * (width - cell_len(name))
    return ("\n" + " " * indent).join([*lines, name])


class ModelFilter(Input):
    """Keep typing in the search field while moving the selection below it."""

    def on_key(self, event):
        if event.key in ("up", "down", "pageup", "pagedown"):
            event.stop()
            options = self.screen.query_one(OptionList)
            action = {"down": options.action_cursor_down, "up": options.action_cursor_up,
                      "pageup": options.action_page_up, "pagedown": options.action_page_down}
            action[event.key]()

    def on_input_submitted(self, event):
        event.stop()
        self.screen.query_one(OptionList).action_select()


class ModelsView(Panel):
    """A server's shortlist, separate from its current directory and the default."""

    BINDINGS = [
        Binding("escape", "back", show=False),
        Binding("tab", "cycle(1)", priority=True, show=False),
        Binding("shift+tab", "cycle(-1)", priority=True, show=False),
        Binding("ctrl+r", "reset", priority=True, show=False),
    ]
    groups = ("All", "Enabled", "Reasoning")

    def __init__(self, zero, server, directory, default):
        super().__init__()
        self.connection = zero.connection
        self.server_name = server["name"]
        self.prefix = server["model_prefix"]
        self.server_title = server["title"]
        self.default = default
        self.active = zero.session_value("model")
        picker = directory["picker"]
        self.saved = self.requested = picker["saved"]
        self.suggested = picker.get("suggested", [])
        self.reasoning = set(picker.get("reasoning", ()))
        self.error = picker.get("error")
        self.refresh_error = directory.get("error")
        self.listed = set(directory["models"])
        # A check should not move the row that was just checked.
        self.models = list(dict.fromkeys([*self.enabled(), *directory["models"]]))
        self.group = self.groups[0]
        self.saving = self.leaving = False

    def enabled(self):
        return self.suggested if self.requested is None else self.requested

    def action_back(self):
        if self.saving:
            self.leaving = True
        else:
            self.app.pop_screen()

    def compose(self):
        yield Plain(f"Connections  /  {self.server_title}  /  Models", classes="view-title")
        with Vertical(id="manage-models"):
            with Horizontal(id="model-summary"):
                yield Plain(id="enabled-count")
                yield Button("Use suggestions", id="reset-models", compact=True)
            yield Sections(id="sections")
            yield ModelFilter(placeholder="Find a model", id="model-query")
            yield Plain(id="model-notice")
            yield OptionList(markup=False, id="model-list")
        yield Plain("↑↓ move · Enter toggle · Tab filter · Ctrl+R reset · Esc back", classes="view-keys")

    def on_mount(self):
        self.draw()
        self.query_one(ModelFilter).focus()

    def on_resize(self):
        if self.is_mounted and self.query("#model-list"):
            self.draw()

    def select_group(self, group):
        self.group = group
        self.draw(first=True)
        self.query_one(ModelFilter).focus()

    def action_cycle(self, step):
        self.select_group(self.groups[(self.groups.index(self.group) + step) % len(self.groups)])

    def on_input_changed(self, event):
        event.stop()
        self.draw(first=True)

    def draw(self, *, first=False, problem=None):
        options = self.query_one(OptionList)
        self.set_class(self.size.width < 44, "narrow")
        self.query_one(Button).label = "Reset" if self.size.width < 44 else "Use suggestions"
        if self.size.width < 64:
            self.query_one(".view-keys", Plain).update("Enter toggle · Tab filter · ^R reset · Esc")
        else:
            self.query_one(".view-keys", Plain).update("↑↓ move · Enter toggle · Tab filter · Ctrl+R reset · Esc back")
        selected = options.highlighted or 0
        offset = options.scroll_y
        enabled = set(self.enabled())
        query = self.query_one(ModelFilter).value.strip().casefold()
        self.query_one(Sections).show_groups(self.groups, self.group, {})
        rows = []
        width = max(24, min(96, self.size.width) - 6)
        for model in self.models:
            checked = model in enabled
            if (query not in model.casefold()
                    or self.group == "Enabled" and not checked
                    or self.group == "Reasoning" and model not in self.reasoning
                    or model not in self.listed and not checked):
                continue
            tags = []
            if model not in self.listed:
                tags.append("Unlisted")
            if model == self.active:
                tags.append("Current")
            if model == self.default:
                tags.append("Default")
            if model in self.reasoning:
                tags.append("Reasoning")
            detail = " · ".join(tags) if width > 64 else next(iter(tags), "")
            label = model.removeprefix(self.prefix)
            room = max(10, width - 5 - len(detail))
            title = model_label(label, room, 4, pad=True)
            mark = ("[✓] ", "bold $accent") if checked else ("[ ] ", "$text-muted")
            row = Content.assemble(mark, title, (" " + detail, "$secondary"))
            rows.append(Option(row, id=model, disabled=bool(self.error)))
        options.set_options(rows)
        if rows:
            options.highlighted = 0 if first else min(selected, len(rows) - 1)
            if offset and not first:
                options.scroll_to(y=offset, animate=False, immediate=True)
                options.scroll_to_highlight()
        message = self.error or problem
        if not message and not rows:
            message = ("No matching models." if query else
                       "No models enabled. Choose All to add some." if self.group == "Enabled" else
                       "No reasoning support reported." if self.group == "Reasoning" else
                       "No models listed.")
        if self.refresh_error:
            warning = f"Showing saved models. {self.refresh_error}"
            message = f"{message}\n{warning}" if message else warning
        notice = self.query_one("#model-notice", Plain)
        notice.update(message or "")
        notice.display = bool(message)
        self.summary()

    def summary(self):
        mode = "Automatic" if self.saved is None else "Custom"
        status = "Saving…" if self.saving else mode
        self.query_one("#enabled-count", Plain).update(f"{len(self.enabled())} enabled · {status}")
        self.query_one(Button).disabled = self.requested is None or bool(self.error)

    def on_key(self, event):
        if isinstance(self.focused, OptionList):
            if event.key == "space":
                event.stop()
                self.focused.action_select()
            elif event.character and event.character.isprintable():
                event.stop()
                field = self.query_one(ModelFilter)
                field.focus()
                field.insert_text_at_cursor(event.character)

    def on_option_list_option_selected(self, event):
        event.stop()
        model = event.option_id
        selected = self.enabled()
        self.save([name for name in selected if name != model] if model in selected
                  else [*selected, model])

    def on_button_pressed(self, event):
        event.stop()
        self.action_reset()

    def action_reset(self):
        if self.requested is not None:
            self.save(None)

    def save(self, models):
        if self.error:
            return
        self.requested = models
        pending = self.saving
        self.saving = True
        self.draw()
        if not pending:
            self.persist()

    def persist(self):
        """Base the next write on the last confirmed list, even during fast edits."""
        previous, models = self.saved, self.requested

        def done(_):
            self.saved = models
            if self.requested != models:
                self.persist()
                return
            self.saving = False
            if self.leaving and self.app.screen is self:
                self.app.pop_screen()
            else:
                self.leaving = False
                self.summary()

        def failed(error):
            self.saving = self.leaving = False
            self.requested = self.saved
            self.draw(problem=str(error))

        self.request(lambda: self.connection.set_model_picker(self.server_name, previous, models),
                     then=done, failed=failed)
