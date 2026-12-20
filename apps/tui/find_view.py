"""Find literal text in this session's active transcript, across page boundaries."""

from array import array
from bisect import bisect_right
import re

from textual.binding import Binding
from textual.content import Content
from textual.containers import VerticalScroll
from textual.widgets import Input

from apps.tui.panels import Panel
from apps.tui.widgets import Plain
from client import render


class FindView(Panel):
    BINDINGS = [
        Binding("escape", "app.pop_screen", show=False),
        Binding("enter,down", "move(1)", priority=True, show=False),
        Binding("shift+enter,up", "move(-1)", priority=True, show=False),
    ]
    DEFAULT_CSS = """
    FindView { align-horizontal: center; }
    FindView Input { margin: 1 1 0 1; max-width: 100; }
    FindView #matches { height: auto; padding: 1 2; max-width: 100; }
    FindView #match { height: auto; padding: 0 2; max-width: 100; }
    FindView VerticalScroll { align-horizontal: center; }
    FindView.compact Input { margin-top: 0; }
    FindView.compact #matches { padding: 0 1; }
    FindView.compact #match { padding: 1; }
    """

    def __init__(self, session):
        super().__init__()
        self.session = session
        self.parts = None
        self.hits = array("I")
        self.groups = []
        self.position = 0

    def compose(self):
        yield Plain("Find in session", classes="view-title")
        yield Input(placeholder="Find text", id="find-text")
        yield Plain("Reading history…", id="matches")
        yield VerticalScroll(Plain(id="match"))
        yield Plain("Enter next · Shift+Enter back · Esc close", classes="view-keys")

    def on_mount(self):
        self.query_one(Input).focus()
        connection = self.app.connection
        self.request(lambda: list(render.search_passages(connection.history(self.session, limit=None)[0])),
                     then=self.loaded, failed=self.failed)

    def failed(self, error):
        if self.is_mounted:
            self.query_one("#matches", Plain).update(str(error))

    def loaded(self, parts):
        if self.is_mounted:
            self.parts = parts
            self.find(self.query_one(Input).value)

    def on_input_changed(self, event):
        self.find(event.value)

    def find(self, query):
        if self.parts is None:
            return
        self.position = 0
        # Keep just one offset per match, even for a single letter in a long result.
        self.hits = array("I")
        self.groups = []
        if query:
            pattern = re.compile(re.escape(query), re.IGNORECASE)
            for name, text in self.parts:
                first = len(self.hits)
                self.hits.extend(match.start() for match in pattern.finditer(text))
                if first != len(self.hits):
                    self.groups.append((first, name, text))
        self.draw_match(query)

    def action_move(self, direction):
        if self.hits:
            self.position = (self.position + direction) % len(self.hits)
            self.draw_match(self.query_one(Input).value)

    def draw_match(self, query):
        count = self.query_one("#matches", Plain)
        body = self.query_one("#match", Plain)
        if not self.hits:
            count.update("No matches" if query else "Search messages, tool activity and run results.")
            body.update("")
            return
        i = bisect_right(self.groups, self.position, key=lambda group: group[0])
        _, name, text = self.groups[i - 1]
        start = self.hits[self.position]
        end = start + len(query)
        count.update(Content.assemble((f"{self.position + 1} of {len(self.hits)}", "bold $accent"),
                                      ("   ·   " + name, "$secondary")))
        # Keep the match in view even for multi-megabyte tool output.
        before = text[max(0, start - 160):start].splitlines(keepends=True)[-3:]
        after = text[end:end + 1200]
        prefix = "…" if sum(map(len, before)) < start else ""
        suffix = "…" if len(text) > end + len(after) else ""
        body.update(Content.assemble(prefix + "".join(before), (text[start:end], "bold $background on $accent"), after + suffix))
        self.query_one(VerticalScroll).scroll_home(animate=False)
