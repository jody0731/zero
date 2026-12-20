"""The CLI's pieces: the transcript (who said what, each command a fold),
the message box, and the plain blocks the views are made of."""

from rich.cells import cell_len
from rich.text import Text
from textual.binding import Binding
from textual.content import Content
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.message import Message
from textual.widgets import Collapsible, Markdown, Static, TextArea

from apps.tui import keybindings
from operating_system import clipboard
from client import render, session_list
from client.connection import NotRunning, ProtocolError
from client.render import duration, outcome_of, who
from client.session_state import extend_draft


ERRORS = (OSError, NotRunning, ProtocolError, LookupError)


def attention_line(sessions, current, width, key, home=None):
    """Fit the next waiting sessions and the actual switch key above the composer."""
    rows = session_list.needs_you(sessions, current)
    if not rows:
        return ""
    full, brief = [], []
    for row in rows[:3]:
        title = " ".join(session_list.session_title(row).splitlines())
        place = session_list.short_path(row["workspace"], 24, home)
        waiting = row.get("ask") is not None
        name = ("? " if waiting else "● ") + title
        brief.append(name)
        full.append(f"{name} ({place}) " + ("waits for you" if waiting else "has news"))

    for parts in (full, brief, brief[:2], brief[:1]):
        more = len(rows) - len(parts)
        suffix = (f"   +{more} more" if more else "") + "   " + key
        text = Text("   ".join(parts))
        if text.cell_len + len(suffix) <= width:
            break
    text.truncate(max(0, width - len(suffix)), overflow="ellipsis")
    return text.plain + suffix


def shortcut_rows(width, *actions):
    """Keep the key and its action together, with a cell of padding on each side."""
    room = width - 2
    row = " · ".join(actions)
    if cell_len(row) <= room:
        return row
    # Balance two rows before packing the smallest terminals more tightly.
    middle = (len(actions) + 1) // 2
    first, last = " · ".join(actions[:middle]), " · ".join(actions[middle:])
    if max(cell_len(first), cell_len(last)) <= room:
        return first + "\n" + last
    lines = []
    for action in actions:
        if lines and cell_len(lines[-1]) + cell_len(action) + 3 <= room:
            lines[-1] += " · " + action
        else:
            lines.append(action)
    return "\n".join(lines)


class Plain(Static):
    """Text shown as it is: what the log holds (commands, notices, titles) may
    have brackets Textual would read as markup (a curl -w '%{...}' would crash
    it). Styled text is built as Content, never as markup."""

    def __init__(self, content="", **options):
        super().__init__(content, markup=False, **options)

    def update(self, content="", *, layout=True):
        # Content equality ignores styling. A tab, hover or status can move
        # without changing one character or needing another layout pass.
        before = self.content
        if before != content:
            super().update(content, layout=layout)
        elif getattr(before, "spans", None) != getattr(content, "spans", None):
            super().update(content, layout=False)


class ModelRetry(Collapsible):
    """A single expandable report for the attempts of one request."""

    def __init__(self, fields, failure):
        self.step = fields["step"]
        self.server = failure["server"]
        self.server_title = failure.get("server_title") or self.server
        self.reports = []
        self.details = Plain()
        super().__init__(self.details)
        self.add_attempt(fields, failure)

    def add_attempt(self, fields, failure):
        self.attempt = fields["retry"]
        self.reports.append(render.model_failure_details(failure))
        self.details.update("\n\n".join(self.reports))
        count = f" · {self.attempt}" if self.attempt > 1 else ""
        self.title = f"Retrying {self.server_title}…{count}"

    def finish(self, answer=None):
        recovered = (answer and answer.get("step") == self.step
                     and answer.get("retries") == self.attempt
                     and (not answer.get("fallback") or answer["fallback"].partition("/")[0] == self.server))
        count = "1 retry" if self.attempt == 1 else f"{self.attempt} retries"
        self.title = ("Recovered · " if recovered else "") + f"{self.server_title} · {count}"
        self.add_class("past-retry")


class ModelFailureView(Vertical):
    DEFAULT_CSS = """
    ModelFailureView { height: auto; }
    ModelFailureView Collapsible { background: transparent; border: none;
                                   padding: 0; }
    """

    def __init__(self, failure):
        super().__init__()
        self.failure = failure

    def compose(self):
        yield Plain(render.model_failure_heading(self.failure), classes="note failed")
        action = self.failure["next_action"]
        if action == "fallback":
            yield Plain(f"Using fallback · {self.failure['fallback']}")
        yield Collapsible(Plain(render.model_failure_details(self.failure)),
                          title="Details")


class Fold(Static):
    """A command's block: one line, its command's first line cut to fit and
    its outcome, until clicked (Claude Code) or opened with the others (Ctrl+T,
    with the mouse off); then the whole command and its
    output."""

    def __init__(self, command, **options):
        super().__init__(**options)
        self.command = command
        self.mark = ("… running", "dim")
        self.lines = []
        self.open = False

    def on_mount(self):
        self.draw()

    def on_resize(self):
        self.draw()

    def finish(self, record):
        """The call's tool record: its outcome, from the data beside its
        text (client/render.py's outcome_of)."""
        ok, code, seconds, lines = outcome_of(record)
        closed = render.entries.field(record, "closed")
        took = f" {seconds}" if seconds else ""
        if closed == "unknown":
            mark = "✗ Outcome unknown"
        elif closed == "not_started":
            mark = "✗ Not run"
        elif ok:
            mark = f"✓{took}"
        elif render.entries.field(record, "denied"):
            mark = "✗ Declined"
        elif code is None:
            mark = f"✗{took}"
        else:
            mark = f"✗ exit {code}{took}"
        self.mark = (mark, "$text-muted" if ok else "$error")
        self.set_class(not ok, "failed")
        self.remove_class("waiting")
        self.lines = lines
        self.draw()

    def waiting(self):
        self.mark = ("⏸ waits for you", "$text-warning")
        self.add_class("waiting")
        self.draw()

    def title(self, room):
        """The command's first line, cut to `room` cells."""
        first = self.command.strip().splitlines()[0] if self.command.strip() else ""
        more = first != self.command.strip()
        if cell_len(first) > room or more:
            text = Text(first)
            text.truncate(max(1, room - 2))
            first = text.plain.rstrip() + " …"
        return first

    def draw(self):
        self.set_class(self.open, "expanded")
        count = len(self.lines)
        tail = f"  {self.mark[0]}"
        if count and not self.open:
            tail += f"  {count} line{'' if count == 1 else 's'}"
        width = self.content_size.width or 80
        title = self.title(width - 2 - len(tail))
        foldable = bool(self.lines) or title != self.command.strip()
        parts = [("− " if self.open else "+ ", "dim") if foldable else "  ",
                 (title, "bold" if self.open else ""), "  ", self.mark]
        if count and not self.open:
            parts.append((f"  {count} line{'' if count == 1 else 's'}", "dim"))
        if self.open:
            if title != self.command.strip():
                parts.append(("\n" + self.command.strip(), "bold"))
            parts += [("\n" + line, "dim") for line in self.lines]
        self.update(Content.assemble(*parts))

    def on_click(self):
        self.open = not self.open
        self.draw()


def message(mark, body, kind):
    """A speaker's message: a mark in the margin, then the words; no box."""
    return Horizontal(
        Plain(mark, classes="mark"), Vertical(body, classes="body"),
        classes=f"message {kind}",
    )


class UserWords(Static):
    """The user's words, and after them, dim, where they came from when not
    the user's own terminals (a phone, say) or how they went (a steer)."""

    def __init__(self, text, label=None):
        parts = [(text, "bold")]
        if label:
            parts.append((f"  · {label}", "not bold $text-muted"))
        super().__init__(Content.assemble(*parts), classes="words")
        self.said = text
        self.label = label


def yours(text, label=None):
    return message("❯", UserWords(text, label), "you")


class Transcript(VerticalScroll):
    """The session's records as blocks; it follows the end unless the user
    scrolled up, and then counts what came below. Each message of the user's
    shows once: sent from here it shows as it is sent, and its records (the
    turn's start, a steer, a reply and its answer) carry its inbox id. A
    scroll of the user's that reaches the top says so (AtTop), and earlier
    records come in above."""

    class AtTop(Message):
        """The user scrolled to the top: earlier records are wanted."""

    def __init__(self, **options):
        super().__init__(**options)
        self.calls = {}
        self.started = None
        self.restarts = 0
        self.unread = 0
        self.shown = set()
        self.echoes = {}
        # The reply streaming in: its message, its Markdown and the text
        # it shows, until the next record takes its place
        self.drafting = None
        self.current_draft = {}
        self.live_summary = None
        self.retry = None
        # Where the user is: following the end, or held where they
        # scrolled to. Textual's anchor let go of a held place whenever the
        # content shrank for a moment (a Markdown update mounts its
        # paragraphs again; a draft gives way to its record): the view was
        # clamped to the end, which the anchor took for a return there
        self.following = True
        self.held = 0.0
        # A scroll of the user's still to be read: a block arriving in
        # between took the view back to the old place over it
        self.scrolling = False
        # Whether the commands' blocks show their output (Ctrl+T)
        self.folds_open = False

    def toggle_folds(self):
        self.folds_open = not self.folds_open
        self.set_class(self.folds_open, "show-activity")
        self.draw_summary()
        for fold in self.query(Fold):
            fold.open = self.folds_open
            fold.draw()
        self.call_after_refresh(self.stick)

    def stick(self):
        """After a change: at the end while following it, else back where the
        user scrolled to."""
        if self.following:
            self.scroll_end(animate=False, immediate=True)
        elif not self.scrolling and self.scroll_y != self.held:
            self.scroll_to(y=self.held, animate=False, immediate=True,
                           release_anchor=False)

    def release_anchor(self):
        # Textual calls it for a scroll the user makes with keys or the scroll
        # bar, never for stick's
        super().release_anchor()
        self.user_scrolls()

    # The wheel's scroll doesn't release the anchor (Textual 8.2's
    # _scroll_down_for_pointer); with the mouse on each block took the
    # view back to the held place. These run before Widget's own handlers
    def on_mouse_scroll_down(self, event):
        self.user_scrolls()

    def on_mouse_scroll_up(self, event):
        self.user_scrolls()

    def user_scrolls(self):
        self.scrolling = True
        self.call_after_refresh(self.moved)

    def moved(self):
        target = self.scroll_target_y
        self.following = self.max_scroll_y - target <= 1
        self.held = target
        self.scrolling = False
        if target <= 0:
            self.post_message(self.AtTop())

    def to_end(self):
        """Go to the end and follow it (Ctrl+End, as in Claude Code)."""
        self.following = True
        self.scrolling = False
        self.unread = 0
        self.scroll_end(animate=False, immediate=True)

    def on_resize(self):
        self.call_after_refresh(self.stick)

    def watch_virtual_size(self):
        # A new scrollbar can rewrap Markdown after the first layout pass.
        if self.is_mounted and self.following and not self.scrolling:
            self.call_after_refresh(self.stick)

    def clear(self):
        self.following, self.held = True, 0.0
        self.remove_children()
        self.calls = {}
        self.started = None
        self.restarts = 0
        self.unread = 0
        self.shown = set()
        self.echoes = {}
        self.drafting = None
        self.current_draft = {}
        self.live_summary = None
        self.retry = None

    def blocks(self, record, source):
        """The widgets a record adds; a tool or ask record changes its call's
        block in place instead."""
        entries = render.entries
        kind = entries.entry_type(record)
        fields = entries.fields_of(record)
        if record.get("audience") == "model":
            self.restarts += fields.get("kind") == "restarted"
            return []
        if kind in ("sessions/history", "sessions/history_end"):
            line = fields.get("text")
            return [Plain(line, classes="run-event")] if line else []
        if kind == "sessions/turn_end":
            for child in entries.children_of(record):
                if child.get("type") == "tools/result" and child.get("origin") == "tool":
                    result = {"entry": child}
                    if (block := self.calls.get(entries.tool_call_id(result))) is not None:
                        block.finish(result)
            self.calls.clear()
        failure = entries.model_failure(record)
        if self.retry is not None and (
            failure or entries.is_turn_start(record) or kind in ("chat/assistant_reply", "sessions/turn_end")
        ):
            if (kind == "sessions/retry" and failure and failure["server"] == self.retry.server
                    and fields["step"] == self.retry.step and fields["retry"] == self.retry.attempt + 1):
                self.retry.add_attempt(fields, failure)
                return []
            self.retry.finish(fields if kind == "chat/assistant_reply" else None)
            self.retry = None
        if failure:
            if kind == "sessions/retry":
                self.retry = ModelRetry(fields, failure)
                return [self.retry]
            return [ModelFailureView(failure)]
        if entries.is_turn_input(record) or kind == "sessions/answer":
            if entries.is_turn_input(record) and not fields.get("steer"):
                self.started, self.restarts = record.get("time"), 0
            if entries.is_notice(record):
                first = entries.message_text(record).partition("\n")[0]
                sender = (entries.interaction(record) or {}).get("sender_session")
                text = f"{record['sender_name']} · {first}" if sender else first
                return [Plain(f"◈ {text}", classes="note")]
            if kind == "sessions/answer" and fields.get("kind") != "question":
                # A decline with new instructions has a separate steer with the same inbox.
                return []
            inbox = fields.get("inbox")
            if inbox is not None and inbox in self.shown:
                return []
            self.shown.add(inbox)
            speaker = render.speaker_of(record)
            external = speaker is not None and speaker[0] != "user"
            if speaker is None and fields.get("source") == "mcp":
                external = True
            if entries.is_continue(record):
                text = "/continue"
            else:
                text = entries.message_text(record)
            attached = render.attachment_lines(record)
            if entries.interaction(record):
                label = render.interaction_label(record)
                if fields.get("question_text"):
                    label += " · " + fields["question_text"]
                if not external and label in ("You", "User"):
                    label = None
            else:
                name = speaker[1] if speaker else who(fields.get("source"), source)
                marks = [name] if external or name not in ("you", "User") else []
                if fields.get("steer") and entries.is_turn_input(record):
                    marks.append("steer")
                label = " · ".join(marks) or None
            head = text or (
                f"{len(attached)} attachment{'s' if len(attached) != 1 else ''}"
                if attached else ""
            )
            blocks = []
            if head:
                blocks.append(message("◇", UserWords(head, label), "external")
                              if external else yours(head, label))
            blocks.extend(
                Plain(f"  📎 {line}", classes="note attachment")
                for line in attached
            )
            return blocks
        if kind == "chat/assistant_reply":
            content = entries.assistant_text(record)
            made = []
            if summary := entries.assistant_reasoning(record):
                made.append(Markdown(summary, classes="reasoning", open_links=False))
            if content:
                made.append(message("●", Markdown(content), "zero"))
            for line in render.attachment_lines(record):
                made.append(Plain(f"📎 {line}", classes="note attachment"))
            for call in entries.tool_calls(record):
                block = Fold(header_of(call, record.get("call_summaries")),
                             classes="tool")
                block.open = self.folds_open
                self.calls[entries.call_id(call)] = block
                made.append(block)
            return made
        if kind == "tools/result":
            block = self.calls.get(entries.tool_call_id(record))
            extra = [
                Plain(f"📎 {line}", classes="note attachment")
                for line in render.attachment_lines(record)
            ]
            extra.extend(
                Plain(f"↗ {line}", classes="note suggestion")
                for line in render.search_suggestion_lines(record)
            )
            if block is not None:
                block.finish(record)
                return extra
            return [Plain((fields.get("result") or "")[:200], classes="note"),
                    *extra]
        if kind == "sessions/ask":
            block = self.calls.get(entries.tool_call_id(record))
            if block is not None:
                block.waiting()
            return []
        if kind in entries.NOTE_TYPES:
            self.restarts += fields.get("kind") == "restarted"
            return []
        if kind in render.COMPACTION_RECORDS:
            return [Plain(f"◈ {render.compaction_text(record)}", classes="note")]
        if kind == "sessions/rewind_note":
            return [Plain(f"↶ {render.rewind_text(record)}", classes="note")]
        if kind == "sessions/turn_end":
            # An answer needs no line of its own; a turn that ended without
            # one says how
            outcome = fields["outcome"]
            if outcome == "answered":
                return []
            elapsed = duration(record, self.started, self.restarts)
            why = fields.get("detail") or ""
            if fields.get("error"):
                why = fields["error"].strip().splitlines()[-1]
            words = f"{outcome}: {why}" if why else outcome
            return [Plain(f"✗ {words} · {elapsed}", classes="note failed")]
        return []

    def draft(self, draft):
        """Keep provider summaries in Activity and the answer in the conversation."""
        if self.current_draft.get("step") != draft.get("step"):
            self.undraft()
        before = self.draft_text
        self.current_draft = draft
        self.draw_summary()
        if self.draft_text and self.draft_text != before:
            self.draw_draft()
        elif not self.draft_text and self.drafting is not None:
            self.drafting[0].remove()
            self.drafting = None

    @property
    def draft_text(self):
        return self.current_draft.get("text") or ""

    def draw_summary(self):
        text = self.current_draft.get("reasoning_text")
        if not text and self.live_summary is not None:
            self.live_summary.remove()
            self.live_summary = None
        if self.folds_open and text:
            if self.live_summary is None:
                self.live_summary = Markdown(text, classes="reasoning", open_links=False)
                self.mount(self.live_summary, before=self.drafting[0] if self.drafting else None)
            elif self.live_summary.source != text:
                self.call_after_refresh(self.show_summary)
            self.call_after_refresh(self.stick)

    async def show_summary(self):
        text = self.current_draft.get("reasoning_text")
        summary = self.live_summary
        if self.folds_open and text and summary is not None and summary.source != text:
            await summary.update(text)
            self.stick()

    def draft_delta(self, delta):
        if draft := extend_draft(self.current_draft, delta):
            self.draft(draft)

    def draw_draft(self):
        shown = self.draft_text + " ▍"
        if self.drafting is None:
            body = Markdown(shown)
            self.drafting = [message("●", body, "zero draft"), body, shown]
            self.mount(self.drafting[0])
        else:
            self.drafting[2] = shown
            # After the refresh, so a Markdown still mounting has taken its
            # first text and can't put it back over this one
            self.call_after_refresh(self.show_draft)
        self.call_after_refresh(self.stick)

    async def show_draft(self):
        if self.drafting is not None:
            _, body, shown = self.drafting
            if body.source != shown:
                # The update mounts its paragraphs over a few frames; the
                # place is kept once they are in
                await body.update(shown)
                self.stick()

    def undraft(self):
        """The next record replaces the draft: the reply itself, a retry, a
        stop."""
        if self.drafting is not None:
            self.drafting[0].remove()
            self.drafting = None
        self.current_draft = {}
        if self.live_summary is not None:
            self.live_summary.remove()
            self.live_summary = None

    def add(self, record, source, follow=True):
        self.undraft()
        widgets = self.blocks(record, source)
        if not widgets:
            return
        self.mount(*widgets)
        if not follow:
            # A session opening: its end shows
            self.following = True
        elif not self.following:
            self.unread += 1
        self.call_after_refresh(self.stick)

    def sent(self, text, inbox, mark=None, attachments=()):
        """A message of the user's, shown as it is sent from here."""
        if inbox in self.shown:
            return
        self.shown.add(inbox)
        names = [a.get("name") or a.get("attachment_id") or "file"
                 for a in attachments]
        shown = text
        if not shown and names:
            shown = ", ".join(names)
        elif names:
            extra = ", ".join(names)
            mark = f"{mark} · 📎 {extra}" if mark else f"📎 {extra}"
        self.echoes[inbox] = yours(shown, mark)
        self.mount(self.echoes[inbox])
        # Sending takes the user to the end
        self.following = True
        self.call_after_refresh(self.stick)

    def unsend(self, inbox):
        """A message a stop gave back: it never reached ZERO."""
        echo = self.echoes.pop(inbox, None)
        if echo is not None:
            echo.remove()

    def line(self, text, classes="note"):
        self.mount(Plain(text, classes=classes))
        if not self.following:
            self.unread += 1
        self.call_after_refresh(self.stick)


def header_of(call, summaries=None):
    """A call's line as the server sums it up, which names the call; a
    command's after a prompt's `$`."""
    return render.call_line(call, summaries)


class MessageBox(TextArea):
    """The input: it wraps and grows to a few lines. Enter sends; Shift+Enter
    or Ctrl+Enter (where the terminal tells them from Enter) or a \\ just
    before Enter starts a new line instead; the user's keys where they set
    others (keybindings.py)."""

    class Submitted(Message):
        def __init__(self, box, value):
            super().__init__()
            self.input = box
            self.value = value

    # Ctrl+A selects all, as in a desktop app; Home goes to the line's
    # start
    BINDINGS = [Binding("ctrl+a", "select_all", show=False)]

    def __init__(self, **options):
        super().__init__(soft_wrap=True, highlight_cursor_line=False, **options)

    def action_paste(self):
        """The desktop's clipboard; without a tool that reads it, what
        was copied in ZERO, as Textual's own paste."""
        if self.read_only:
            return
        text = clipboard.paste()
        if text is None:
            return super().action_paste()
        if result := self._replace_via_keyboard(text, *self.selection):
            self.move_cursor(result.end_location)

    @property
    def value(self):
        return self.text

    @value.setter
    def value(self, text):
        self.text = text
        self.move_cursor(self.document.end)

    def _on_key(self, event):
        # The ask's box: with nothing typed, ↑/↓ and a choice's number
        # pick among its choices
        pick = getattr(self, "pick", None)
        if pick is not None and not self.text and pick(event.key):
            event.stop()
            event.prevent_default()
            return
        mine = getattr(self.app, "keys", None) or keybindings.current_keys()
        if event.key not in mine["new_line"] and event.key not in mine["send"]:
            # TextArea's own handler takes it
            return
        event.stop()
        event.prevent_default()
        row, column = self.cursor_location
        before = self.document.get_line(row)[:column]
        if event.key in mine["new_line"]:
            if not self.read_only:
                self.insert("\n")
        elif not self.read_only and before.endswith("\\"):
            self.replace("\n", (row, column - 1), (row, column))
        else:
            self.post_message(self.Submitted(self, self.text))


def placeholder(current, width=100):
    """The input's hint, with the user's keybindings."""
    def key(id):
        return keybindings.pretty(current[id][0])

    parts = ["Message ZERO", f"{key('new_line')} new line", f"{key('follow_up')} queue"]
    while len(parts) > 1 and cell_len("   ".join(parts)) > width - 7:
        parts.pop()
    return "   ".join(parts)
