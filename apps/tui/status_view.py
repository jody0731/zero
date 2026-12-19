"""A single terminal view of the engine’s capability report."""

from textual.binding import Binding
from textual.containers import Horizontal, VerticalScroll
from textual.content import Content
from textual.geometry import Region
from textual.widgets import Button

from apps.tui import design
from apps.tui.panels import Panel
from apps.tui.widgets import Plain


SIGNALS = {"live": ("●", "$success"), "off": ("○", "$secondary"), "fault": ("!", "$error")}
FIELDS = ("workspace", "mode", "network", "model", "search_service", "stt_service", "tts_service",
          "image_service", "video_service")


class StatusRows(Plain):
    def on_resize(self, event):
        self.screen.draw()

    def on_click(self, event):
        offset = event.get_content_offset(self)
        if offset:
            for index, region in enumerate(self.screen.regions):
                if region.y <= offset.y < region.bottom:
                    self.screen.selected = index
                    self.screen.action_open()
                    return


class StatusView(Panel):
    """Arrow keys move, Enter jumps to the owner. Verify keeps the current rows visible."""

    BINDINGS = [
        Binding("escape,q", "app.pop_screen", show=False),
        Binding("up", "move(-1)", show=False, priority=True),
        Binding("down", "move(1)", show=False, priority=True),
        Binding("enter", "open", show=False, priority=True),
        Binding("v", "verify", show=False),
    ]

    def __init__(self, zero, open_row, *, defaults=False, target=None):
        super().__init__()
        self.zero = zero
        self.open_row = open_row
        self.defaults = defaults
        self.target = target
        self.rows = []
        self.regions = []
        self.core_count = self.selected = 0
        self.pending = False

    def compose(self):
        yield Plain("Settings · Status", classes="view-title")
        with Horizontal(id="status-controls"):
            yield Plain(id="status-scope")
            button = Button("Verify", compact=True, id="status-verify")
            button.can_focus = False
            yield button
        yield VerticalScroll(StatusRows(id="status-rows"), id="status-list", can_focus=False)
        yield Plain("↑↓ move · Enter open · V verify · Esc back", classes="view-keys")

    def on_screen_resume(self):
        self.refresh_rows()

    def refresh_rows(self, verify=False):
        if self.pending or not self.is_attached:
            return
        self.pending = True
        button = self.query_one("#status-verify", Button)
        button.label = "Checking…" if verify else "Verify"
        button.disabled = True
        session = None if self.defaults else self.zero.client.session
        draft = None
        scope = "Defaults"
        if session:
            scope = (self.zero.row(session) or {}).get("title") or "Current session"
        elif not self.defaults:
            scope = "New session"
            values = self.zero.runs_with()
            values["workspace"] = self.zero.client.workspace
            draft = {key: str(values[key]) for key in FIELDS if values.get(key)}
        self.query_one("#status-scope", Plain).update(" ".join(scope.split()))
        connection = self.zero.connection

        def loaded(reply):
            self.pending = False
            button.disabled = False
            button.label = "Verify"
            if isinstance(reply, Exception):
                self.notify(str(reply), severity="error")
                return
            target = self.target
            self.target = None
            if target is None and self.rows:
                target = self.rows[self.selected]["id"]
            self.rows = reply["core"] + reply["extensions"]
            self.core_count = len(reply["core"])
            self.selected = next((i for i, row in enumerate(self.rows) if row["id"] == target), 0)
            self.draw()
            if verify:
                self.notify("Checked the active connections.")
            if requested and self.app.screen is self:
                if self.rows and self.rows[self.selected]["id"] == requested:
                    self.action_open()
                else:
                    self.notify("This connection has closed.")

        requested = self.target
        self.request(lambda: connection.status(session=session, draft=draft, verify=verify),
                     then=loaded, failed=loaded, lane="status")

    def draw(self):
        content = self.query_one("#status-rows", StatusRows)
        width = content.size.width
        if width < 1:
            return
        cells = []
        regions = []
        line = 0
        left = min(29, max(18, width // 3))
        for index, row in enumerate(self.rows):
            if index in (0, self.core_count):
                heading = "CORE" if index == 0 else "EXTENSIONS"
                if index:
                    cells.append("\n\n")
                    line += 2
                cells.append((heading, "bold $accent"))
            active = self.selected == index
            symbol, color = SIGNALS[row["state"]]
            fill = " on $panel" if active else ""
            name = ("bold " if active else "") + "$foreground" + fill
            note = ("$foreground" if active else "$secondary") + fill
            stacked = width < 48
            label = design.fit(row["name"], width - 4 if stacked else left - 1, pad=True)
            cells += ["\n", (" " + symbol + " ", color + fill), (label + " ", name)]
            line += 1
            regions.append(Region(0, line, width, 2 if stacked else 1))
            if stacked:
                cells += ["\n", ("   ", note)]
                line += 1
            space = width - (5 if stacked else left + 5)
            cells += [(design.fit(row["detail"], space, pad=True), note), (" →", note)]
        self.regions = regions
        content.update(Content.assemble(*cells))
        self.call_after_refresh(self.reveal)

    def reveal(self):
        if self.regions and self.is_attached:
            scroll = self.query_one("#status-list", VerticalScroll)
            if self.selected == 0:
                scroll.scroll_home(animate=False, immediate=True)
            else:
                scroll.scroll_to_region(self.regions[self.selected], animate=False, immediate=True)

    def action_move(self, step):
        if self.rows:
            self.selected = (self.selected + step) % len(self.rows)
            self.draw()

    def action_open(self):
        if self.rows:
            self.open_row(self.zero, self.rows[self.selected], self.defaults)

    def action_verify(self):
        self.refresh_rows(verify=True)

    def on_button_pressed(self, event):
        self.action_verify()
