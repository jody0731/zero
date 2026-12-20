"""Terminal reference pages and focused prompts."""

from rich.cells import cell_len
from textual.binding import Binding
from textual.content import Content
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Input, OptionList, Static
from textual.widgets.option_list import Option

from apps.tui import controller, keybindings
from apps.tui.model_view import ModelFilter, model_label
from apps.tui.panels import Panel, Sections
from apps.tui.widgets import Plain


class TextView(Panel):
    """One text, the whole window. Esc goes back."""

    BINDINGS = [Binding("escape", "app.pop_screen", show=False),
                Binding("q", "app.pop_screen", show=False)]

    def __init__(self, title, body):
        super().__init__()
        self.title_text = title
        self.body = body

    def compose(self):
        yield Plain(self.title_text, classes="view-title")
        yield VerticalScroll(Plain(self.body, id="help"))
        yield Plain("↑↓ scroll · Esc back", classes="view-keys")


class HelpView(Panel):
    """Group keyboard and command references by how the terminal is configured."""

    BINDINGS = [
        Binding("escape,q", "app.pop_screen", show=False),
        Binding("left", "cycle(-1)", show=False, priority=True),
        Binding("right", "cycle(1)", show=False, priority=True),
    ]

    def compose(self):
        yield Sections(id="topics", classes="view-title")
        yield VerticalScroll(Plain(id="help"))
        yield Plain("←→ page · ↑↓ scroll · Esc back", classes="view-keys")

    def on_mount(self):
        self.topics = controller.help_topics(self.app.config["keys"])
        self.select_group("Guide")

    def on_resize(self):
        if self.is_mounted:
            self.draw()

    def action_cycle(self, step):
        names = list(self.topics)
        self.select_group(names[(names.index(self.topic) + step) % len(names)])

    def select_group(self, topic):
        self.topic = topic
        self.query_one(Sections).show_groups(self.topics, topic, {})
        self.draw()
        self.query_one(VerticalScroll).scroll_home(animate=False)

    def draw(self):
        rows = self.topics[self.topic]
        width = max(cell_len(name) for name, _ in rows) + 2
        stacked = self.topic == "Guide" or self.size.width < width + 41
        parts = []
        for key, text in rows:
            if parts:
                parts.append("\n\n" if stacked else "\n")
            parts.append((key, "bold $accent"))
            parts.extend(["\n" if stacked else " " * (width - cell_len(key)), text])
        self.query_one("#help", Plain).update(Content.assemble(*parts))


class Dialog(ModalScreen):
    def on_resize(self, event):
        self.set_class(event.size.height < 22, "compact")


class PromptView(Dialog):
    """One line asked: a title, a workspace, a yes. Enter answers; Esc drops.
    A secret one (an API key) shows dots for what is typed."""

    BINDINGS = [Binding("escape", "dismiss(None)", show=False)]

    def __init__(self, label, text="", secret=False, submit=None):
        super().__init__()
        self.label = label
        self.text = text
        self.secret = secret
        self.submit = submit

    def compose(self):
        with Vertical(classes="dialog"):
            with VerticalScroll(id="prompt-instructions"):
                yield Plain(self.label, classes="dialog-heading")
            yield Input(value=self.text, id="answer", password=self.secret,
                        placeholder="Hidden as you type" if self.secret else "")
            if self.submit:
                yield Button(self.submit, id="submit", compact=True)
            yield Plain("Enter confirm · Esc cancel", classes="dialog-keys")

    def on_mount(self):
        self.query_one("#answer").focus()

    def on_input_submitted(self, event):
        event.stop()
        if self.secret:
            event.input.value = ""
        self.dismiss(event.value)

    def on_button_pressed(self, event):
        if event.button.id == "submit":
            event.stop()
            answer = self.query_one("#answer", Input)
            value = answer.value
            if self.secret:
                answer.value = ""
            self.dismiss(value)


class ChoiceView(Dialog):
    """A short menu, optionally backed by a searchable model directory."""

    BINDINGS = [Binding("escape", "dismiss(None)", show=False),
                Binding("tab", "scope", priority=True, show=False)]

    def __init__(self, label, choices, current=None, values=None, disabled=(), *,
                 directory=None, actions=()):
        """`values`: what each choice gives back, when not the choice itself."""
        super().__init__()
        self.label = label
        self.choices = self.shortlist = [*choices, *actions]
        self.current = current
        self.values = values
        self.disabled = disabled
        self.directory = None if directory is None else list(dict.fromkeys([*choices, *directory]))
        self.actions = actions
        self.expanded = False
        self.typed = False
        self.model_width = None

    def rows(self):
        for choice in self.choices:
            mark = "● " if choice == self.current else "  "
            label = f"Use model ID  {choice}" if self.typed else choice
            if self.model_width:
                label = model_label(label, self.model_width, 2)
            yield Option(Content.assemble((mark, "$accent"), label),
                         id=choice if self.directory is not None else None,
                         disabled=choice in self.disabled)

    def compose(self):
        with Vertical(classes="dialog", id="model-dialog" if self.directory is not None else None):
            with VerticalScroll(id="choice-instructions"):
                yield Plain(self.label, classes="dialog-heading")
            if self.directory is not None:
                with Horizontal(id="model-search"):
                    yield ModelFilter(placeholder="Find any model", id="find-model")
                    yield Button("Show all", id="model-scope", compact=True)
            yield OptionList(*self.rows())
            yield Plain("↑↓ move · Enter choose · Esc back", classes="dialog-keys")

    def on_mount(self):
        options = self.query_one(OptionList)
        if self.current in self.choices:
            options.highlighted = self.choices.index(self.current)
        if self.directory is None:
            options.focus()
        else:
            self.query_one(Input).focus()
            self.show_keys()

    def on_resize(self):
        if self.directory is not None and self.query(".dialog-keys"):
            self.show_keys()
            self.call_after_refresh(self.fit_models)

    def fit_models(self):
        if not self.query(OptionList):
            return
        options = self.query_one(OptionList)
        # Allow two cells for the selection mark and one for scrolling.
        width = max(10, options.size.width - 3)
        if width != self.model_width:
            self.model_width = width
            selected = options.highlighted
            options.set_options(self.rows())
            options.highlighted = selected

    def show_keys(self):
        keys = "Tab list · Enter pick · Esc back" if self.size.width < 59 else (
            "Tab switch list · ↑↓ move · Enter pick · Esc back"
        )
        self.query_one(".dialog-keys", Plain).update(keys)

    def check_action(self, action, parameters):
        return action != "scope" or self.directory is not None

    def action_scope(self):
        search = self.query_one(Input)
        self.expanded = not (self.expanded or search.value.strip())
        search.value = ""
        self.filter_models()
        search.focus()

    def on_button_pressed(self, event):
        event.stop()
        self.action_scope()

    def on_input_changed(self, event):
        event.stop()
        self.filter_models()

    def filter_models(self):
        query = self.query_one(Input).value.strip()
        expand = self.expanded or bool(query)
        self.query_one(Button).label = "Shortlist" if expand else "Show all"
        self.choices = self.shortlist
        if expand:
            self.choices = ([name for name in self.directory if query.casefold() in name.casefold()]
                            if query else [*self.directory, *self.actions])
        self.typed = bool(query) and not self.choices
        if self.typed:
            self.choices = [query]
        options = self.query_one(OptionList)
        options.set_options(self.rows())
        options.highlighted = self.choices.index(self.current) if self.current in self.choices else 0

    def on_option_list_option_selected(self, event):
        event.stop()
        if self.directory is not None:
            self.dismiss(event.option_id)
        else:
            values = self.values or self.choices
            self.dismiss(values[event.option_index])


class KeyCaptureView(ModalScreen):
    """Takes the next key pressed, whatever it is: the app's own keys are off
    while it shows (Zero.check_action). Esc cancels. A plain character would
    type into the input, so it isn't taken."""

    def __init__(self, what):
        super().__init__()
        self.what = what

    def compose(self):
        yield Plain(self.ask())

    def ask(self, problem=""):
        return f"{problem}Press the new key for: {self.what}\n\nEsc cancels."

    def on_key(self, event):
        event.stop()
        event.prevent_default()
        if event.key == "escape":
            self.dismiss(None)
        elif event.key in keybindings.RESERVED_KEYS:
            self.query_one(Static).update(self.ask(
                f"{keybindings.pretty(event.key)} moves in the lists and edits the "
                "input, so it stays theirs.\n\n"
            ))
        elif event.is_printable and not event.key.startswith(("ctrl+", "alt+")):
            self.query_one(Static).update(self.ask(
                f"{event.key} types into the input: choose a key with Ctrl or "
                "Alt, or a function key.\n\n"
            ))
        else:
            self.dismiss(event.key)
