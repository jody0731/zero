"""Shared navigation and delivery for terminal panels."""

from rich.cells import cell_len
from textual.binding import Binding
from textual.containers import Horizontal, VerticalScroll
from textual.content import Content
from textual.geometry import Region
from textual.screen import Screen

from apps.tui import design
from apps.tui.widgets import Plain


class Panel(Screen):
    """A background answer belongs to the screen that asked for it."""

    def on_resize(self, event):
        self.set_class(event.size.height < 23, "compact")

    def request(self, work, then=None, failed=None, *, lane="normal"):
        app = self.app

        def deliver(callback):
            if callback is None:
                return None

            def received(result):
                if self in app.screen_stack and self.is_attached:
                    callback(result)

            return received

        app.request(work, then=deliver(then), failed=deliver(failed), lane=lane)


class Sections(Plain):
    targets = ()

    def show_groups(self, groups, active, names):
        parts = []
        self.targets = []
        for group in groups:
            if parts:
                parts.append(" ")
                self.targets.append(None)
            name = names.get(group, group)
            style = "bold $foreground on $panel" if active == group else "$secondary"
            parts.append((f" {name} ", style))
            self.targets.extend([group] * (cell_len(name) + 2))
        self.update(Content.assemble(*parts))

    def on_click(self, event):
        offset = event.get_content_offset(self)
        if offset and offset.x < len(self.targets):
            group = self.targets[offset.x]
            if group is not None:
                self.screen.select_group(group)


class Menu:
    """Each choice owns a range of lines, independent of group headings."""

    def __init__(self, width, selected):
        self.width = width
        self.selected = selected
        self.lines = {}
        self.parts = []
        self.count = 0

    def next_line(self):
        if self.count:
            self.parts.append("\n")
        self.count += 1

    def heading(self, text, *, separate=True):
        if separate and self.count:
            self.next_line()
        self.next_line()
        self.parts.append((design.fit(text, self.width), "bold $accent"))

    def note(self, text, style="$text-muted"):
        self.next_line()
        self.parts.append((design.fit(text, self.width), style))

    def item(self, label, detail="", *, index=None, width=None, mark=None, kind="", changed=False,
             tone=None, subtitle=""):
        index = len(self.lines) if index is None else index
        active = index == self.selected
        start = self.count
        self.next_line()
        space = self.width
        fill = " on $panel" if active else ""
        if mark:
            symbol, color = mark
            self.parts.append((symbol + " ", color + fill))
            space -= cell_len(symbol) + 1
        if kind and space >= 56:
            detail = design.fit(kind, 12, pad=True) + "  " + detail
            width = min(38, space - 32)
        left = width if width is not None else min(38, space // 2)
        left = max(1, min(left, space)) if detail else space
        name = design.fit(label, left - 2 if detail else left)
        name += " " * max(0, left - cell_len(name))
        self.parts.append((name, ("bold " if active else "") + "$foreground" + fill))
        if detail:
            tone = tone or ("$foreground" if active or changed else "$secondary")
            value = design.fit(detail, space - left, pad=active)
            self.parts.append((value, ("bold " if changed else "") + tone + fill))

        if subtitle:
            self.next_line()
            text = design.fit("  " + subtitle, self.width, pad=active)
            self.parts.append((text, ("$foreground" if active else "$secondary") + fill))
        self.lines[index] = range(start, self.count)

    def render(self):
        return Content.assemble(*self.parts)


class Rows(Plain):
    fitted_width = 0

    def on_resize(self, event):
        # Scrollbars and sibling margins can change the available cells without
        # changing the terminal size.
        if self.fitted_width and event.size.width and self.fitted_width != event.size.width:
            self.screen.draw()

    def on_click(self, event):
        offset = event.get_content_offset(self)
        lines = self.screen.lines
        if offset:
            for index, rows in lines.items():
                if offset.y in rows:
                    self.screen.selected = index
                    self.screen.draw()
                    break


class Picker(Panel):
    """A keyboard list with an independent detail scroll and compact stacked layout."""

    BINDINGS = [
        Binding("pageup", "scroll_detail(-1)", show=False, priority=True),
        Binding("pagedown", "scroll_detail(1)", show=False, priority=True),
    ]
    lines = ()

    def body(self):
        return Horizontal(
            VerticalScroll(Rows(id="rows"), id="options", can_focus=False),
            VerticalScroll(Plain(id="selection"), Plain(id="preview"), id="detail", can_focus=False),
            id="picker",
        )

    def on_resize(self):
        if self.query("#rows"):
            self.draw()

    def menu(self):
        width = self.size.width
        self.wide = width >= 98
        self.set_class(not self.wide, "stacked")
        pane = self.query_one("#detail")
        aside = min(46, width // 3) if self.wide else 0
        pane.styles.width = aside if self.wide else "100%"
        self.set_class(width < 70, "narrow")
        rows = self.query_one("#rows", Rows)
        rows.fitted_width = rows.size.width or max(1, width - aside)
        return Menu(rows.fitted_width, self.selected)

    def present(self, menu, preview="", *, title="", value="", category=""):
        self.lines = menu.lines
        self.query_one("#rows", Rows).update(menu.render())
        selected = self.query_one("#selection", Plain)
        parts = []
        if category:
            parts.extend([(category.upper(), "bold $text-muted"), "\n\n"])
        if title:
            parts.append((title, "bold"))
        if value:
            if title:
                parts.append("\n")
            parts.append((value, "$accent"))
        selected.update(Content.assemble(*parts))
        self.query_one("#preview", Plain).update(preview)
        self.query_one("#detail").display = bool(self.wide or preview)
        identity = (self.selected, title)
        if identity != getattr(self, "_previous", None):
            self._previous = identity
            self.query_one("#detail").scroll_home(animate=False)
        self.call_after_refresh(self.reveal)

    def reveal(self):
        if not self.lines or not self.query("#options"):
            return
        scroll = self.query_one("#options", VerticalScroll)
        if self.selected == next(iter(self.lines)):
            scroll.scroll_home(animate=False, immediate=True)
        elif self.selected in self.lines:
            rows = self.lines[self.selected]
            scroll.scroll_to_region(Region(0, rows.start, 1, len(rows)), animate=False, immediate=True)

    def action_scroll_detail(self, step):
        scroll = self.query_one("#detail", VerticalScroll)
        distance = max(1, scroll.scrollable_content_region.height - 1)
        scroll.scroll_to(y=scroll.scroll_y + distance * step, immediate=True, animate=False)
