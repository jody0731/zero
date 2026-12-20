"""Live agent, board and background-job inspection for the current session."""

import time

from textual.binding import Binding
from textual.containers import Horizontal, VerticalScroll
from textual.content import Content
from textual.widgets import OptionList
from textual.widgets.option_list import Option

from apps.tui import design
from apps.tui.dialogs import ChoiceView, TextView
from apps.tui.panels import Panel, Sections
from apps.tui.widgets import Plain, shortcut_rows
from client import render, session_list
from client.zero_client import ZeroClient


TABS = ("Agents", "Boards", "Tasks")
OUTPUT_BYTES = 65_536


def agent_summary(row):
    state = "waiting" if row.get("ask") else row["state"]
    header = " · ".join([session_list.agent_kind(row), state, *session_list.via_badges(row)])
    if row.get("archived"):
        header = "Archived · " + header
    source = row["model"]
    parts = [
        (header, design.badge(row)[1]), "\n", (session_list.session_title(row), "bold"),
        ("\n\n@" + row["id"] + "\n" + source + "\n" + row["workspace"], "$secondary"),
    ]
    if frame := row.get("frame"):
        parts.extend([("\n\nFrame\n", "bold $accent"), frame])
    if ask := row.get("ask"):
        parts.extend([("\n\nWaiting for you\n", "bold $warning"), ask.get("command") or ask.get("about", "")])
    return Content.assemble(*parts)


def board_summary(board, posts, sessions, can_post):
    rows = {row["id"]: row for row in sessions}

    def author(member):
        if member == "user":
            return "You"
        row = rows.get(member)
        if not row:
            return member
        name = session_list.session_title(row)
        return name

    title = board["name"] if can_post else board["name"] + " · Read only"
    people = []
    for member in board["members"]:
        label = author(member)
        if can_post and member in rows:
            label += " @" + member
        people.append(label)
    parts = [(title, "bold"), ("\nMembers · " + ", ".join(people), "$secondary")]
    for post in posts:
        heading = f"#{post['seq']}  {author(post['author'])}"
        parts.extend([("\n\n" + heading + "\n", "bold $accent"), post["text"]])
    if not posts:
        parts.append(("\n\nNo posts yet.", "$secondary"))
    return Content.assemble(*parts)


def task_summary(job, result):
    parts = [
        (job["command"], "bold"), ("\n" + job["id"] + "\n", "$secondary"),
        (job["state_text"], design.ink(job["state"])),
    ]
    if job.get("started_at"):
        elapsed = (job.get("ended_at") or time.time()) - job["started_at"]
        parts.append((f"  ·  {int(max(0, elapsed))} s elapsed", "$secondary"))
    if job.get("exit_code") is not None:
        parts.append(f"  ·  Exit {job['exit_code']}")
    if result:
        parts.append("\n\n")
        if omitted := result.get("omitted_bytes"):
            parts.append((f"{render.format_bytes(omitted)} before this view\n", "$secondary"))
        parts.append(result.get("output") or "No output yet.")
    return Content.assemble(*parts)


class ActivityView(Panel):
    """One master/detail view. Requests run on the app's normal request lanes."""

    BINDINGS = [
        Binding("escape", "app.pop_screen", show=False),
        Binding("left", "cycle(-1)", show=False, priority=True),
        Binding("right", "cycle(1)", show=False, priority=True),
        Binding("1", "tab('Agents')", show=False),
        Binding("2", "tab('Boards')", show=False),
        Binding("3", "tab('Tasks')", show=False),
        Binding("d", "diff", show=False),
        Binding("r", "reload", show=False),
        Binding("p", "post", show=False),
        Binding("x", "stop_job", show=False),
        Binding("left_square_bracket", "older", show=False),
        Binding("right_square_bracket", "latest", show=False),
    ]

    DEFAULT_CSS = """
    ActivityView #activity-list { padding: 1; border: none; background: $surface; height: 1fr; }
    ActivityView #activity-scroll { width: 1fr; border-left: solid $panel; padding: 1 2; }
    ActivityView #activity-scroll:focus { border-left: solid $accent; }
    ActivityView.stacked #activity-columns { layout: vertical; }
    ActivityView.stacked #activity-list { padding: 0 1; }
    ActivityView.stacked #activity-scroll {
        width: 100%; height: 1fr; border-left: none; border-top: solid $panel; padding: 0 1;
    }
    ActivityView.stacked #activity-scroll:focus { border-top: solid $accent; }
    """

    def __init__(self, zero, tab, *, jobs=None):
        super().__init__()
        self.zero = zero
        self.connection = zero.connection
        self.session = zero.client.session
        self.tab = tab
        self.initial_jobs = jobs
        self.choices = []
        self.selected = None
        self.labels = []
        self.rendered = []
        self.revision = 0
        self.pending = False
        self.reload_after = False
        self.before = None
        self.earlier = None
        self.can_post = False

    def compose(self):
        yield Sections(id="activity-tabs", classes="view-title")
        with Horizontal(id="activity-columns"):
            yield OptionList(id="activity-list")
            yield VerticalScroll(Plain(id="activity-detail"), id="activity-scroll")
        yield Plain(id="activity-keys", classes="view-keys")

    def on_mount(self):
        self.query_one(OptionList).focus()
        self.set_interval(1, self.tick)
        self.call_after_refresh(self.action_tab, self.tab)

    def on_resize(self):
        self.draw_list()
        self.show_shortcuts()

    def action_cycle(self, direction):
        self.action_tab(TABS[(TABS.index(self.tab) + direction) % len(TABS)])

    def select_group(self, name):
        self.action_tab(name)

    def tick(self):
        if self.tab == "Tasks" and not self.pending and self.app.screen is self:
            if (self.chosen() or {}).get("state") == "running":
                self.read_output()

    def action_tab(self, tab):
        self.revision += 1
        self.tab = tab
        self.selected = self.session if tab == "Agents" else None
        self.choices = []
        self.before = self.earlier = None
        self.can_post = False
        self.labels = []
        self.draw_list()
        self.query_one(OptionList).focus()
        names = {name: f"{i} {name}" for i, name in enumerate(TABS, 1)}
        self.query_one("#activity-tabs", Sections).show_groups(TABS, tab, names)
        self.details("Loading…")
        if self.initial_jobs is not None:
            jobs, self.initial_jobs = self.initial_jobs, None
            self.show_jobs(jobs)
        else:
            self.action_reload()

    def details(self, text, *, follow=False):
        pane = self.query_one("#activity-scroll")
        at_end = pane.scroll_y >= pane.max_scroll_y - 1
        self.query_one("#activity-detail", Plain).update(text)
        if follow and at_end:
            pane.call_after_refresh(pane.scroll_end, animate=False)
        self.show_shortcuts()

    def show_shortcuts(self):
        keys = ["↑↓ select", "Tab scroll"]
        if self.tab == "Agents":
            keys.append("Enter open session")
            if (self.chosen() or {}).get("worktree"):
                keys.append("D worktree diff")
        elif self.tab == "Boards":
            if self.can_post:
                keys.append("P post")
            if self.earlier:
                keys.append("[ older")
            if self.before:
                keys.append("] latest")
        elif (self.chosen() or {}).get("state") == "running":
            keys.append("X stop")
        keys.extend(["R refresh", "Esc back"])
        self.query_one("#activity-keys").update(shortcut_rows(self.size.width, *keys))

    def choose_from(self, rows, selected, labels):
        self.choices = rows
        self.selected = selected
        self.labels = labels
        if not any(key == selected for key, _ in rows):
            self.selected = rows[0][0] if rows else None
        self.draw_list()

    def draw_list(self):
        options = self.query_one(OptionList)
        stacked = self.size.width < 76
        self.set_class(stacked, "stacked")
        width = self.size.width if stacked else min(50, max(34, self.size.width * 2 // 5))
        options.styles.width = width
        options.styles.height = max(1, min(len(self.labels), self.size.height // 3)) if stacked else "1fr"
        rendered = [label.truncate(max(1, width - 3), ellipsis=True) for label in self.labels]
        # Updating just the changed rows preserves focus and the user's scroll position.
        if len(rendered) != len(self.rendered):
            options.clear_options()
            options.add_options(Option(label) for label in rendered)
        else:
            for index, (previous, label) in enumerate(zip(self.rendered, rendered)):
                if previous != label or previous.spans != label.spans:
                    options.replace_option_prompt_at_index(index, label)
        self.rendered = rendered
        index = next((i for i, (key, _) in enumerate(self.choices) if key == self.selected), None)
        if options.highlighted != index:
            options.highlighted = index

    def chosen(self):
        return next((row for key, row in self.choices if key == self.selected), None)

    def on_option_list_option_highlighted(self, event):
        if event.option_index != event.option_list.highlighted or event.option_index >= len(self.choices):
            return
        key, item = self.choices[event.option_index]
        if self.selected == key:
            return
        self.selected = key
        self.before = self.earlier = None
        self.can_post = False
        self.query_one("#activity-scroll").scroll_home(animate=False)
        if self.tab == "Agents":
            self.details(agent_summary(item))
        elif self.tab == "Boards":
            self.details("Loading…")
            self.action_reload()
        else:
            self.details(task_summary(item, None))
            self.read_output()

    def on_option_list_option_selected(self, event):
        if self.tab == "Agents" and self.selected:
            self.zero.pop_screen()
            if self.selected != self.session:
                self.zero.open(self.selected)
            else:
                self.zero.focus_input()
        else:
            self.query_one("#activity-scroll").focus()

    def fetch(self, work, accept):
        # At most one outstanding read. New input invalidates a stale selection
        # immediately and schedules a single read for the latest one.
        self.revision += 1
        revision = self.revision
        if self.pending:
            self.reload_after = True
            return
        self.pending = True

        def done(value=None, error=None):
            self.pending = False
            if not self.is_mounted or self not in self.zero.screen_stack:
                return
            if revision == self.revision:
                if error is not None:
                    self.details(str(error))
                else:
                    accept(value)
            if self.reload_after and not self.pending:
                self.reload_after = False
                self.action_reload()

        self.zero.request(work, then=done, failed=lambda error: done(error=error))

    def listed(self):
        # A background update leaves the current selection valid. Coalesce
        # bursts without starving output reads while other agents stream.
        if self.pending and self.tab != "Agents":
            self.reload_after = True
        else:
            self.action_reload()

    def action_reload(self):
        if not self.is_mounted or self not in self.zero.screen_stack:
            return
        members = session_list.agent_tree(self.zero.lists.sessions, self.session)
        if self.tab == "Agents":
            labels = []
            for row, depth in members:
                icon, ink = design.badge(row)
                branch = "  " * min(3, depth - 1) + "└ " if depth else ""
                title = " ".join(session_list.session_title(row).split())
                labels.append(Content.assemble((branch, "$secondary"), (icon + " ", ink), title))
            self.choose_from([(row["id"], row) for row, _ in members], self.selected, labels)
            current = self.chosen()
            self.details(agent_summary(current) if current else "Open a session to inspect its agent.")
        elif self.tab == "Boards":
            if not members:
                self.details("Open a session to inspect its boards.")
                return
            sid, selected, before = members[0][0]["id"], self.selected, self.before
            self.fetch(lambda: self.connection.board_feed(sid, board_id=selected, before_seq=before),
                       self.show_boards)
        else:
            self.fetch(lambda: self.connection.jobs(self.session), self.show_jobs)

    def show_boards(self, feed):
        boards = feed["boards"]
        self.can_post = feed["can_post"]
        selected = feed.get("board_id")
        labels = []
        for board in boards:
            read_only = selected == board["board_id"] and not self.can_post
            labels.append(Content.assemble(
                ("Read only  " if read_only else "# ", "$accent"),
                " ".join(board["name"].split()), (f"  ·  {board['seq']}", "$secondary"),
            ))
        self.choose_from([(board["board_id"], board) for board in boards], selected, labels)
        self.earlier = feed["posts"][0]["seq"] if feed["has_earlier"] else None
        board = self.chosen()
        if board:
            text = board_summary(board, feed["posts"], self.zero.lists.sessions, self.can_post)
            self.details(text, follow=self.before is None)
        else:
            self.details("No boards attached to this agent tree.")

    def action_diff(self):
        current = self.chosen()
        if self.tab != "Agents" or not current or not current.get("worktree"):
            return
        request = {"message": "workspace/diff", "session": current["id"],
                   "directory": current["workspace"], "view": "branch"}

        def show(reply):
            diff = reply["diff"]
            files = diff["files"]
            if not files:
                self.notify("No changes since the branch point.")
                return

            def read(path):
                def open_patch(result):
                    patch = result["diff"]
                    self.app.push_screen(TextView(path, patch["header"] + "".join(patch["hunks"])))

                self.request(lambda: self.connection.call({**request, "path": path}), open_patch)

            self.app.push_screen(ChoiceView("Worktree diff", files), lambda path: read(path) if path else None)

        self.fetch(lambda: self.connection.call(request), show)

    def action_older(self):
        if self.tab == "Boards" and self.earlier:
            self.before = self.earlier
            self.action_reload()

    def action_latest(self):
        if self.tab == "Boards" and self.before:
            self.before = None
            self.action_reload()

    def action_post(self):
        if self.tab != "Boards" or not self.can_post:
            return
        board = self.selected

        def post(text):
            if not text.strip():
                return
            client = ZeroClient(connection=self.connection)
            self.zero.request(
                lambda: client.board("post", board_id=board, message=text),
                then=lambda _: self.action_latest() if self.selected == board else None,
            )

        self.zero.ask_line("Post to " + self.chosen()["name"], "", post)

    def show_jobs(self, jobs):
        previous = self.selected
        labels = [Content.assemble((job["state"] + "  ", design.ink(job["state"])),
                                   " ".join(job["command"].split())) for job in jobs]
        self.choose_from([(job["id"], job) for job in jobs], self.selected, labels)
        if job := self.chosen():
            if self.selected != previous:
                self.details(task_summary(job, None))
            self.read_output()
        else:
            self.details("No jobs in this session." if self.session else "No running jobs.")

    def read_output(self):
        job = self.chosen()
        if not job:
            return

        def output(result):
            current = result["job"]
            if current["state"] != job["state"]:
                self.action_reload()
                return
            self.details(task_summary(current, result), follow=True)

        self.fetch(lambda: self.connection.read_job(job["id"], tail_bytes=OUTPUT_BYTES), output)

    def action_stop_job(self):
        job = self.chosen()
        if self.tab != "Tasks" or not job or job["state"] != "running":
            return

        def confirm(text):
            if text.strip().lower() in ("y", "yes"):
                self.zero.request(lambda: self.connection.stop_job(job["id"]),
                                  then=lambda result: self.action_reload(), lane="urgent")

        self.zero.ask_line(f"Stop {job['command']}? y or n", "", confirm)
