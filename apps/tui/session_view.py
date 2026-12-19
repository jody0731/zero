"""The session view: the transcript, and docked at the bottom the attention
line, the input or the ask's box, and the status line."""

from textual.binding import Binding
from textual.content import Content
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.geometry import Region
from textual.screen import Screen
from textual.widgets import Static

from apps.tui import controller, design
from apps.tui.find_view import FindView
from apps.tui.rail import SessionRail
from apps.tui.widgets import MessageBox, Plain, Transcript, placeholder


class CommandMenu(Plain):
    def on_click(self, event):
        offset = event.get_content_offset(self)
        if offset and 0 <= offset.y < len(self.screen.offered):
            self.screen.choice = offset.y
            self.screen.action_tab()
            self.app.focus_input()


class SessionView(Screen):
    BINDINGS = [
        Binding("ctrl+b", "rail", show=False, priority=True, id="rail"),
        Binding("ctrl+f", "find", show=False, priority=True, id="find"),
        Binding("pageup", "page(-1)", priority=True, show=False, id="page_up"),
        Binding("pagedown", "page(1)", priority=True, show=False, id="page_down"),
        Binding("ctrl+t", "toggle_folds", show=False, id="toggle_folds"),
        Binding("ctrl+end", "to_end", show=False, priority=True, id="to_end"),
        # While a / list shows: choose in it, complete the chosen one
        Binding("up", "choose(-1)", show=False, priority=True),
        Binding("down", "choose(1)", show=False, priority=True),
        # Completes the chosen command while a / list shows; else the list
        # of sessions
        Binding("tab", "tab", show=False, priority=True, id="switch_view"),
        Binding("shift+tab", "app.cycle_mode", show=False, priority=True,
                id="cycle_mode"),
    ]

    def __init__(self):
        super().__init__()
        self.offered = []
        self.choice = 0
        self.rail = SessionRail(id="rail")
        self.show_rail = True
        self.rail_source = None

    def check_action(self, action, parameters):
        if action == "choose":
            return bool(self.offered)
        return True

    def on_screen_resume(self):
        # Back from another view: what changed meanwhile shows at once, and
        # the cursor is in the input, with no click after each switch
        self.app.draw()
        self.app.focus_input()

    def offer(self, rows):
        """The completions and descriptions listed above the input."""
        if rows == self.offered:
            return
        self.offered, self.choice = rows, 0
        self.draw_offer()

    def draw_offer(self):
        listing = self.query_one("#commands", Static)
        scroll = self.query_one("#command-menu", VerticalScroll)
        scroll.display = listing.display = bool(self.offered)
        parts = []
        width = max(18, self.conversation_width - 7)
        label = min(24, max((len(name) + 2 for name, _ in self.offered), default=0), width // 2)
        for n, (name, about) in enumerate(self.offered):
            here = n == self.choice
            if n:
                parts.append("\n")
            name = design.fit(name, label, pad=True)
            detail = design.fit(about, width - label, pad=here)
            parts.append((name, "bold $accent on $panel" if here else "$foreground"))
            parts.append((detail, "$foreground on $panel" if here else "$text-muted"))
        listing.update(Content.assemble(*parts))
        if self.offered:
            self.call_after_refresh(scroll.scroll_to_region, Region(0, self.choice, 1, 1),
                                    animate=False, immediate=True)

    def chosen(self):
        """The command chosen in the list, if one shows."""
        return self.offered[self.choice][0] if self.offered else None

    def action_choose(self, step):
        self.choice = (self.choice + step) % len(self.offered)
        self.draw_offer()

    def action_tab(self):
        if not self.offered:
            self.app.action_sessions()
            return
        self.query_one("#message", MessageBox).value = self.chosen() + " "

    def compose(self):
        yield self.rail
        with Vertical(id="conversation"):
            with Horizontal(id="headline"):
                yield Plain(Content.assemble(("ZER", "bold"), ("O", "bold $error")), id="brand")
                yield Plain(id="title")
                yield Plain(id="state")
            yield Plain(id="welcome")
            yield Transcript(id="transcript")
            yield Plain(id="more")
            yield Plain(id="attention")
            with VerticalScroll(id="askbox", can_focus=False):
                yield Plain(classes="head")
            yield Plain(id="decision")
            yield MessageBox(id="reply")
            yield Plain(id="progress")
            with VerticalScroll(id="command-menu", can_focus=False):
                yield CommandMenu(id="commands")
            yield Plain(id="attachments")
            yield MessageBox(id="message", placeholder=placeholder(self.app.keys))
            with Horizontal(id="foot"):
                yield Plain(id="status")
                yield Plain(id="hints")

    @property
    def conversation_width(self):
        return min(self.size.width - (30 if self.rail.display else 0), 110)

    def on_resize(self):
        self.set_class(self.size.height < 23 or self.size.width < 64, "compact")
        self.rail.display = self.show_rail and self.size.width >= 118 and self.size.height >= 24
        self.query_one("#brand").display = not self.rail.display and self.size.width >= 64
        if self.offered:
            self.draw_offer()
        if self.app.is_running:
            self.app.draw()

    def action_rail(self):
        if self.size.width < 118 or self.size.height < 24:
            self.app.action_sessions()
            return
        self.show_rail = not self.show_rail
        self.on_resize()
        self.app.focus_input()

    def navigation(self, status, empty):
        if self.rail.display:
            source = self.app.lists.sessions, self.app.client.session, self.app.keys, self.app.update_available
            if not self.rail_source or any(
                new is not old for new, old in zip(source, self.rail_source)
            ):
                self.rail_source = source
                self.rail.draw()
        caption = self.query_one("#state", Static)
        caption.display = status != "new session"
        word = "waiting" if status == "waiting for you" else status
        icon = design.ORCHESTRATION if self.app.client.is_python_run else "●"
        caption.update(Content.assemble((f"{icon} {word}", design.ink(status))))
        welcome = self.query_one("#welcome", Static)
        welcome.display = empty and not self.offered and not self.app.client.is_python_run and self.size.height >= 14
        self.query_one(Transcript).display = not welcome.display
        if welcome.display:
            parts = []
            if not self.rail.display and self.size.height >= 23:
                parts.extend([design.wordmark(), "\n\n"])
            parts.append(("What are we working on?", "bold"))
            if self.size.height >= 16:
                parts.extend(["\n\n", design.hints(
                    self.conversation_width - 2, ("/help", "shortcuts"),
                    ("/attach", "file"), ("/model", "choose model"),
                )])
            welcome.update(Content.assemble(*parts))

    def show_status(self, pieces):
        key = self.app.first_key
        width = self.conversation_width - 4
        if self.offered:
            tips = [("↑↓", "choose"), (key("switch_view"), "complete"), ("Enter", "run")]
        elif self.app.client.ask:
            tips = []
        else:
            tips = [("/", "commands"), (key("switch_view"), "sessions")]
            if self.rail.display:
                tips.append((key("rail"), "rail"))
            elif self.app.client.session:
                tips.append((key("find"), "find"))
            tips.append((key("cycle_mode"), "mode"))
        if self.app.update_available:
            tips.insert(0, ("/update", "available"))
        line = controller.fit(pieces, max(10, width))
        mode, _, rest = line.partition(" · ")
        text = Content.assemble((mode, "bold $foreground"), " · " + rest if rest else "")
        self.query_one("#status", Static).update(text)
        self.query_one("#hints", Static).update(design.hints(width - text.cell_length - 3, *tips))

    def action_find(self):
        if sid := self.app.client.session:
            self.app.push_screen(FindView(sid))

    def action_toggle_folds(self):
        self.query_one(Transcript).toggle_folds()

    def action_to_end(self):
        self.query_one(Transcript).to_end()

    def action_page(self, direction):
        transcript = self.query_one(Transcript)
        if self.query_one("#askbox").display:
            transcript = self.query_one("#askbox", VerticalScroll)
        # Leave one line of overlap, even when the terminal repeats the key.
        step = max(1, transcript.scrollable_content_region.height - 1)
        transcript.scroll_to(y=transcript.scroll_y + direction * step, immediate=True, animate=False)
