"""Stable project and session order with nesting and attention badges."""

import os
import time

from textual.binding import Binding
from textual.content import Content
from textual.widgets import Input, Static

from apps.tui import controller, design
from apps.tui.panels import Picker
from apps.tui.widgets import ERRORS, Plain, shortcut_rows
from client import session_list


class SessionListView(Picker):
    """The session list, and nothing else (Ctrl+O)."""

    DEFAULT_CSS = """
    SessionListView #rows { text-wrap: nowrap; text-overflow: ellipsis; }
    SessionListView #sessions-keys { max-height: 4; }
    """

    BINDINGS = [
        Binding("escape", "app.pop_screen", show=False),
        Binding("up", "move(-1)", show=False, priority=True),
        Binding("down", "move(1)", show=False, priority=True),
        Binding("alt+p", "act('pin')", show=False, priority=True, id="pin"),
        Binding("alt+l", "locate", show=False, priority=True, id="locate"),
        Binding("ctrl+up", "reorder(-1)", show=False, priority=True, id="move_up"),
        Binding("ctrl+down", "reorder(1)", show=False, priority=True, id="move_down"),
        Binding("ctrl+r", "act('rename')", show=False, priority=True, id="rename"),
        Binding("ctrl+a", "act('archive')", show=False, priority=True,
                id="archive"),
        Binding("delete", "act('delete')", show=False, priority=True, id="trash"),
        Binding("ctrl+n", "new_elsewhere", show=False, priority=True,
                id="new_elsewhere"),
        Binding("ctrl+p", "add_project", show=False, priority=True,
                id="add_project"),
        Binding("tab", "app.pop_screen", show=False, priority=True,
                id="switch_view"),
    ]

    def __init__(self, zero):
        super().__init__()
        self.zero = zero
        self.selected = 0
        self.show_archived = False
        self.selected_identity = None

    def compose(self):
        yield Plain("Sessions", classes="view-title", id="sessions-title")
        yield Input(id="filter", placeholder="Find a session, project or folder")
        yield self.body()
        yield Plain(id="sessions-keys", classes="view-keys")

    def on_mount(self):
        self.query_one("#filter").focus()
        # Refresh projects off the draw thread via Requests.submit.
        self.zero.refresh_projects()
        self.draw()

    def on_input_changed(self, event):
        self.selected = 0
        self.draw()

    def on_input_submitted(self, event):
        event.stop()
        self.open_selected()

    def _use_projects(self, rows):
        if self.show_archived:
            return False
        if getattr(self.zero, "projects", None):
            return True
        return any(row.get("project_id") for row in rows)

    def _layout_entries(self, home=None):
        rows = [row for row in self.zero.lists.sessions if bool(row.get("archived")) == self.show_archived]
        typed = self.query_one("#filter", Input).value
        grouped = self._use_projects(rows)
        projects = self.zero.projects if grouped else ()
        entries = [] if grouped or self.show_archived else [("new", None, None, 0)]
        if not typed.strip() and not self.show_archived:
            entries.extend(("shortcut", row, "Pinned", 0) for row in session_list.pinned_sessions(rows))
        for proj, branch_rows in session_list.project_groups(rows, projects, typed):
            if proj is not None:
                heading = f"Project: {proj['name']} ({session_list.short_path(proj['root'], 30, home)})"
                entries.append(("project_new", proj, heading, 0))
            elif grouped:
                heading = "Unassigned"
            else:
                heading = "Archived" if self.show_archived else "Sessions"
            entries.extend(("row", row, heading, depth) for row, depth in branch_rows)
        return entries

    def entries(self):
        return [(kind, item, heading) for kind, item, heading, _ in self._layout_entries()]

    @staticmethod
    def identity(kind, item):
        key = "project_id" if kind == "project_new" else "id"
        return kind, item[key] if item else None

    def on_screen_resume(self):
        if self.is_mounted:
            self.draw(preserve=True)

    def draw(self, *, preserve=False):
        home = os.path.expanduser("~")
        entries = self._layout_entries(home=home)
        # An update can reorder the list between highlighting and renaming a session.
        if preserve and self.selected_identity:
            kind, sid = self.selected_identity
            for index, (category, item, *_) in enumerate(entries):
                if self.identity(category, item) == self.selected_identity:
                    self.selected = index
                    break
                if kind == "shortcut" and category == "row" and item["id"] == sid:
                    self.selected = index
                    break
        self.selected = max(0, min(self.selected, max(0, len(entries) - 1)))
        width = self.size.width
        menu = self.menu()
        group = None
        now = time.time()
        for kind, item, heading, depth in entries:
            if heading is not None and heading != group:
                group = heading
                menu.heading(heading)
            if kind == "new":
                folder = session_list.tilde_path(self.zero.cwd, home)
                menu.item(f"New session in {folder}", mark=("+", "$foreground"))
            elif kind == "project_new":
                menu.item(f"New session in {item['name']}", mark=("+", "$foreground"))
            else:
                # A deep family keeps its title and status in view.
                prefix = ("  " * min(depth - 1, 4) + "└─ ") if depth else ""
                if width < 70 or kind == "shortcut":
                    label = session_list.session_title(item)
                elif item.get("workscheme"):
                    label = "Python run · " + session_list.session_title(item)
                else:
                    label = session_list.row_title(item)
                mark = design.badge(item)
                if item.get("pinned") and kind == "row":
                    prefix += "◆ "
                menu.item(prefix + label, session_list.row_state(item, now),
                          width=max(12, menu.width - 22), mark=mark, tone=mark[1])
        if not any(kind != "new" for kind, *_ in entries):
            menu.note("No matching sessions." if self.query_one("#filter").value else "No sessions yet.")
        title = "Archived sessions" if self.show_archived else "Sessions"
        self.query_one("#sessions-title", Static).update(title)
        archive, other = ("unarchive", "sessions") if self.show_archived else (
            "archive", "archived"
        )
        key = self.zero.first_key
        kind, item = self.chosen(entries)
        pinned = bool(item and item.get("pinned"))
        jump = ()
        if pinned and not self.show_archived and not self.query_one("#filter").value.strip():
            target = "original" if kind == "shortcut" else "shortcut"
            jump = (f"{key('locate')} {target}",)
        moving = () if self.show_archived else (
            f"{key('pin')} {'unpin' if pinned else 'pin'}", *jump, f"{key('move_up')}/{key('move_down')} move",
        )
        self.query_one("#sessions-keys", Static).update(shortcut_rows(
            width, "Enter open", f"{key('switch_view')} back", *moving, "Ctrl+P add project",
            f"{key('new_elsewhere')} new elsewhere", f"{key('rename')} rename",
            f"{key('archive')} {archive}", f"{key('trash')} trash", f"{key('sessions')} {other}",
        ))
        self.selected_identity = self.identity(kind, item)
        if kind == "new":
            self.present(menu, title="New session", value=session_list.tilde_path(self.zero.cwd, home),
                         category="Workspace")
        elif kind in ("row", "shortcut"):
            self.present(menu, self.preview(entries, home=home), category=session_list.agent_kind(item),
                         value=session_list.row_state(item, now))
        else:
            self.present(menu, self.preview(entries, home=home), category="Project" if item else title)

    def preview(self, entries=None, home=None):
        kind, item = self.chosen(entries)
        if item is None:
            return ""
        if kind == "project_new":
            return Content.assemble(
                (f"Project · {item['name']} · {session_list.tilde_path(item['root'], home)}\n", "bold"),
                "Enter starts a new session here · Ctrl+R renames project · Del removes project",
            )
        where = session_list.tilde_path(item["workspace"], home)
        if kind == "shortcut" and item.get("parent"):
            parent = self.zero.row(item["parent"])
            if parent:
                origin = session_list.session_title(parent)
                where = f"{origin} · {where}" if self.wide else origin
        name = (session_list.session_title(item) if kind == "shortcut" or item.get("workscheme")
                else session_list.row_title(item))
        parts = [(f"{name}\n" if self.wide else f"{session_list.agent_kind(item)} · {name} · ", "bold"),
                 (f"{where}\n", "$text-muted")]
        if frame := item.get("frame"):
            parts.append((frame + "\n", "italic"))
        ask = item.get("ask")
        if ask is not None:
            parts += [("? ", "bold $text-warning"), ask["command"]]
            reason = ask.get("reason")
            if reason:
                parts.append((f"\n{reason}", "dim"))
        elif run := item.get("workscheme"):
            parts.append(f"{session_list.scope_name(run['scope'])} · {run['status']}")
        else:
            parts.append(f"{item['mode']} · {item['model']}")
        return Content.assemble(*parts)

    def chosen(self, entries=None):
        entries = self._layout_entries() if entries is None else entries
        if not entries:
            return None, None
        entry = entries[max(0, min(self.selected, len(entries) - 1))]
        return entry[0], entry[1]

    def action_move(self, step):
        self.selected += step
        self.draw()

    def action_locate(self):
        entries = self.entries()
        kind, item = self.chosen(entries)
        if item and item.get("pinned"):
            target = "row" if kind == "shortcut" else "shortcut"
            for index, (category, row, _) in enumerate(entries):
                if category == target and row["id"] == item["id"]:
                    self.selected = index
                    self.draw()
                    break

    def action_reorder(self, step):
        if self.show_archived:
            return
        entries = self.entries()
        kind, current = self.chosen(entries)
        if current is None:
            return
        projects = kind == "project_new"
        key = "project_id" if projects else "id"
        peers = [item[key] for category, item, _ in entries
                 if category == kind and (kind != "row" or all(
                     item.get(field) == current.get(field) for field in ("project_id", "parent")
                 ))]
        index = peers.index(current[key]) + step
        if not 0 <= index < len(peers):
            self.notify("Already at the edge of this group.")
            return
        args = current[key], peers[index], "before" if step < 0 else "after"
        zero = self.zero
        if projects:
            zero.request(lambda: zero.connection.reorder_project(*args), then=lambda _: zero.refresh_projects())
        elif kind == "shortcut":
            zero.request(lambda: zero.connection.reorder_session(*args, section="pinned"))
        else:
            zero.request(lambda: zero.connection.reorder_session(*args))

    def action_archived(self):
        self.show_archived = not self.show_archived
        self.selected = 0
        self.draw()

    def open_selected(self):
        kind, item = self.chosen()
        self.app.pop_screen()
        try:
            if kind == "new":
                self.zero.new_session(self.zero.cwd)
            elif kind == "project_new" and item is not None:
                self.zero.new_session(item["root"], project_id=item["project_id"])
            elif item is not None:
                self.zero.open(item["id"])
        except ERRORS as error:
            self.zero.note(f"ZERO: {error}")

    def action_add_project(self):
        self.zero.prompt_add_project()

    def action_act(self, what):
        kind, item = self.chosen()
        zero = self.zero
        if item is None:
            return
        if kind == "project_new":
            pid = item["project_id"]
            if what == "rename":
                zero.ask_line(
                    f"New name for project {item['name']}",
                    item["name"],
                    lambda text: zero.request(
                        lambda: zero.connection.rename_project(pid, text),
                        then=lambda _: zero.refresh_projects(),
                    ),
                )
            elif what == "delete":
                zero.request(
                    lambda: zero.connection.remove_project(pid),
                    then=lambda _: zero.refresh_projects(),
                )
            return
        sid = item["id"]
        try:
            if what == "rename":
                zero.ask_line("New title", item["title"], lambda text: zero.request(
                    lambda: zero.connection.rename(sid, text)))
            elif what == "pin" and not self.show_archived:
                value = not item.get("pinned")
                zero.request(lambda: zero.connection.pin_session(sid, value))
            elif what == "archive":
                archived = not item.get("archived", False)
                options = {"branch": True} if item.get("workscheme") else {}
                zero.request(lambda: zero.connection.archive(sid, archived, **options))
            elif what == "delete":
                zero.confirm_delete(sid, after=self.draw)
        except ERRORS as error:
            self.notify(str(error), severity="error")

    def action_new_elsewhere(self):
        self.zero.ask_line(f"New workspace (empty for {session_list.workspace_root(self.zero.cwd)})",
                           self.zero.cwd, self.new_in)

    def new_in(self, text):
        self.app.pop_screen()
        self.zero.new_session(controller.resolve_workspace(text, self.zero.cwd))
