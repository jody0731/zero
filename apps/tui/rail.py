"""Live navigation on wide terminals. Every link uses a session or a local command."""

from textual.content import Content
from textual.containers import Vertical

from apps.tui import design
from apps.tui.widgets import Plain
from client import session_list


class RailLinks(Plain):
    """One target per rendered line, outside the composer's tab order."""

    def __init__(self, **options):
        super().__init__(**options)
        self.links = []
        self.hovered = None

    def show_links(self, links):
        if links != self.links:
            self.links = links
            self.paint()

    def paint(self):
        width = self.content_size.width
        parts = []
        for i, (mark, label, target, current) in enumerate(self.links):
            if i:
                parts.append("\n")
            if not target:
                parts.append((label, "bold $text-muted"))
                continue
            fill = " on $panel" if current or i == self.hovered else ""
            weight = "bold " if current else ""
            parts.append((f" {mark[0]} ", mark[1] + fill))
            parts.append((design.fit(label, width - 3, pad=True), weight + "$foreground" + fill))
        self.update(Content.assemble(*parts))

    def point(self, index):
        if self.hovered != index:
            self.hovered = index
            self.paint()

    def on_mouse_move(self, event):
        offset = event.get_content_offset(self)
        self.point(offset.y if offset else None)

    def on_leave(self):
        self.point(None)

    def on_click(self, event):
        offset = event.get_content_offset(self)
        if not offset or not 0 <= offset.y < len(self.links):
            return
        _, _, target, current = self.links[offset.y]
        if target and not current:
            if target.startswith("/"):
                self.app.command(target, "")
            else:
                self.app.open(target)

    def on_resize(self):
        self.paint()


class SessionRail(Vertical):
    """The current family and the other visible sessions fit above fixed shortcuts."""

    def compose(self):
        yield Plain(design.wordmark(), id="rail-mark")
        yield RailLinks(id="rail-sessions")
        yield RailLinks(id="rail-shortcuts")

    def on_resize(self):
        self.draw()

    def draw(self):
        app = self.app
        rows = app.lists.sessions
        sid = app.client.session
        top = self.query_one("#rail-sessions", RailLinks)
        key = app.first_key
        links = [
            (("+", "$foreground"), "New session", "/new", sid is None),
            (("≡", "$foreground"), "Sessions    " + key("sessions"), "/sessions", False),
        ]
        family = session_list.agent_tree(rows, sid) if sid else []
        recent = [row for row in rows if not row.get("archived")]
        if len(family) < 2:
            family = []
        related = {row["id"] for row, _ in family}

        def section(name, items):
            if not items or len(links) + 3 > top.size.height:
                return
            links.extend([(None, "", None, False), (None, name, None, False)])
            room = top.size.height - len(links)
            current = next((i for i, (row, _) in enumerate(items) if row["id"] == sid), 0)
            start = max(0, current - room + 1)
            for row, depth in items[start:start + room]:
                label = "  " * min(3, depth) + session_list.session_title(row)
                links.append((design.badge(row), label, row["id"], row["id"] == sid))

        shortcuts = session_list.pinned_sessions(recent)
        related.update(row["id"] for row in shortcuts)
        section("PINNED", [(row, 0) for row in shortcuts])
        section("WORKFLOW", family)
        section("SESSIONS", [(row, 0) for row in recent if row["id"] not in related])
        top.show_links(links)
        self.query_one("#rail-shortcuts", RailLinks).show_links([
            ((("↑", "$success"), "Update available", "/update", False)
             if app.update_available else (None, "", None, False)),
            ((design.ORCHESTRATION, "$text-muted"), "Orchestration", "/orchestration", False),
            (("◎", "$text-muted"), "Agents & boards", "/agents", False),
            (("□", "$text-muted"), "Tasks", "/jobs", False),
            (("≡", "$text-muted"), "Settings", "/settings", False),
            (("?", "$text-muted"), "Help", "/help", False),
        ])
